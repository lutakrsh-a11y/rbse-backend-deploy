import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

import audio_enhancer
import catalog as cat_mod
import db
import drive_proxy

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
SECRET_FILE = os.path.join(os.path.dirname(__file__), ".server_secret")
ADMIN_PIN_FILE = os.path.join(os.path.dirname(__file__), ".admin_pin")

if os.environ.get("SERVER_SECRET"):
    SECRET_KEY = os.environ["SERVER_SECRET"].encode("utf-8")
elif os.path.exists(SECRET_FILE):
    SECRET_KEY = open(SECRET_FILE, "rb").read().strip()
else:
    SECRET_KEY = secrets.token_bytes(32)
    open(SECRET_FILE, "wb").write(SECRET_KEY)

if os.environ.get("ADMIN_PIN"):
    ADMIN_PIN = os.environ["ADMIN_PIN"].strip()
elif os.path.exists(ADMIN_PIN_FILE):
    ADMIN_PIN = open(ADMIN_PIN_FILE, encoding="utf-8").read().strip()
else:
    ADMIN_PIN = secrets.token_hex(12)
    open(ADMIN_PIN_FILE, "w", encoding="utf-8").write(ADMIN_PIN)

db.init_db()
CATALOG_TREE, ITEMS_BY_ID = cat_mod.load_catalog()

