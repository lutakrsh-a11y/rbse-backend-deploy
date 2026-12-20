import os
import re
import logging
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

ENHANCED_CACHE_DIR = os.path.join(os.path.dirname(__file__), "_enhanced_cache")
MAX_ENHANCED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB

_locks_guard = threading.Lock()
_item_locks = {}


def _get_item_lock(item_id: str) -> threading.Lock:
    with _locks_guard:
        if item_id not in _item_locks:
            _item_locks[item_id] = threading.Lock()
        return _item_locks[item_id]


def _prune_cache() -> None:
    """Enforce LRU eviction if cache size exceeds MAX_ENHANCED_BYTES."""
    if not os.path.isdir(ENHANCED_CACHE_DIR):
        return

    try:
        entries = []
        total_size = 0

        for entry in os.scandir(ENHANCED_CACHE_DIR):
            if entry.is_file() and not entry.name.endswith(".tmp"):
                try:
                    stat = entry.stat()
                    total_size += stat.st_size
                    entries.append((stat.st_atime, stat.st_size, entry.path))
                except OSError:
                    continue

        if total_size <= MAX_ENHANCED_BYTES:
            return

        # Sort ascending by access time (oldest first)
        entries.sort(key=lambda x: x[0])

        for atime, size, path in entries:
            try:
                os.remove(path)
                total_size -= size
                if total_size <= int(MAX_ENHANCED_BYTES * 0.85):
                    break
            except OSError:
                continue
    except Exception as e:
        logger.warning(f"Audio cache pruning encountered an error: {e}")


def enhance_audio_low_resource(src_mp3: str, item_id: str) -> str:
    """
    Enhances audio clarity using low CPU resources via ffmpeg.
    Caches output per item_id and safely falls back to src_mp3 on failure.
    """
    if not src_mp3 or not os.path.isfile(src_mp3):
        return src_mp3

    os.makedirs(ENHANCED_CACHE_DIR, exist_ok=True)

    safe_item_id = re.sub(r"[^\w\-.]", "_", item_id)
    dst_name = f"enhanced_{safe_item_id}.mp3"
    dst_path = os.path.join(ENHANCED_CACHE_DIR, dst_name)

    lock = _get_item_lock(item_id)
    with lock:
        # Check if already processed
        if os.path.isfile(dst_path) and os.path.getsize(dst_path) > 0:
            try:
                now = time.time()
                os.utime(dst_path, (now, now))
            except OSError:
                pass
            return dst_path

        tmp_path = os.path.join(
            ENHANCED_CACHE_DIR,
            f"{dst_name}.{os.getpid()}_{threading.get_ident()}.tmp"
        )

        filter_chain = (
            "highpass=f=80,"
            "acompressor=threshold=-18dB:ratio=2.5:attack=15:release=120,"
            "loudnorm=I=-16:TP=-1.5:LRA=11"
        )

        cmd = [
            "ffmpeg",
            "-y",
            "-threads", "2",
            "-i", src_mp3,
            "-af", filter_chain,
            "-c:a", "libmp3lame",
            "-b:a", "160k",
            "-ar", "24000",
            "-ac", "1",
            tmp_path
        ]

        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                check=False
            )

            if res.returncode != 0:
                err_msg = res.stderr.decode("utf-8", errors="replace").strip()
                logger.warning(
                    f"ffmpeg enhancement failed for item {item_id}: {err_msg}"
                )
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                return src_mp3

            os.replace(tmp_path, dst_path)
            _prune_cache()
            return dst_path

        except FileNotFoundError:
            logger.warning("ffmpeg binary not found. Falling back to original audio.")
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return src_mp3

        except Exception as e:
            logger.warning(f"Unexpected error during audio enhancement: {e}")
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return src_mp3
        finally:
            with _locks_guard:
                _item_locks.pop(item_id, None)
