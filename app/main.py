"""FastAPI entrypoint for the StarMaker Go Live standalone studio."""
import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import shutil
import threading
import uuid
from dataclasses import dataclass
from typing import Dict, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import SessionStore, login_with_email, login_with_tokens, sanitize_account
from .flavors import FLAVORS, get_flavor
from .live_client import LiveApiError, LiveClient
from .streamer import BroadcastManager


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.abspath(os.environ.get("GOLIVE_DATA_DIR") or os.path.join(BASE_DIR, "..", "data"))
DEFAULT_MEDIA_DIR = os.path.abspath(os.environ.get("GOLIVE_MEDIA_DIR") or os.path.join(DATA_DIR, "media"))
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv", ".m4v"}
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
ALLOWED_AUDIO_EXTS = {".mp3", ".aac", ".wav", ".m4a", ".ogg", ".flac"}


def _classify_media_kind(ext: str) -> str:
    low = ext.lower()
    if low in ALLOWED_VIDEO_EXTS:
        return "video"
    if low in ALLOWED_IMAGE_EXTS:
        return "image"
    if low in ALLOWED_AUDIO_EXTS:
        return "audio"
    return "other"


def _sanitize_filename(name: str) -> str:
    base = os.path.basename(name or "upload.mp4")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or f"media_{uuid.uuid4().hex[:8]}.mp4"


class LoginRequest(BaseModel):
    mode: str = Field(default="email", description="'email' or 'token'")
    email: str = ""
    password: str = ""
    uid: Optional[int] = None
    oauth_token: str = ""
    oauth_token_secret: str = ""
    nickname: str = ""
    device_id: str = ""


class PrepareRequest(BaseModel):
    uid: str
    flavor: str = "org"
    live_name: str = ""
    support_protocal: str = ""
    use_kax_relay: bool = False


class StartLiveRequest(BaseModel):
    uid: str
    flavor: str = "org"
    live_id: Optional[int] = None
    title: str = ""
    category_id: int = 1
    city: str = ""
    lat: float = 0.0
    lon: float = 0.0
    ip: str = "49.36.1.1"
    is_inform_fans: bool = False
    channel_type: int = 0
    bg_mix_mode: int = 0
    media_mode: str = "none"
    source_path: str = ""
    audio_path: str = ""
    connect_gateway: bool = True
    kax_play_url: str = ""
    custom_push_url: str = ""


class StopLiveRequest(BaseModel):
    is_send_msg: bool = False


class ChatRequest(BaseModel):
    text: str


class RtcTokenRequestModel(BaseModel):
    uid: str
    flavor: str = "org"
    room_id: int
    scenes: list[str] = Field(default_factory=lambda: ["join"])


SESSION_COOKIE_NAME = "golive_sid"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass
class WorkspaceContext:
    """Per-browser isolated accounts & active broadcast state (media library remains shared)."""

    workspace_id: str
    store: SessionStore
    manager: BroadcastManager


def _load_or_create_secret(data_dir: str, explicit_secret: Optional[str] = None) -> bytes:
    env_secret = (explicit_secret if explicit_secret is not None else os.environ.get("GOLIVE_SECRET_KEY", "")).strip()
    if env_secret:
        return env_secret.encode("utf-8")
    os.makedirs(data_dir, exist_ok=True)
    secret_path = os.path.join(data_dir, ".session_secret")
    if os.path.isfile(secret_path):
        with open(secret_path, "r", encoding="utf-8") as fh:
            existing = fh.read().strip()
        if existing:
            return existing.encode("utf-8")
    generated = secrets.token_hex(32)
    with open(secret_path, "w", encoding="utf-8") as fh:
        fh.write(generated)
    return generated.encode("utf-8")