app = FastAPI(title="RBSE Master Audiobooks & Custom Licensing API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _sign_token(key: str, device_id: str, ttl: int = 86400) -> str:
    payload = json.dumps({"k": key, "d": device_id, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(payload).decode()
    sig = hmac.new(SECRET_KEY, b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_token(token: str) -> dict:
    try:
        b64, sig = token.split(".", 1)
        expected = hmac.new(SECRET_KEY, b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad sig")
        data = json.loads(base64.urlsafe_b64decode(b64.encode()).decode())
        if data["exp"] < int(time.time()):
            raise ValueError("expired")
        ok, row = db.check_stream_auth(data["k"], data["d"])
        if not ok or not row:
            raise ValueError("revoked")
        data["license"] = row
        return data
    except Exception:
        raise HTTPException(status_code=401, detail="Session expired or device unauthorized.")


def _is_android_request(request: Request, x_client_platform: str | None = None) -> bool:
    plat = (x_client_platform or "").strip().lower()
    ua = (request.headers.get("user-agent") or "").lower()
    is_local_mac = (
        request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
        and not request.headers.get("cf-connecting-ip")
        and not request.headers.get("x-forwarded-for")
    )
    return plat == "android" or "android" in ua or is_local_mac


def _require_admin(request: Request, pin: str | None, x_client_platform: str | None):
    if not _is_android_request(request, x_client_platform):
        raise HTTPException(status_code=403, detail="Admin panel is restricted to Android devices only.")
    if not pin or not hmac.compare_digest(pin.strip(), ADMIN_PIN):
        raise HTTPException(status_code=403, detail="Invalid Admin PIN")


def _bundle_allows_item(bundle: dict | None, item: dict, scope: str) -> bool:
    if bundle:
        courses = json.loads(bundle.get("courses_json") or "[]")
        subjects = json.loads(bundle.get("subjects_json") or "[]")
        ab_types = json.loads(bundle.get("ab_types_json") or "[]")
        item_ids = set(json.loads(bundle.get("item_ids_json") or "[]"))
        notes_cats = set(json.loads(bundle.get("notes_categories_json") or "[]"))
        if item_ids and item["id"] in item_ids:
            return True
        if item.get("ext") == ".mp3":
            if item_ids and not (courses or subjects or ab_types):
                return False
            if courses and item.get("course") not in courses:
                return False
            if subjects and item.get("subject") not in subjects:
                return False
            if ab_types and item.get("ab_type") not in ab_types:
                return False
            return bool(courses or subjects or ab_types)
        else:
            if notes_cats and item.get("category") in notes_cats:
                return True
            if courses and item.get("course") in (*courses, "ALL"):
                return True
            return not notes_cats and not courses
    if scope == "ALL":
        return True
    return item.get("course") in (scope, "ALL")


class LoginReq(BaseModel):
    license_key: str
    device_id: str
    device_info: str = ""


class BundleReq(BaseModel):
    name: str
    description: str = ""
    price_inr: int = 1000
    courses: list[str] = []
    subjects: list[str] = []
    ab_types: list[str] = []
    item_ids: list[str] = []
    notes_categories: list[str] = []


class BulkGenReq(BaseModel):
    count: int = 10
    course_scope: str = "ALL"
    bundle_id: str = ""
    price_inr: int = 1000
    valid_days: int = 365
    note: str = ""


class StatusReq(BaseModel):
    key: str
    status: str


class ProgressReq(BaseModel):
    token: str
    item_id: str
    position_sec: float
    duration_sec: float = 0.0


@app.post("/api/auth/login")
def login(req: LoginReq, request: Request):
    ip = request.client.host if request.client else ""
    ok, msg, row = db.verify_and_bind_key(req.license_key, req.device_id, req.device_info, ip)
    if not ok or not row:
        raise HTTPException(status_code=403, detail=msg)
    tok = _sign_token(row["key"], row["device_id"])
    return {
        "token": tok,
        "key": row["key"],
        "course_scope": row["course_scope"],
        "bundle_id": row.get("bundle_id", ""),
        "expires_at": row["expires_at"],
        "device_locked": True,
    }


@app.get("/api/catalog")
def get_catalog(token: str = Query(...)):
    auth = _verify_token(token)
    lic = auth["license"]
    scope = lic["course_scope"]
    bundle = db.get_bundle(lic["bundle_id"]) if lic.get("bundle_id") else None

    if not bundle and scope == "ALL":
        return {"audiobooks": CATALOG_TREE["audiobooks"], "notes": CATALOG_TREE["notes"], "course_scope": scope, "bundle_name": "All Access"}

    ab_out = {}
    for crs, subjs in CATALOG_TREE["audiobooks"].items():
        for subj, types in subjs.items():
            for ab_type, items in types.items():
                kept = [it for it in items if _bundle_allows_item(bundle, it, scope)]
                if kept:
                    ab_out.setdefault(crs, {}).setdefault(subj, {})[ab_type] = kept

    nt_out = {}
    for cat, items in CATALOG_TREE["notes"].items():
        kept = [it for it in items if _bundle_allows_item(bundle, it, scope)]
        if kept:
            nt_out[cat] = kept

    return {
        "audiobooks": ab_out,
        "notes": nt_out,
        "course_scope": scope,
        "bundle_name": bundle["name"] if bundle else scope,
    }


@app.get("/api/stream/{item_id}")
def stream_audio(item_id: str, request: Request, token: str = Query(...), enhanced: int = Query(0)):
    auth = _verify_token(token)
    item = ITEMS_BY_ID.get(item_id)
    if not item or item["ext"] != ".mp3":
        raise HTTPException(status_code=404, detail="Audio not found")
    lic = auth["license"]
    bundle = db.get_bundle(lic["bundle_id"]) if lic.get("bundle_id") else None
    if not _bundle_allows_item(bundle, item, lic["course_scope"]):
        raise HTTPException(status_code=403, detail="Item not included in your license")
    if not request.headers.get("range") or request.headers.get("range", "").startswith("bytes=0-"):
        ip = request.client.host if request.client else ""
        db.log_stream(auth["k"], auth["d"], item_id, item["name"], ip)
    fp = drive_proxy.ensure_cached(item)
    if enhanced == 1:
        fp = audio_enhancer.enhance_audio_low_resource(fp, item_id)
    return drive_proxy.stream_range_response(fp, request, "audio/mpeg")


@app.get("/api/doc/{item_id}")
def view_doc(item_id: str, request: Request, token: str = Query(...)):
    auth = _verify_token(token)
    item = ITEMS_BY_ID.get(item_id)
    if not item or item["ext"] not in (".pdf", ".html", ".md", ".txt"):
        raise HTTPException(status_code=404, detail="Document not found")
    lic = auth["license"]
    bundle = db.get_bundle(lic["bundle_id"]) if lic.get("bundle_id") else None
    if not _bundle_allows_item(bundle, item, lic["course_scope"]):
        raise HTTPException(status_code=403, detail="Document not included in your license")
    fp = drive_proxy.ensure_cached(item)
    mime = {".pdf": "application/pdf", ".html": "text/html; charset=utf-8", ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8"}.get(item["ext"], "application/octet-stream")
    return drive_proxy.stream_range_response(fp, request, mime)


@app.get("/api/progress")
def get_progress(token: str = Query(...), item_id: str = Query(...)):
    auth = _verify_token(token)
    return db.get_progress(auth["k"], item_id) or {"position_sec": 0.0, "duration_sec": 0.0}


@app.post("/api/progress")
def post_progress(req: ProgressReq):
    auth = _verify_token(req.token)
    db.save_progress(auth["k"], req.item_id, req.position_sec, req.duration_sec)
    return {"ok": True}


@app.get("/api/admin/catalog-options")
def admin_catalog_options(request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    courses = sorted(CATALOG_TREE["audiobooks"].keys())
    subjects = sorted({s for subjs in CATALOG_TREE["audiobooks"].values() for s in subjs.keys()})
    ab_types = sorted({t for subjs in CATALOG_TREE["audiobooks"].values() for types in subjs.values() for t in types.keys()})
    notes_cats = sorted(CATALOG_TREE["notes"].keys())
    items = [
        {"id": it["id"], "name": it["name"], "course": it.get("course", ""), "subject": it.get("subject", ""), "ab_type": it.get("ab_type", ""), "size_mb": it.get("size_mb", 0)}
        for it in ITEMS_BY_ID.values() if it.get("ext") == ".mp3"
    ]
    return {"courses": courses, "subjects": subjects, "ab_types": ab_types, "notes_categories": notes_cats, "items": items}


@app.get("/api/admin/bundles")
def admin_list_bundles(request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    return {"bundles": db.list_bundles()}


@app.post("/api/admin/bundles")
def admin_create_bundle(req: BundleReq, request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    res = db.create_bundle(req.name, req.description, req.price_inr, req.courses, req.subjects, req.ab_types, req.item_ids, req.notes_categories)
    bid = res["id"] if isinstance(res, dict) else res
    return {"ok": True, "bundle_id": bid, "bundle": res}


@app.delete("/api/admin/bundles/{bundle_id}")
def admin_delete_bundle(bundle_id: str, request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    ok = db.delete_bundle(bundle_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Bundle not found")
    return {"ok": True}


@app.get("/api/admin/stats")
def admin_stats(request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    st = db.get_stats()
    st["catalog_files"] = CATALOG_TREE["total_files"]
    return st


@app.get("/api/admin/licenses")
def admin_licenses(request: Request, search: str = "", limit: int = 200, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    return {"items": db.list_licenses(limit=limit, search=search)}


@app.post("/api/admin/generate")
def admin_generate(req: BulkGenReq, request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    cnt = max(1, min(req.count, 2000))
    keys = db.generate_bulk_keys(cnt, req.course_scope, req.valid_days, req.note, req.bundle_id, req.price_inr)
    return {"created": len(keys), "sample": keys[:10]}


@app.post("/api/admin/status")
def admin_status(req: StatusReq, request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    if not db.set_key_status(req.key, req.status):
        raise HTTPException(status_code=404, detail="Key not found")
    return {"ok": True}


@app.get("/api/admin/export")
def admin_export(request: Request, course_scope: str = "", x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    csv_txt = db.export_csv(course_scope)
    return Response(content=csv_txt, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=rbse_license_keys.csv"})


@app.get("/", response_class=HTMLResponse)
def index_page():
    return open(os.path.join(FRONTEND_DIR, "index.html"), encoding="utf-8").read()


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    if not _is_android_request(request):
        return HTMLResponse(
            "<html><body style='background:#0b1120;color:#f87171;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;text-align:center'><div><h1>403 — Android-Only Admin Panel</h1><p style='color:#94a3b8'>This Admin Panel is restricted to Android devices only. Use the Student App on macOS and Windows.</p></div></body></html>",
            status_code=403,
        )
    return open(os.path.join(FRONTEND_DIR, "admin.html"), encoding="utf-8").read()


@app.get("/api/admin/backup-status")
def admin_backup_status(request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    return db.get_sync_status()


@app.post("/api/admin/backup-now")
def admin_backup_now(request: Request, x_admin_pin: str | None = Header(default=None), x_client_platform: str | None = Header(default=None)):
    _require_admin(request, x_admin_pin, x_client_platform)
    return db.sync_to_drive_now(reason="admin_manual")


@app.get("/api/app-version")
def app_version():
    return {
        "version": os.environ.get("APP_VERSION", "2.2.0"),
        "min_version": "1.0.0",
        "notes": os.environ.get("APP_UPDATE_NOTES", "3-Step Flow: Subject → Audio Type → Chapter & Topic List"),
        "download_url": os.environ.get("APP_DOWNLOAD_URL", "https://rbse-audiobook-backend.onrender.com/"),
        "force_update": os.environ.get("APP_FORCE_UPDATE", "0") == "1",
    }


@app.get("/manifest.json")
def pwa_manifest():
    return {
        "name": "RBSE Master Audiobooks",
        "short_name": "RBSE Audio",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b1120",
        "theme_color": "#2563eb",
    }
