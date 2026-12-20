import os
import subprocess
import threading
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

CACHE_DIR = os.path.join(os.path.dirname(__file__), "_stream_cache")
os.makedirs(CACHE_DIR, exist_ok=True)
MAX_CACHE_BYTES = 8 * 1024 * 1024 * 1024  # 8 GB hot-file cache

_file_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _get_lock(item_id: str) -> threading.Lock:
    with _locks_guard:
        if item_id not in _file_locks:
            _file_locks[item_id] = threading.Lock()
        return _file_locks[item_id]


def _prune_cache():
    files = []
    total = 0
    for fn in os.listdir(CACHE_DIR):
        p = os.path.join(CACHE_DIR, fn)
        if os.path.isfile(p):
            st = os.stat(p)
            total += st.st_size
            files.append((st.st_atime, st.st_size, p))
    if total <= MAX_CACHE_BYTES:
        return
    files.sort()
    for _, sz, p in files:
        try:
            os.remove(p)
            total -= sz
            if total <= MAX_CACHE_BYTES * 0.8:
                break
        except OSError:
            pass


def ensure_cached(item: dict) -> str:
    rel_path = item["path"].lstrip("/\\")
    if ".." in rel_path.split("/") or any(c in rel_path for c in (";", "|", "&", "`", "$")):
        raise HTTPException(status_code=400, detail="Invalid item path")
    item_id = item["id"]
    ext = item["ext"] or ".mp3"
    dst = os.path.join(CACHE_DIR, f"{item_id}{ext}")
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        return dst

    lock = _get_lock(item_id)
    with lock:
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            return dst
        _prune_cache()
        tmp = dst + ".part"
        src = f"{os.environ.get('RCLONE_REMOTE', 'drive')}:APP_LIBRARY_ROOT/{rel_path}"
        res = subprocess.run(["rclone", "copyto", src, tmp], capture_output=True, text=True)
        if res.returncode != 0 or not os.path.exists(tmp):
            if os.path.exists(tmp):
                os.remove(tmp)
            raise HTTPException(status_code=502, detail="Drive stream fetch failed. Check rclone connection.")
        os.replace(tmp, dst)
        return dst


def stream_range_response(file_path: str, request: Request, media_type: str = "audio/mpeg") -> StreamingResponse:
    file_size = os.path.getsize(file_path)
    range_header = request.headers.get("range")
    start = 0
    end = file_size - 1
    status_code = 200

    if range_header and range_header.startswith("bytes="):
        spec = range_header.replace("bytes=", "").split(",")[0].strip()
        parts = spec.split("-")
        if parts[0]:
            start = int(parts[0])
        if len(parts) > 1 and parts[1]:
            end = min(int(parts[1]), file_size - 1)
        if start > end or start >= file_size:
            raise HTTPException(status_code=416, detail="Requested range not satisfiable")
        status_code = 206

    chunk_len = end - start + 1

    def iter_file(chunk_size: int = 262144):
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = chunk_len
            while remaining > 0:
                data = f.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_len),
        "Content-Disposition": "inline",
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    return StreamingResponse(iter_file(), status_code=status_code, media_type=media_type, headers=headers)