def _sign_workspace_id(workspace_id: str, secret: bytes) -> str:
    sig = hmac.new(secret, workspace_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{workspace_id}.{sig}"


def _verify_workspace_cookie(cookie_val: Optional[str], secret: bytes) -> Optional[str]:
    if not cookie_val or "." not in cookie_val:
        return None
    wid, sig = cookie_val.split(".", 1)
    if not _HEX32_RE.match(wid) or not _HEX32_RE.match(sig):
        return None
    expected = hmac.new(secret, wid.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if secrets.compare_digest(sig, expected):
        return wid
    return None


def create_app(
    session_store: Optional[SessionStore] = None,
    live_client: Optional[LiveClient] = None,
    broadcast_manager: Optional[BroadcastManager] = None,
    media_dir: Optional[str] = None,
    auth_user: Optional[str] = None,
    auth_pass: Optional[str] = None,
    data_dir: Optional[str] = None,
    secret_key: Optional[str] = None,
    live_client_factory=None,
) -> FastAPI:
    """Create and configure the standalone Go Live FastAPI application."""
    resolved_data_dir = os.path.abspath(data_dir or DATA_DIR)
    os.makedirs(resolved_data_dir, exist_ok=True)
    resolved_media_dir = os.path.abspath(media_dir or (os.path.join(resolved_data_dir, "media") if data_dir else DEFAULT_MEDIA_DIR))
    os.makedirs(resolved_media_dir, exist_ok=True)

    client = live_client or LiveClient()
    # Single-tenant mode is preserved only when callers explicitly inject store/manager (e.g. unit tests).
    multi_user = session_store is None and broadcast_manager is None
    secret_bytes = _load_or_create_secret(resolved_data_dir, explicit_secret=secret_key)

    app = FastAPI(title="StarMaker Go Live Studio", version="1.0.0")
    app.state.live_client = client
    app.state.data_dir = resolved_data_dir
    app.state.media_dir = resolved_media_dir
    app.state.multi_user = multi_user

    workspaces: Dict[str, WorkspaceContext] = {}
    workspaces_lock = threading.Lock()
    workspaces_root = os.path.abspath(os.path.join(resolved_data_dir, "workspaces"))

    if not multi_user:
        single_store = session_store or SessionStore(os.path.join(resolved_data_dir, "sessions.json"))
        single_manager = broadcast_manager or BroadcastManager(live_client=client)
        single_ctx = WorkspaceContext("default", single_store, single_manager)
        app.state.store = single_store
        app.state.manager = single_manager
    else:
        single_ctx = None
        app.state.store = None
        app.state.manager = None

    def _get_workspace_for_id(wid: str) -> WorkspaceContext:
        if single_ctx is not None:
            return single_ctx
        with workspaces_lock:
            ctx = workspaces.get(wid)
            if ctx is None:
                ws_dir = os.path.join(workspaces_root, wid)
                os.makedirs(ws_dir, exist_ok=True)
                ws_client = live_client_factory() if live_client_factory else client
                ctx = WorkspaceContext(
                    workspace_id=wid,
                    store=SessionStore(os.path.join(ws_dir, "sessions.json")),
                    manager=BroadcastManager(live_client=ws_client),
                )
                workspaces[wid] = ctx
            return ctx

    def _ctx(request: Request) -> WorkspaceContext:
        if single_ctx is not None:
            return single_ctx
        wid = getattr(request.state, "workspace_id", None)
        if not wid:
            wid = _verify_workspace_cookie(request.cookies.get(SESSION_COOKIE_NAME), secret_bytes) or uuid.uuid4().hex
            request.state.workspace_id = wid
        return _get_workspace_for_id(wid)

    # Register workspace cookie middleware BEFORE basic auth so basic auth runs first.
    if multi_user:
        @app.middleware("http")
        async def _workspace_session_middleware(request: Request, call_next):
            path = request.url.path
            if path == "/health" or path.startswith("/static"):
                return await call_next(request)
            wid = _verify_workspace_cookie(request.cookies.get(SESSION_COOKIE_NAME), secret_bytes)
            needs_cookie = wid is None
            if wid is None:
                wid = uuid.uuid4().hex
            request.state.workspace_id = wid
            response = await call_next(request)
            if needs_cookie:
                response.set_cookie(
                    key=SESSION_COOKIE_NAME,
                    value=_sign_workspace_id(wid, secret_bytes),
                    max_age=365 * 24 * 3600,
                    httponly=True,
                    samesite="lax",
                )
            return response

    basic_user = (os.environ.get("GOLIVE_AUTH_USER", "") if auth_user is None else auth_user).strip()
    basic_pass = os.environ.get("GOLIVE_AUTH_PASS", "") if auth_pass is None else auth_pass

    if basic_user and basic_pass:
        @app.middleware("http")
        async def _basic_auth_guard(request: Request, call_next):
            if request.url.path == "/health":
                return await call_next(request)
            header = request.headers.get("authorization") or ""
            authorized = False
            if header.lower().startswith("basic "):
                try:
                    raw_creds = base64.b64decode(header.split(" ", 1)[1].strip()).decode("utf-8")
                    if ":" in raw_creds:
                        u, p = raw_creds.split(":", 1)
                        authorized = secrets.compare_digest(u, basic_user) and secrets.compare_digest(p, basic_pass)
                except (binascii.Error, UnicodeDecodeError, ValueError):
                    authorized = False
            if not authorized:
                return Response(
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="StarMaker Go Live Studio"'},
                    content="Authentication required",
                )
            return await call_next(request)

    if os.path.isdir(STATIC_DIR):
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/health")
    def health():
        if single_ctx is not None:
            live_state = single_ctx.manager.status().get("state", "idle")
            active = 1 if live_state == "live" else 0
        else:
            with workspaces_lock:
                active = sum(1 for ctx in workspaces.values() if ctx.manager.status().get("state") == "live")
            live_state = "live" if active else "idle"
        return {
            "status": "ok",
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "live_state": live_state,
            "active_broadcasts": active,
        }

    @app.get("/")
    def index():
        index_path = os.path.join(STATIC_DIR, "index.html")
        if os.path.isfile(index_path):
            return FileResponse(index_path)
        return {"status": "ok", "app": "StarMaker Go Live Studio"}

    @app.get("/api/flavors")
    def list_flavors():
        return {
            "flavors": [spec.to_public_dict() for spec in FLAVORS.values()],
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
        }

    @app.get("/api/accounts")
    def list_accounts(request: Request):
        return {"accounts": _ctx(request).store.list_public()}

    @app.post("/api/accounts/login")
    def account_login(request: Request, body: LoginRequest):
        ctx = _ctx(request)
        try:
            mode = (body.mode or "email").strip().lower()
            if mode == "token":
                if not body.uid:
                    raise ValueError("Numeric UID is required for token login.")
                acc = login_with_tokens(
                    uid=body.uid,
                    oauth_token=body.oauth_token,
                    oauth_token_secret=body.oauth_token_secret,
                    nickname=body.nickname,
                    email=body.email,
                    device_id=body.device_id,
                )
            else:
                acc = login_with_email(body.email, body.password)
            ctx.store.upsert(acc)
            return {"success": True, "account": sanitize_account(acc)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Login failed: {exc}") from exc

    @app.delete("/api/accounts/{uid}")
    def delete_account(request: Request, uid: str):
        deleted = _ctx(request).store.delete(uid)
        if not deleted:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"deleted": True, "uid": uid}

    def _require_account(ctx: WorkspaceContext, uid: str):
        acc = ctx.store.get(uid)
        if not acc:
            raise HTTPException(status_code=404, detail=f"Account {uid} is not logged in")
        return acc

    @app.post("/api/live/pre")
    def live_prepare(request: Request, body: PrepareRequest):
        ctx = _ctx(request)
        acc = _require_account(ctx, body.uid)
        try:
            get_flavor(body.flavor)
            pre = ctx.manager.prepare(
                account=acc,
                flavor_key=body.flavor,
                live_name=body.live_name,
                support_protocal=body.support_protocal,
                use_kax_relay=body.use_kax_relay,
            )
            return {"success": True, "prepared": pre}
        except LiveApiError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/sdk-conf")
    def live_sdk_conf(request: Request, uid: str, flavor: str = "org"):
        ctx = _ctx(request)
        acc = _require_account(ctx, uid)
        try:
            conf = ctx.manager.live_client.get_sdk_conf(acc, flavor)
            return {"success": True, "flavor": flavor, "config": conf}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/rtc-token")
    def live_rtc_token(request: Request, body: RtcTokenRequestModel):
        ctx = _ctx(request)
        acc = _require_account(ctx, body.uid)
        try:
            tokens = ctx.manager.live_client.get_rtc_tokens(acc, body.flavor, body.room_id, body.scenes)
            return {"success": True, "tokens": tokens}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/start")
    def live_start(request: Request, body: StartLiveRequest):
        ctx = _ctx(request)
        acc = _require_account(ctx, body.uid)
        try:
            status = ctx.manager.start(
                account=acc,
                flavor_key=body.flavor,
                title=body.title,
                category_id=body.category_id,
                city=body.city,
                lat=body.lat,
                lon=body.lon,
                ip=body.ip,
                is_inform_fans=body.is_inform_fans,
                channel_type=body.channel_type,
                bg_mix_mode=body.bg_mix_mode,
                media_mode=body.media_mode,
                source_path=body.source_path,
                audio_path=body.audio_path,
                connect_gateway=body.connect_gateway,
                live_id=body.live_id,
                kax_play_url=body.kax_play_url,
                custom_push_url=body.custom_push_url,
            )
            return {"success": True, "status": status}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/alive")
    def live_alive(request: Request):
        try:
            return _ctx(request).manager.ping_alive()
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/stop")
    def live_stop(request: Request, body: StopLiveRequest):
        return _ctx(request).manager.stop(is_send_msg=body.is_send_msg)

    @app.post("/api/live/chat")
    def live_chat(request: Request, body: ChatRequest):
        try:
            return _ctx(request).manager.send_chat(body.text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/status")
    def live_status(request: Request):
        return _ctx(request).manager.status()

    @app.get("/api/live/verify")
    def live_verify(request: Request, uid: str, flavor: str = "org", target_uid: Optional[int] = None):
        ctx = _ctx(request)
        acc = _require_account(ctx, uid)
        try:
            return {"success": True, "live": ctx.manager.live_client.get_live_status(acc, flavor, user_id=target_uid)}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _safe_media_path(filename: str) -> str:
        clean_name = os.path.basename(filename or "")
        target = os.path.abspath(os.path.join(resolved_media_dir, clean_name))
        if not clean_name or os.path.dirname(target) != resolved_media_dir:
            raise HTTPException(status_code=400, detail="Invalid media filename")
        return target

    @app.get("/api/media/files")
    def list_media_files():
        items = []
        if os.path.isdir(resolved_media_dir):
            for fn in os.listdir(resolved_media_dir):
                full = os.path.join(resolved_media_dir, fn)
                if not os.path.isfile(full):
                    continue
                stat = os.stat(full)
                _, ext = os.path.splitext(fn)
                items.append(
                    {
                        "name": fn,
                        "path": full,
                        "size": stat.st_size,
                        "mtime": stat.st_mtime,
                        "kind": _classify_media_kind(ext),
                        "url": f"/api/media/raw/{fn}",
                    }
                )
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return {"files": items}

    @app.post("/api/media/upload")
    async def upload_media_file(file: UploadFile = File(...)):
        safe_name = _sanitize_filename(file.filename or "video.mp4")
        stem, ext = os.path.splitext(safe_name)
        kind = _classify_media_kind(ext)
        if kind == "other":
            raise HTTPException(status_code=400, detail=f"Unsupported file extension '{ext}'. Upload a video, image, or audio file.")

        unique_name = f"{stem}_{uuid.uuid4().hex[:6]}{ext.lower()}"
        dest = _safe_media_path(unique_name)
        total_size = 0
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_size += len(chunk)
                out.write(chunk)
        await file.close()

        return {
            "success": True,
            "file": {
                "name": unique_name,
                "path": dest,
                "size": total_size,
                "kind": kind,
                "url": f"/api/media/raw/{unique_name}",
            },
        }

    @app.get("/api/media/raw/{filename}")
    def get_media_file(filename: str):
        target = _safe_media_path(filename)
        if not os.path.isfile(target):
            raise HTTPException(status_code=404, detail="Media file not found")
        return FileResponse(target)

    @app.delete("/api/media/files/{filename}")
    def delete_media_file(filename: str):
        target = _safe_media_path(filename)
        if not os.path.isfile(target):
            raise HTTPException(status_code=404, detail="Media file not found")
        os.remove(target)
        return {"deleted": True, "name": os.path.basename(target)}

    return app


app = create_app()
