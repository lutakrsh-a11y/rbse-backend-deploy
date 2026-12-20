import csv
import io
import json
import os
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta

DB_PATH = os.environ.get("DB_PATH") or os.path.join(os.path.dirname(__file__), "app_licenses.db")
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
_LOCK = threading.Lock()

# --- Google Drive Permanent Auto-Sync ---
DRIVE_DB_SYNC = os.environ.get("DRIVE_DB_SYNC", "1") == "1"
DRIVE_DB_REMOTE_PATH = (
    os.environ.get("DRIVE_DB_REMOTE_PATH")
    or f"{os.environ.get('RCLONE_REMOTE', 'drive')}:APP_LIBRARY_ROOT/_system_backup/app_licenses.db"
)
_SYNC_LOCK = threading.Lock()
_SYNC_TIMER: threading.Timer | None = None
_SYNC_STATE = {
    "enabled": DRIVE_DB_SYNC,
    "remote_path": DRIVE_DB_REMOTE_PATH,
    "last_sync_ok": None,
    "last_sync_at": None,
    "last_reason": "",
    "last_size_bytes": 0,
    "last_error": "",
    "total_syncs": 0,
}


def get_sync_status() -> dict:
    with _SYNC_LOCK:
        return dict(_SYNC_STATE)


def sync_to_drive_now(reason: str = "manual") -> dict:
    if not DRIVE_DB_SYNC:
        return {"ok": False, "error": "DRIVE_DB_SYNC disabled"}
    tmp_path = ""
    with _SYNC_LOCK:
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="rbse_backup_", suffix=".db")
            os.close(fd)
            with _LOCK:
                src = sqlite3.connect(DB_PATH, check_same_thread=False)
                dst = sqlite3.connect(tmp_path)
                try:
                    src.backup(dst)
                    dst.commit()
                finally:
                    dst.close()
                    src.close()
            sz = os.path.getsize(tmp_path)
            res = subprocess.run(
                ["rclone", "copyto", tmp_path, DRIVE_DB_REMOTE_PATH, "--retries", "2"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "rclone copyto failed").strip()[:400]
                _SYNC_STATE.update({
                    "last_sync_ok": False,
                    "last_reason": reason,
                    "last_error": err,
                })
                return {"ok": False, "error": err, "remote_path": DRIVE_DB_REMOTE_PATH}
            now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
            _SYNC_STATE.update({
                "last_sync_ok": True,
                "last_sync_at": now_iso,
                "last_reason": reason,
                "last_size_bytes": sz,
                "last_error": "",
                "total_syncs": _SYNC_STATE["total_syncs"] + 1,
            })
            return {"ok": True, "synced_at": now_iso, "size_bytes": sz, "remote_path": DRIVE_DB_REMOTE_PATH}
        except Exception as exc:
            err = str(exc)[:400]
            _SYNC_STATE.update({"last_sync_ok": False, "last_reason": reason, "last_error": err})
            return {"ok": False, "error": err}
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


def schedule_drive_sync(reason: str = "write", delay: float = 2.0):
    global _SYNC_TIMER
    if not DRIVE_DB_SYNC:
        return
    def _run():
        sync_to_drive_now(reason=reason)
    with _SYNC_LOCK:
        if _SYNC_TIMER is not None:
            _SYNC_TIMER.cancel()
        _SYNC_TIMER = threading.Timer(delay, _run)
        _SYNC_TIMER.daemon = True
        _SYNC_TIMER.start()


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with _LOCK, get_conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS licenses (
                key TEXT PRIMARY KEY,
                course_scope TEXT NOT NULL DEFAULT 'ALL',
                status TEXT NOT NULL DEFAULT 'active',
                device_id TEXT DEFAULT NULL,
                device_info TEXT DEFAULT NULL,
                activated_at TEXT DEFAULT NULL,
                expires_at TEXT NOT NULL,
                last_seen_at TEXT DEFAULT NULL,
                last_ip TEXT DEFAULT NULL,
                stream_count INTEGER NOT NULL DEFAULT 0,
                note TEXT DEFAULT '',
                bundle_id TEXT DEFAULT '',
                price_inr INTEGER DEFAULT 1000
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS stream_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                device_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                item_name TEXT NOT NULL,
                ip TEXT,
                ts TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS custom_bundles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                price_inr INTEGER DEFAULT 1000,
                courses_json TEXT DEFAULT '[]',
                subjects_json TEXT DEFAULT '[]',
                ab_types_json TEXT DEFAULT '[]',
                item_ids_json TEXT DEFAULT '[]',
                notes_categories_json TEXT DEFAULT '[]',
                created_at INTEGER NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS playback_progress (
                key TEXT NOT NULL,
                item_id TEXT NOT NULL,
                position_sec REAL NOT NULL DEFAULT 0.0,
                duration_sec REAL NOT NULL DEFAULT 0.0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(key, item_id)
            )
        """)

        cols = [r[1] for r in c.execute("PRAGMA table_info(licenses)").fetchall()]
        if "bundle_id" not in cols:
            c.execute("ALTER TABLE licenses ADD COLUMN bundle_id TEXT DEFAULT ''")
        if "price_inr" not in cols:
            c.execute("ALTER TABLE licenses ADD COLUMN price_inr INTEGER DEFAULT 1000")

        c.commit()


def _rand_seg(n: int = 4) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def generate_bulk_keys(
    count: int = 100,
    course_scope: str = "ALL",
    valid_days: int = 365,
    note: str = "",
    bundle_id: str = "",
    price_inr: int = 1000,
) -> list[str]:
    prefix = {
        "ALL": "RBSE",
        "Class_12_RBSE": "RBSE12",
        "Class_09_RBSE": "RBSE09",
        "Competitive_And_History": "SSC26",
    }.get(course_scope, "RBSE")
    if bundle_id:
        prefix = "BNDL"

    expires_at = (datetime.utcnow() + timedelta(days=valid_days)).strftime("%Y-%m-%d %H:%M:%S")
    created = []
    with _LOCK, get_conn() as c:
        while len(created) < count:
            k = f"{prefix}-{_rand_seg()}-{_rand_seg()}-{_rand_seg()}"
            try:
                c.execute(
                    """
                    INSERT INTO licenses (
                        key, course_scope, status, expires_at, note, bundle_id, price_inr
                    ) VALUES (?, ?, 'active', ?, ?, ?, ?)
                    """,
                    (k, course_scope, expires_at, note, bundle_id or "", int(price_inr)),
                )
                created.append(k)
            except sqlite3.IntegrityError:
                continue
        c.commit()
    schedule_drive_sync("generate_keys", delay=1.5)
    return created


def verify_and_bind_key(key: str, device_id: str, device_info: str = "", ip: str = "") -> tuple[bool, str, dict | None]:
    key = key.strip().upper()
    device_id = device_id.strip()
    if not key or not device_id or len(device_id) < 8:
        return False, "Invalid license key or device ID.", None

    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, get_conn() as c:
        row = c.execute("SELECT * FROM licenses WHERE key = ?", (key,)).fetchone()
        if not row:
            return False, "License key not found. Check your key.", None
        if row["status"] != "active":
            return False, f"License key is {row['status']}. Contact Admin.", None
        if row["expires_at"] < now:
            return False, "License key has expired.", None

        if row["device_id"] is None:
            c.execute(
                "UPDATE licenses SET device_id = ?, device_info = ?, activated_at = ?, last_seen_at = ?, last_ip = ? WHERE key = ?",
                (device_id, device_info[:180], now, now, ip, key),
            )
            c.commit()
            row = c.execute("SELECT * FROM licenses WHERE key = ?", (key,)).fetchone()
            schedule_drive_sync("device_bind", delay=1.5)
        elif row["device_id"] != device_id:
            return False, "Key permanently locked to another device! Sharing is blocked.", None
        else:
            c.execute("UPDATE licenses SET last_seen_at = ?, last_ip = ? WHERE key = ?", (now, ip, key))
            c.commit()

        return True, "OK", dict(row)


def check_stream_auth(key: str, device_id: str) -> tuple[bool, dict | None]:
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, get_conn() as c:
        row = c.execute("SELECT * FROM licenses WHERE key = ?", (key,)).fetchone()
        if not row or row["status"] != "active" or row["expires_at"] < now:
            return False, None
        if row["device_id"] != device_id:
            return False, None
        return True, dict(row)


def log_stream(key: str, device_id: str, item_id: str, item_name: str, ip: str = ""):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, get_conn() as c:
        c.execute("UPDATE licenses SET stream_count = stream_count + 1, last_seen_at = ?, last_ip = ? WHERE key = ?", (now, ip, key))
        c.execute("INSERT INTO stream_logs (key, device_id, item_id, item_name, ip, ts) VALUES (?, ?, ?, ?, ?, ?)", (key, device_id, item_id, item_name, ip, now))
        c.commit()


def set_key_status(key: str, status: str) -> bool:
    if status not in ("active", "revoked"):
        return False
    with _LOCK, get_conn() as c:
        cur = c.execute("UPDATE licenses SET status = ? WHERE key = ?", (status, key.strip().upper()))
        c.commit()
        ok = cur.rowcount > 0
    if ok:
        schedule_drive_sync("status_change", delay=1.5)
    return ok


def list_licenses(limit: int = 200, search: str = "") -> list[dict]:
    with _LOCK, get_conn() as c:
        if search:
            q = f"%{search.strip()}%"
            rows = c.execute(
                "SELECT * FROM licenses WHERE key LIKE ? OR note LIKE ? OR device_id LIKE ? OR bundle_id LIKE ? ORDER BY activated_at DESC, key ASC LIMIT ?",
                (q, q, q, q, limit),
            ).fetchall()
        else:
            rows = c.execute("SELECT * FROM licenses ORDER BY activated_at DESC, key ASC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_stats() -> dict:
    with _LOCK, get_conn() as c:
        total = c.execute("SELECT COUNT(*) FROM licenses").fetchone()[0]
        active = c.execute("SELECT COUNT(*) FROM licenses WHERE status='active'").fetchone()[0]
        bound = c.execute("SELECT COUNT(*) FROM licenses WHERE device_id IS NOT NULL").fetchone()[0]
        revoked = c.execute("SELECT COUNT(*) FROM licenses WHERE status='revoked'").fetchone()[0]
        streams = c.execute("SELECT COALESCE(SUM(stream_count), 0) FROM licenses").fetchone()[0]
        recent = [dict(r) for r in c.execute("SELECT * FROM stream_logs ORDER BY id DESC LIMIT 25").fetchall()]
        bundle_count = c.execute("SELECT COUNT(*) FROM custom_bundles").fetchone()[0]
        return {
            "total_keys": total,
            "active_keys": active,
            "bound_devices": bound,
            "revoked_keys": revoked,
            "total_streams": streams,
            "recent_streams": recent,
            "custom_bundles": bundle_count,
        }


def export_csv(course_scope: str = "") -> str:
    with _LOCK, get_conn() as c:
        if course_scope:
            rows = c.execute(
                "SELECT key, course_scope, bundle_id, price_inr, status, device_id, activated_at, expires_at, stream_count, note FROM licenses WHERE course_scope = ? ORDER BY key",
                (course_scope,),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT key, course_scope, bundle_id, price_inr, status, device_id, activated_at, expires_at, stream_count, note FROM licenses ORDER BY key"
            ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["key", "course_scope", "bundle_id", "price_inr", "status", "device_id", "activated_at", "expires_at", "stream_count", "note"])
    for r in rows:
        w.writerow(list(r))
    return buf.getvalue()


def _ensure_json_str(val) -> str:
    if val is None:
        return "[]"
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return str(val).strip() or "[]"


def create_bundle(
    name: str,
    description: str = "",
    price_inr: int = 1000,
    courses_json="[]",
    subjects_json="[]",
    ab_types_json="[]",
    item_ids_json="[]",
    notes_categories_json="[]",
    bundle_id: str = "",
) -> dict:
    b_id = (bundle_id.strip() if bundle_id else "") or f"bnd_{secrets.token_hex(4)}"
    created_at = int(time.time())
    c_json = _ensure_json_str(courses_json)
    s_json = _ensure_json_str(subjects_json)
    a_json = _ensure_json_str(ab_types_json)
    i_json = _ensure_json_str(item_ids_json)
    n_json = _ensure_json_str(notes_categories_json)

    with _LOCK, get_conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO custom_bundles (
                id, name, description, price_inr, courses_json, subjects_json,
                ab_types_json, item_ids_json, notes_categories_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                b_id,
                name.strip(),
                description.strip(),
                int(price_inr),
                c_json,
                s_json,
                a_json,
                i_json,
                n_json,
                created_at,
            ),
        )
        c.commit()
        row = c.execute("SELECT * FROM custom_bundles WHERE id = ?", (b_id,)).fetchone()
        res = dict(row) if row else {}
    if res:
        schedule_drive_sync("create_bundle", delay=1.5)
    return res


def list_bundles() -> list[dict]:
    with _LOCK, get_conn() as c:
        rows = c.execute("SELECT * FROM custom_bundles ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def get_bundle(bundle_id: str) -> dict | None:
    if not bundle_id:
        return None
    with _LOCK, get_conn() as c:
        row = c.execute("SELECT * FROM custom_bundles WHERE id = ?", (bundle_id.strip(),)).fetchone()
        return dict(row) if row else None


def delete_bundle(bundle_id: str) -> bool:
    if not bundle_id:
        return False
    with _LOCK, get_conn() as c:
        cur = c.execute("DELETE FROM custom_bundles WHERE id = ?", (bundle_id.strip(),))
        c.commit()
        ok = cur.rowcount > 0
    if ok:
        schedule_drive_sync("delete_bundle", delay=1.5)
    return ok


def save_progress(key: str, item_id: str, pos: float, dur: float) -> bool:
    key = (key or "").strip().upper()
    item_id = (item_id or "").strip()
    if not key or not item_id:
        return False

    now_ts = int(time.time())
    with _LOCK, get_conn() as c:
        c.execute(
            """
            INSERT INTO playback_progress (key, item_id, position_sec, duration_sec, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key, item_id) DO UPDATE SET
                position_sec = excluded.position_sec,
                duration_sec = excluded.duration_sec,
                updated_at = excluded.updated_at
            """,
            (key, item_id, float(pos or 0.0), float(dur or 0.0), now_ts),
        )
        c.commit()
    schedule_drive_sync("progress", delay=15.0)
    return True


def get_progress(key: str, item_id: str = "") -> dict | list[dict] | None:
    key = (key or "").strip().upper()
    if not key:
        return None

    with _LOCK, get_conn() as c:
        if item_id:
            row = c.execute(
                "SELECT key, item_id, position_sec, duration_sec, updated_at FROM playback_progress WHERE key = ? AND item_id = ?",
                (key, item_id.strip()),
            ).fetchone()
            return dict(row) if row else None
        else:
            rows = c.execute(
                "SELECT key, item_id, position_sec, duration_sec, updated_at FROM playback_progress WHERE key = ? ORDER BY updated_at DESC",
                (key,),
            ).fetchall()
            return [dict(r) for r in rows]


init_db()
