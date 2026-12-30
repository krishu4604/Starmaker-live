"""FastAPI entrypoint for the StarMaker Go Live standalone studio."""
import base64
import binascii
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import shutil
import threading
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import SessionStore, login_with_email, login_with_tokens, sanitize_account
from .flavors import FLAVORS, get_flavor
from .ktv_route import KtvRouteManager
from .live_client import LiveApiError, LiveClient
from .live_route import LiveRouteManager
from .route_acl import (
    BruteForceLimiter,
    KTV_PIN_MIN_LEN,
    LIVE_PIN_MIN_LEN,
    OWNER_KEY_MIN_LEN,
    ROUTE_COOKIE_NAME,
    RouteAccessStore,
    normalize_target_list,
    owner_key_fingerprint,
    sign_route_cookie,
    verify_route_cookie,
    workspace_tag,
)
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


class RouteOwnerAuthRequest(BaseModel):
    owner_key: str


class RouteRedeemRequest(BaseModel):
    code: str


class RouteAccessRequestCreate(BaseModel):
    note: str = ""


class RouteInviteCreateRequest(BaseModel):
    label: str = ""
    ttl_minutes: int = 60
    max_uses: int = 1
    allowed_targets: str = ""


class RouteApproveRequest(BaseModel):
    ttl_minutes: int = 60
    allowed_targets: str = ""


class RouteVerifyRequest(BaseModel):
    uid: str
    target_uid: str = ""
    target_sid: str = ""
    share_link: str = ""


class RouteStartRequest(BaseModel):
    uid: str
    target_uid: str = ""
    target_sid: str = ""
    share_link: str = ""
    media_mode: str = "media_file"
    source_path: str = ""
    audio_path: str = ""
    custom_kax_url: str = ""


class StudioUnlockRequest(BaseModel):
    secret: str
    mode: str = "auto"


class KtvVerifyRequest(BaseModel):
    uid: str
    flavor: str = "org"
    room_query: str = ""
    target_uid: str = ""
    target_sid: str = ""
    room_password: str = ""


class KtvStartRequest(BaseModel):
    uid: str
    flavor: str = "org"
    room_query: str = ""
    target_uid: str = ""
    target_sid: str = ""
    room_password: str = ""
    media_mode: str = "audio_file"
    audio_path: str = ""
    custom_push_url: str = ""


SESSION_COOKIE_NAME = "golive_sid"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass
class WorkspaceContext:
    """Per-browser isolated accounts & active broadcast state (media library remains shared)."""

    workspace_id: str
    store: SessionStore
    manager: BroadcastManager
    route_manager: LiveRouteManager
    ktv_manager: KtvRouteManager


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
    owner_key: Optional[str] = None,
    ktv_pin: Optional[str] = None,
    normal_live_pin: Optional[str] = None,
    route_manager: Optional[LiveRouteManager] = None,
    ktv_manager: Optional[KtvRouteManager] = None,
    gateway_factory=None,
) -> FastAPI:
    """Create and configure the standalone Go Live FastAPI application."""
    resolved_data_dir = os.path.abspath(data_dir or DATA_DIR)
    os.makedirs(resolved_data_dir, exist_ok=True)
    resolved_media_dir = os.path.realpath(media_dir or (os.path.join(resolved_data_dir, "media") if data_dir else DEFAULT_MEDIA_DIR))
    os.makedirs(resolved_media_dir, exist_ok=True)

    client = live_client or LiveClient()
    # Single-tenant mode is preserved only when callers explicitly inject store/manager (e.g. unit tests).
    multi_user = session_store is None and broadcast_manager is None
    secret_bytes = _load_or_create_secret(resolved_data_dir, explicit_secret=secret_key)
    raw_owner_key = (os.environ.get("GOLIVE_OWNER_KEY", "") if owner_key is None else owner_key).strip()
    owner_configured = len(raw_owner_key) >= OWNER_KEY_MIN_LEN
    expected_owner_fp = owner_key_fingerprint(secret_bytes, raw_owner_key) if owner_configured else ""
    raw_ktv_pin = (os.environ.get("GOLIVE_KTV_PIN", "") if ktv_pin is None else ktv_pin).strip()
    raw_normal_pin = (os.environ.get("GOLIVE_NORMAL_PIN", "") if normal_live_pin is None else normal_live_pin).strip()
    ktv_collides = bool(raw_ktv_pin) and (
        (owner_configured and secrets.compare_digest(raw_ktv_pin, raw_owner_key))
        or (bool(raw_normal_pin) and secrets.compare_digest(raw_ktv_pin, raw_normal_pin))
    )
    normal_collides = bool(raw_normal_pin) and (
        (owner_configured and secrets.compare_digest(raw_normal_pin, raw_owner_key))
        or (bool(raw_ktv_pin) and secrets.compare_digest(raw_normal_pin, raw_ktv_pin))
    )
    pin_collision = ktv_collides or normal_collides
    ktv_pin_configured = len(raw_ktv_pin) >= KTV_PIN_MIN_LEN and not ktv_collides
    normal_pin_configured = len(raw_normal_pin) >= LIVE_PIN_MIN_LEN and not normal_collides
    expected_ktv_fp = owner_key_fingerprint(secret_bytes, f"ktv:{raw_ktv_pin}") if ktv_pin_configured else ""
    expected_normal_fp = owner_key_fingerprint(secret_bytes, f"live_only:{raw_normal_pin}") if normal_pin_configured else ""
    studio_gate_active = multi_user or owner_configured or bool(raw_ktv_pin) or bool(raw_normal_pin)
    route_acl = RouteAccessStore(os.path.join(resolved_data_dir, "route_acl.json"))
    route_limiter = BruteForceLimiter()
    request_limiter = BruteForceLimiter(max_failures=3, window_sec=600, lockout_sec=300)

    workspaces: Dict[str, WorkspaceContext] = {}
    workspaces_lock = threading.Lock()
    workspaces_root = os.path.abspath(os.path.join(resolved_data_dir, "workspaces"))
    single_ctx: Optional[WorkspaceContext] = None

    @asynccontextmanager
    async def _lifespan(fastapi_app: FastAPI):
        try:
            yield
        finally:
            if single_ctx is not None:
                single_ctx.ktv_manager.stop(reason="Server shutting down")
                single_ctx.route_manager.stop(reason="Server shutting down")
                single_ctx.manager.stop()
            else:
                with workspaces_lock:
                    snapshot = list(workspaces.values())
                for ctx_item in snapshot:
                    ctx_item.ktv_manager.stop(reason="Server shutting down")
                    ctx_item.route_manager.stop(reason="Server shutting down")
                    ctx_item.manager.stop()

    app = FastAPI(title="StarMaker Go Live Studio", version="1.0.0", lifespan=_lifespan)
    app.state.live_client = client
    app.state.data_dir = resolved_data_dir
    app.state.media_dir = resolved_media_dir
    app.state.multi_user = multi_user
    app.state.route_acl = route_acl

    if not multi_user:
        single_store = session_store or SessionStore(os.path.join(resolved_data_dir, "sessions.json"))
        single_manager = broadcast_manager or BroadcastManager(live_client=client)
        single_route = route_manager or LiveRouteManager(live_client=client, gateway_factory=gateway_factory)
        single_ktv = ktv_manager or KtvRouteManager(live_client=client, gateway_factory=gateway_factory)
        single_ctx = WorkspaceContext("default", single_store, single_manager, single_route, single_ktv)
        app.state.store = single_store
        app.state.manager = single_manager
        app.state.route_manager = single_route
        app.state.ktv_manager = single_ktv
    else:
        app.state.store = None
        app.state.manager = None
        app.state.route_manager = None
        app.state.ktv_manager = None

    def _get_workspace_for_id(wid: str) -> WorkspaceContext:
        if single_ctx is not None:
            return single_ctx
        with workspaces_lock:
            ctx = workspaces.get(wid)
            if ctx is None:
                if len(workspaces) >= 500:
                    idle_keys = [
                        k
                        for k, v in workspaces.items()
                        if v.manager.state == "idle"
                        and v.route_manager.state == "idle"
                        and v.ktv_manager.state == "idle"
                        and not v.store.list_public()
                    ]
                    for k in idle_keys[:100]:
                        del workspaces[k]
                ws_dir = os.path.join(workspaces_root, wid)
                ws_client = live_client_factory() if live_client_factory else client
                ctx = WorkspaceContext(
                    workspace_id=wid,
                    store=SessionStore(os.path.join(ws_dir, "sessions.json")),
                    manager=BroadcastManager(live_client=ws_client),
                    route_manager=LiveRouteManager(live_client=ws_client, gateway_factory=gateway_factory),
                    ktv_manager=KtvRouteManager(live_client=ws_client, gateway_factory=gateway_factory),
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

    def _is_https(request: Request) -> bool:
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[-1].strip().lower()
        return proto == "https" or request.url.scheme.lower() == "https"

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
                    secure=_is_https(request),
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
        _require_live_access(request, ctx)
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
        _require_live_access(request, ctx)
        acc = _require_account(ctx, uid)
        try:
            conf = ctx.manager.live_client.get_sdk_conf(acc, flavor)
            return {"success": True, "flavor": flavor, "config": conf}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/rtc-token")
    def live_rtc_token(request: Request, body: RtcTokenRequestModel):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        acc = _require_account(ctx, body.uid)
        try:
            tokens = ctx.manager.live_client.get_rtc_tokens(acc, body.flavor, body.room_id, body.scenes)
            return {"success": True, "tokens": tokens}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/start")
    def live_start(request: Request, body: StartLiveRequest):
        ctx = _ctx(request)
        grant = _require_live_access(request, ctx)
        acc = _require_account(ctx, body.uid)
        src_path, aud_path, kax_url, custom_push = _validate_normal_live_media(
            body.media_mode,
            body.source_path,
            body.audio_path,
            body.kax_play_url,
            body.custom_push_url,
            grant,
        )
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
                source_path=src_path,
                audio_path=aud_path,
                connect_gateway=body.connect_gateway,
                live_id=body.live_id,
                kax_play_url=kax_url,
                custom_push_url=custom_push,
            )
            return {"success": True, "status": status}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/alive")
    def live_alive(request: Request):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        try:
            return ctx.manager.ping_alive()
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/stop")
    def live_stop(request: Request, body: StopLiveRequest):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        return ctx.manager.stop(is_send_msg=body.is_send_msg)

    @app.post("/api/live/chat")
    def live_chat(request: Request, body: ChatRequest):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        try:
            return ctx.manager.send_chat(body.text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/status")
    def live_status(request: Request):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        return ctx.manager.status()

    @app.get("/api/live/verify")
    def live_verify(request: Request, uid: str, flavor: str = "org", target_uid: Optional[int] = None):
        ctx = _ctx(request)
        _require_live_access(request, ctx)
        acc = _require_account(ctx, uid)
        try:
            return {"success": True, "live": ctx.manager.live_client.get_live_status(acc, flavor, user_id=target_uid)}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _client_ip(request: Request) -> str:
        direct = request.client.host if request.client and request.client.host else ""
        trust_proxy = False
        if direct:
            try:
                ip_obj = ipaddress.ip_address(direct)
                trust_proxy = ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved
            except ValueError:
                trust_proxy = False
        if trust_proxy:
            xff_parts = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
            if xff_parts:
                # Use the rightmost IP appended by the reverse proxy edge (cannot be forged by client).
                try:
                    return str(ipaddress.ip_address(xff_parts[-1]))
                except ValueError:
                    pass
        return direct or "local"

    def _limiter_keys(request: Request, wid: str, scope: str) -> list[str]:
        return [f"{scope}:ip:{_client_ip(request)}", f"{scope}:ws:{wid}"]

    def _verify_same_origin(request: Request) -> None:
        sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch == "cross-site":
            raise HTTPException(status_code=403, detail="Cross-site Live Route request blocked.")
        origin = (request.headers.get("origin") or "").strip()
        if origin and origin.lower() != "null":
            host = (request.headers.get("host") or "").strip().lower()
            parsed_origin = urllib.parse.urlparse(origin)
            if host and parsed_origin.netloc.lower() != host:
                raise HTTPException(status_code=403, detail="Origin mismatch on Live Route request.")

    def _resolve_route_grant(request: Request, ctx: WorkspaceContext) -> tuple[Optional[Dict[str, Any]], bool]:
        cookie_val = request.cookies.get(ROUTE_COOKIE_NAME)
        parsed = verify_route_cookie(cookie_val, secret_bytes, ctx.workspace_id)
        if parsed:
            grant = route_acl.get_active_grant(
                parsed["grant_id"],
                ctx.workspace_id,
                expected_owner_fp=expected_owner_fp,
                expected_ktv_fp=expected_ktv_fp,
                expected_live_only_fp=expected_normal_fp,
            )
            if grant:
                return grant, False
        approved = route_acl.find_active_grant_for_workspace(ctx.workspace_id, expected_owner_fp)
        if approved:
            return approved, True
        return None, False

    def _scope_for_grant(grant: Optional[Dict[str, Any]]) -> str:
        if not grant:
            return "locked"
        role = grant.get("role")
        if role == "owner":
            return "live_full"
        if role == "live_only":
            return "live_only"
        if role == "ktv_only":
            return "ktv_only"
        if role == "user":
            return "live_route"
        return "locked"

    def _require_live_access(request: Request, ctx: WorkspaceContext) -> Optional[Dict[str, Any]]:
        if not studio_gate_active:
            return None
        if request.method.upper() != "GET":
            _verify_same_origin(request)
        grant, _ = _resolve_route_grant(request, ctx)
        if not grant or grant.get("role") not in ("owner", "live_only"):
            raise HTTPException(
                status_code=403,
                detail="Normal Live locked. Enter the Normal Live PIN or Live Password to access Normal Go Live.",
            )
        return grant

    def _require_ktv_access(request: Request, ctx: WorkspaceContext) -> Optional[Dict[str, Any]]:
        if not studio_gate_active:
            return None
        if request.method.upper() != "GET":
            _verify_same_origin(request)
        grant, _ = _resolve_route_grant(request, ctx)
        if not grant or grant.get("role") not in ("ktv_only", "owner"):
            raise HTTPException(
                status_code=403,
                detail="KTV Route locked. Enter the KTV PIN or Live Password to unlock.",
            )
        return grant

    def _set_route_cookie(request: Request, response: Response, grant: Dict[str, Any]) -> None:
        token = sign_route_cookie(
            secret_bytes=secret_bytes,
            grant_id=str(grant["grant_id"]),
            workspace_id=str(grant["workspace_id"]),
            role=str(grant["role"]),
            expires_at=int(grant.get("expires_at") or 0),
        )
        exp = int(grant.get("expires_at") or 0)
        max_age = max(60, exp - int(time.time())) if exp > 0 else 30 * 24 * 3600
        response.set_cookie(
            key=ROUTE_COOKIE_NAME,
            value=token,
            max_age=max_age,
            httponly=True,
            samesite="strict",
            secure=_is_https(request),
        )

    def _require_route_grant(request: Request, ctx: WorkspaceContext, require_owner: bool = False) -> Dict[str, Any]:
        if request.method.upper() != "GET":
            _verify_same_origin(request)
        grant, _ = _resolve_route_grant(request, ctx)
        if not grant or grant.get("role") not in ("owner", "user"):
            raise HTTPException(status_code=403, detail="Live Route permission required. Ask the owner for access.")
        if require_owner and grant.get("role") != "owner":
            raise HTTPException(status_code=403, detail="Owner authorization required.")
        return grant

    def _stop_workspace_route(wid: str, reason: str) -> None:
        if single_ctx is not None:
            if wid == single_ctx.workspace_id:
                single_ctx.route_manager.stop(reason=reason)
                single_ctx.ktv_manager.stop(reason=reason)
            return
        with workspaces_lock:
            ctx_item = workspaces.get(wid)
        if ctx_item is not None:
            ctx_item.route_manager.stop(reason=reason)
            ctx_item.ktv_manager.stop(reason=reason)

    def _resolve_uploaded_media_file(raw_p: str, error_detail: str) -> str:
        candidate = os.path.realpath(raw_p if os.path.isabs(raw_p) else os.path.join(resolved_media_dir, os.path.basename(raw_p)))
        try:
            common = os.path.commonpath([resolved_media_dir, candidate])
        except ValueError:
            common = ""
        if common != resolved_media_dir or not os.path.isfile(candidate):
            raise HTTPException(status_code=403, detail=error_detail)
        return candidate

    def _validate_normal_live_media(
        media_mode: str,
        source_path: str,
        audio_path: str,
        kax_play_url: str,
        custom_push_url: str,
        grant: Optional[Dict[str, Any]],
    ) -> tuple[str, str, str, str]:
        mode = (media_mode or "none").strip().lower()
        clean_src = str(source_path or "").strip()
        clean_aud = str(audio_path or "").strip()
        clean_kax = str(kax_play_url or "").strip()
        clean_custom = str(custom_push_url or "").strip()
        is_owner = (grant is None) or (grant.get("role") == "owner")
        if not is_owner and (clean_kax or clean_custom):
            raise HTTPException(status_code=403, detail="Custom stream URL overrides are restricted to the Owner.")
        if mode == "stream_url":
            low = clean_src.lower()
            if not low.startswith(("http://", "https://", "rtmp://", "rtmps://")):
                raise HTTPException(status_code=400, detail="Stream URL must start with http://, https://, rtmp://, or rtmps://")
            return clean_src, "", clean_kax, clean_custom
        if mode in ("media_file", "image_audio") and not is_owner:
            resolved_src = _resolve_uploaded_media_file(clean_src, "Normal Live PIN sessions may only use uploaded gallery files for source_path.") if clean_src else ""
            resolved_aud = _resolve_uploaded_media_file(clean_aud, "Normal Live PIN sessions may only use uploaded gallery files for audio_path.") if clean_aud else ""
            return resolved_src, resolved_aud, clean_kax, clean_custom
        return clean_src, clean_aud, clean_kax, clean_custom

    def _validate_route_media(
        media_mode: str,
        source_path: str,
        audio_path: str,
        custom_kax_url: str,
        grant: Dict[str, Any],
    ) -> tuple[str, str, str]:
        mode = (media_mode or "media_file").strip().lower()
        clean_src = str(source_path or "").strip()
        clean_aud = str(audio_path or "").strip()
        clean_custom = str(custom_kax_url or "").strip()
        if clean_custom and grant.get("role") != "owner":
            raise HTTPException(status_code=403, detail="Custom kax URL override is restricted to the Owner.")
        if mode == "stream_url":
            low = clean_src.lower()
            if not (low.startswith("https://") or low.startswith("http://") or low.startswith("rtmp://") or low.startswith("rtmps://")):
                raise HTTPException(status_code=400, detail="Stream URL must start with http://, https://, rtmp://, or rtmps://")
            return clean_src, "", clean_custom
        if mode in ("media_file", "image_audio") and grant.get("role") != "owner":
            resolved_src = _resolve_uploaded_media_file(clean_src, "Permitted users may only select uploaded gallery files for source_path.") if clean_src else ""
            resolved_aud = _resolve_uploaded_media_file(clean_aud, "Permitted users may only select uploaded gallery files for audio_path.") if clean_aud else ""
            return resolved_src, resolved_aud, clean_custom
        return clean_src, clean_aud, clean_custom

    @app.get("/api/live-route/auth/state")
    def live_route_auth_state(request: Request, response: Response):
        ctx = _ctx(request)
        grant, should_cookie = _resolve_route_grant(request, ctx)
        if grant and should_cookie:
            _set_route_cookie(request, response, grant)
        req_status = route_acl.request_status_for_workspace(ctx.workspace_id)
        if not grant:
            return {
                "authorized": False,
                "role": None,
                "owner_configured": owner_configured,
                "workspace_tag": workspace_tag(secret_bytes, ctx.workspace_id),
                "request": req_status,
            }
        return {
            "authorized": True,
            "role": grant["role"],
            "label": grant.get("label", ""),
            "allowed_targets": list(grant.get("allowed_targets") or []),
            "expires_at": int(grant.get("expires_at") or 0),
            "owner_configured": owner_configured,
            "workspace_tag": workspace_tag(secret_bytes, ctx.workspace_id),
            "request": req_status,
        }

    @app.post("/api/live-route/auth/owner")
    def live_route_auth_owner(request: Request, response: Response, body: RouteOwnerAuthRequest):
        _verify_same_origin(request)
        ctx = _ctx(request)
        if not owner_configured:
            raise HTTPException(
                status_code=503,
                detail="Owner Master Key is not configured on this server. Set GOLIVE_OWNER_KEY (>= 8 chars) in environment variables.",
            )
        keys = _limiter_keys(request, ctx.workspace_id, "owner")
        allowed, wait_sec = route_limiter.check(keys)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Too many invalid attempts. Try again in {wait_sec}s.")
        submitted = (body.owner_key or "").strip()
        if not submitted or len(submitted) > 256 or not secrets.compare_digest(submitted, raw_owner_key):
            lock_sec = route_limiter.record_failure(keys)
            msg = f"Invalid Owner Key. Locked for {lock_sec}s." if lock_sec else "Invalid Owner Key."
            raise HTTPException(status_code=403, detail=msg)
        route_limiter.clear(keys)
        grant = route_acl.create_grant(
            workspace_id=ctx.workspace_id,
            role="owner",
            label="Owner Session",
            ttl_seconds=24 * 3600,
            owner_key_fp=expected_owner_fp,
        )
        _set_route_cookie(request, response, grant)
        return {"authorized": True, "role": "owner", "expires_at": grant["expires_at"]}

    @app.post("/api/live-route/auth/redeem")
    def live_route_auth_redeem(request: Request, response: Response, body: RouteRedeemRequest):
        _verify_same_origin(request)
        ctx = _ctx(request)
        keys = _limiter_keys(request, ctx.workspace_id, "redeem")
        allowed, wait_sec = route_limiter.check(keys)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Too many invalid access code attempts. Retry in {wait_sec}s.")
        grant = route_acl.redeem_invite(body.code, ctx.workspace_id)
        if not grant:
            lock_sec = route_limiter.record_failure(keys)
            msg = f"Invalid/expired access code. Locked for {wait_sec or lock_sec}s." if lock_sec else "Invalid, used, or expired access code."
            raise HTTPException(status_code=403, detail=msg)
        route_limiter.clear(keys)
        _set_route_cookie(request, response, grant)
        return {
            "authorized": True,
            "role": grant["role"],
            "label": grant.get("label", ""),
            "allowed_targets": list(grant.get("allowed_targets") or []),
            "expires_at": grant["expires_at"],
        }

    @app.post("/api/live-route/auth/request")
    def live_route_auth_request(request: Request, body: RouteAccessRequestCreate):
        _verify_same_origin(request)
        ctx = _ctx(request)
        req_keys = _limiter_keys(request, ctx.workspace_id, "req")
        allowed, wait_sec = request_limiter.check(req_keys)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Too many permission requests. Retry in {wait_sec}s.")
        try:
            rec = route_acl.submit_request(ctx.workspace_id, secret_bytes, note=body.note)
            request_limiter.record_failure(req_keys)
            return {
                "submitted": True,
                "request_id": rec["request_id"],
                "workspace_tag": rec["workspace_tag"],
                "status": rec["status"],
            }
        except ValueError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

    @app.post("/api/live-route/auth/logout")
    def live_route_auth_logout(request: Request, response: Response):
        _verify_same_origin(request)
        ctx = _ctx(request)
        grant, _ = _resolve_route_grant(request, ctx)
        if grant:
            ctx.route_manager.stop(reason="Signed out of Live Route")
            route_acl.revoke_grant(grant["grant_id"])
        response.delete_cookie(ROUTE_COOKIE_NAME)
        return {"authorized": False}

    @app.get("/api/live-route/admin/overview")
    def live_route_admin_overview(request: Request):
        ctx = _ctx(request)
        _require_route_grant(request, ctx, require_owner=True)
        snap = route_acl.admin_snapshot(secret_bytes)
        active_routes = []
        if single_ctx is not None:
            st = single_ctx.route_manager.status()
            if st["state"] == "routing":
                active_routes.append({"workspace_tag": workspace_tag(secret_bytes, single_ctx.workspace_id), **st})
        else:
            with workspaces_lock:
                items = list(workspaces.values())
            for item in items:
                st = item.route_manager.status()
                if st["state"] == "routing":
                    active_routes.append({"workspace_tag": workspace_tag(secret_bytes, item.workspace_id), **st})
        snap["active_routes"] = active_routes
        return snap

    @app.post("/api/live-route/admin/invites")
    def live_route_admin_create_invite(request: Request, body: RouteInviteCreateRequest):
        ctx = _ctx(request)
        _require_route_grant(request, ctx, require_owner=True)
        try:
            targets = normalize_target_list(body.allowed_targets)
            raw_code, meta = route_acl.create_invite(
                label=body.label,
                ttl_minutes=body.ttl_minutes,
                max_uses=body.max_uses,
                allowed_targets=targets,
            )
            return {"code": raw_code, "invite": meta}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live-route/admin/requests/{request_id}/approve")
    def live_route_admin_approve(request: Request, request_id: str, body: RouteApproveRequest):
        ctx = _ctx(request)
        _require_route_grant(request, ctx, require_owner=True)
        try:
            targets = normalize_target_list(body.allowed_targets)
            grant = route_acl.approve_request(request_id, ttl_minutes=body.ttl_minutes, allowed_targets=targets)
            if not grant:
                raise HTTPException(status_code=404, detail="Pending request not found")
            return {"approved": True, "grant_id": grant["grant_id"], "expires_at": grant["expires_at"]}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live-route/admin/requests/{request_id}/deny")
    def live_route_admin_deny(request: Request, request_id: str):
        ctx = _ctx(request)
        _require_route_grant(request, ctx, require_owner=True)
        if not route_acl.deny_request(request_id):
            raise HTTPException(status_code=404, detail="Pending request not found")
        return {"denied": True}

    @app.post("/api/live-route/admin/grants/{grant_id}/revoke")
    def live_route_admin_revoke_grant(request: Request, grant_id: str):
        ctx = _ctx(request)
        _require_route_grant(request, ctx, require_owner=True)
        wid = route_acl.revoke_grant(grant_id)
        if wid is None:
            raise HTTPException(status_code=404, detail="Grant not found")
        _stop_workspace_route(wid, "Access revoked by owner")
        return {"revoked": True}

    @app.post("/api/live-route/admin/kill-all")
    def live_route_admin_kill_all(request: Request):
        ctx = _ctx(request)
        owner_grant = _require_route_grant(request, ctx, require_owner=True)
        affected = route_acl.revoke_all_non_owner(keep_grant_id=owner_grant["grant_id"])
        for wid in affected:
            _stop_workspace_route(wid, "All Live Route passes revoked by owner")
        ctx.route_manager.stop(reason="Stopped by owner Emergency Kill")
        return {"killed": True, "revoked_workspaces": len(affected)}

    @app.post("/api/live-route/verify")
    def live_route_verify(request: Request, body: RouteVerifyRequest):
        ctx = _ctx(request)
        grant = _require_route_grant(request, ctx)
        acc = _require_account(ctx, body.uid)
        try:
            verified = ctx.route_manager.resolve_and_verify(
                source_account=acc,
                target_uid=body.target_uid,
                target_sid=body.target_sid,
                share_link=body.share_link,
                allowed_targets=grant.get("allowed_targets") or None,
            )
            return {"success": True, "target": verified}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live-route/start")
    def live_route_start(request: Request, body: RouteStartRequest):
        ctx = _ctx(request)
        grant = _require_route_grant(request, ctx)
        acc = _require_account(ctx, body.uid)
        src_path, aud_path, custom_url = _validate_route_media(
            body.media_mode, body.source_path, body.audio_path, body.custom_kax_url, grant
        )
        try:
            st = ctx.route_manager.start(
                source_account=acc,
                target_uid=body.target_uid,
                target_sid=body.target_sid,
                share_link=body.share_link,
                media_mode=body.media_mode,
                source_path=src_path,
                audio_path=aud_path,
                custom_kax_url=custom_url,
                allowed_targets=grant.get("allowed_targets") or None,
            )
            return {"success": True, "status": st}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live-route/stop")
    def live_route_stop(request: Request):
        ctx = _ctx(request)
        _require_route_grant(request, ctx)
        return ctx.route_manager.stop(reason="Stopped by user")

    @app.get("/api/live-route/status")
    def live_route_status(request: Request):
        ctx = _ctx(request)
        _require_route_grant(request, ctx)
        return ctx.route_manager.status()

    @app.get("/api/studio/auth/state")
    def studio_auth_state(request: Request, response: Response):
        ctx = _ctx(request)
        grant, should_cookie = _resolve_route_grant(request, ctx)
        if grant and should_cookie:
            _set_route_cookie(request, response, grant)
        scope = _scope_for_grant(grant)
        if not studio_gate_active:
            scope = "live_full"
        return {
            "authorized": scope != "locked",
            "scope": scope,
            "role": grant["role"] if grant else None,
            "ktv_pin_configured": ktv_pin_configured,
            "normal_pin_configured": normal_pin_configured,
            "owner_configured": owner_configured,
            "ktv_pin_collision": ktv_collides,
            "normal_pin_collision": normal_collides,
            "pin_collision": pin_collision,
            "gate_active": studio_gate_active,
            "workspace_tag": workspace_tag(secret_bytes, ctx.workspace_id),
            "expires_at": int(grant.get("expires_at") or 0) if grant else 0,
        }

    @app.post("/api/studio/auth/unlock")
    def studio_auth_unlock(request: Request, response: Response, body: StudioUnlockRequest):
        _verify_same_origin(request)
        ctx = _ctx(request)
        if pin_collision:
            raise HTTPException(
                status_code=503,
                detail="Server misconfigured: GOLIVE_OWNER_KEY, GOLIVE_KTV_PIN, and GOLIVE_NORMAL_PIN must all be distinct.",
            )
        mode = (body.mode or "auto").strip().lower()
        if mode not in ("auto", "ktv_pin", "live_pin", "live_password"):
            raise HTTPException(status_code=400, detail="Invalid unlock mode.")

        keys = _limiter_keys(request, ctx.workspace_id, "studio_unlock")
        allowed, wait_sec = route_limiter.check(keys)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Too many invalid PIN/password attempts. Retry in {wait_sec}s.")

        submitted = (body.secret or "").strip()
        if not submitted or len(submitted) > 256:
            lock_sec = route_limiter.record_failure(keys)
            msg = f"Invalid PIN/Password. Locked for {lock_sec}s." if lock_sec else "Invalid PIN or Live Password."
            raise HTTPException(status_code=403, detail=msg)

        if mode == "ktv_pin" and not ktv_pin_configured:
            raise HTTPException(status_code=503, detail="KTV PIN is not configured (set GOLIVE_KTV_PIN >= 4 chars).")
        if mode == "live_pin" and not normal_pin_configured:
            raise HTTPException(status_code=503, detail="Normal Live PIN is not configured (set GOLIVE_NORMAL_PIN >= 4 chars).")
        if mode == "live_password" and not owner_configured:
            raise HTTPException(status_code=503, detail="Live Password is not configured (set GOLIVE_OWNER_KEY >= 8 chars).")
        if mode == "auto" and not ktv_pin_configured and not normal_pin_configured and not owner_configured:
            raise HTTPException(
                status_code=503,
                detail="No unlock key configured on this server (set GOLIVE_OWNER_KEY, GOLIVE_NORMAL_PIN, or GOLIVE_KTV_PIN).",
            )

        matched_owner = owner_configured and secrets.compare_digest(submitted, raw_owner_key)
        matched_ktv = ktv_pin_configured and secrets.compare_digest(submitted, raw_ktv_pin)
        matched_normal = normal_pin_configured and secrets.compare_digest(submitted, raw_normal_pin)

        if mode == "live_password" and matched_owner:
            chosen_role = "owner"
        elif mode == "live_pin" and matched_normal:
            chosen_role = "live_only"
        elif mode == "ktv_pin" and matched_ktv:
            chosen_role = "ktv_only"
        elif mode == "auto" and matched_owner:
            chosen_role = "owner"
        elif mode == "auto" and matched_normal:
            chosen_role = "live_only"
        elif mode == "auto" and matched_ktv:
            chosen_role = "ktv_only"
        else:
            lock_sec = route_limiter.record_failure(keys)
            msg = f"Invalid PIN or Live Password. Locked for {lock_sec}s." if lock_sec else "Invalid PIN or Live Password."
            raise HTTPException(status_code=403, detail=msg)

        route_limiter.clear(keys)
        if chosen_role == "owner":
            grant = route_acl.create_grant(
                workspace_id=ctx.workspace_id,
                role="owner",
                label="Live Studio Owner",
                ttl_seconds=24 * 3600,
                owner_key_fp=expected_owner_fp,
            )
            scope = "live_full"
        elif chosen_role == "live_only":
            ctx.ktv_manager.stop(reason="Switched to Normal Live PIN session")
            ctx.route_manager.stop(reason="Switched to Normal Live PIN session")
            grant = route_acl.create_grant(
                workspace_id=ctx.workspace_id,
                role="live_only",
                label="Normal Live PIN Session",
                ttl_seconds=12 * 3600,
                owner_key_fp=expected_normal_fp,
            )
            scope = "live_only"
        else:
            ctx.manager.stop()
            ctx.route_manager.stop(reason="Switched to KTV PIN session")
            grant = route_acl.create_grant(
                workspace_id=ctx.workspace_id,
                role="ktv_only",
                label="KTV PIN Session",
                ttl_seconds=12 * 3600,
                owner_key_fp=expected_ktv_fp,
            )
            scope = "ktv_only"

        _set_route_cookie(request, response, grant)
        return {
            "authorized": True,
            "role": grant["role"],
            "scope": scope,
            "expires_at": grant["expires_at"],
        }

    @app.post("/api/studio/auth/logout")
    def studio_auth_logout(request: Request, response: Response):
        _verify_same_origin(request)
        ctx = _ctx(request)
        grant, _ = _resolve_route_grant(request, ctx)
        ctx.ktv_manager.stop(reason="Locked / signed out")
        ctx.route_manager.stop(reason="Locked / signed out")
        ctx.manager.stop()
        if grant:
            route_acl.revoke_grant(grant["grant_id"])
        response.delete_cookie(ROUTE_COOKIE_NAME)
        return {"authorized": False, "scope": "locked"}

    def _validate_ktv_audio(media_mode: str, audio_path: str, custom_push_url: str, grant: Optional[Dict[str, Any]]) -> tuple[str, str]:
        mode = (media_mode or "audio_file").strip().lower()
        clean_audio = str(audio_path or "").strip()
        clean_custom = str(custom_push_url or "").strip()
        is_owner = (grant is None) or (grant.get("role") == "owner")
        if clean_custom and not is_owner:
            raise HTTPException(status_code=403, detail="Custom RTMP push URL is restricted to Live Password (Owner).")
        if mode == "stream_url":
            low = clean_audio.lower()
            if not low.startswith(("http://", "https://", "rtmp://", "rtmps://")):
                raise HTTPException(status_code=400, detail="Stream URL must start with http://, https://, rtmp://, or rtmps://")
            return clean_audio, clean_custom
        if mode == "audio_file" and clean_audio:
            candidate = os.path.realpath(
                clean_audio if os.path.isabs(clean_audio) else os.path.join(resolved_media_dir, os.path.basename(clean_audio))
            )
            try:
                common = os.path.commonpath([resolved_media_dir, candidate])
            except ValueError:
                common = ""
            if not is_owner and (common != resolved_media_dir or not os.path.isfile(candidate)):
                raise HTTPException(status_code=403, detail="KTV PIN sessions may only use uploaded audio files.")
            return candidate, clean_custom
        return clean_audio, clean_custom

    @app.post("/api/ktv-route/verify")
    def ktv_route_verify(request: Request, body: KtvVerifyRequest):
        ctx = _ctx(request)
        _require_ktv_access(request, ctx)
        acc = _require_account(ctx, body.uid)
        try:
            info = ctx.ktv_manager.resolve_and_verify(
                source_account=acc,
                flavor_key=body.flavor,
                room_query=body.room_query,
                target_uid=body.target_uid,
                target_sid=body.target_sid,
                room_password=body.room_password,
            )
            return {"success": True, "ktv": info}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ktv-route/start")
    def ktv_route_start(request: Request, body: KtvStartRequest):
        ctx = _ctx(request)
        grant = _require_ktv_access(request, ctx)
        acc = _require_account(ctx, body.uid)
        aud_path, custom_url = _validate_ktv_audio(body.media_mode, body.audio_path, body.custom_push_url, grant)
        try:
            st = ctx.ktv_manager.start(
                source_account=acc,
                flavor_key=body.flavor,
                room_query=body.room_query,
                target_uid=body.target_uid,
                target_sid=body.target_sid,
                room_password=body.room_password,
                media_mode=body.media_mode,
                audio_path=aud_path,
                custom_push_url=custom_url,
            )
            return {"success": True, "status": st}
        except (LiveApiError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ktv-route/stop")
    def ktv_route_stop(request: Request):
        ctx = _ctx(request)
        _require_ktv_access(request, ctx)
        return ctx.ktv_manager.stop(reason="Stopped by user")

    @app.get("/api/ktv-route/status")
    def ktv_route_status(request: Request):
        ctx = _ctx(request)
        _require_ktv_access(request, ctx)
        return ctx.ktv_manager.status()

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
    async def upload_media_file(request: Request, file: UploadFile = File(...)):
        ctx = _ctx(request)
        grant, _ = _resolve_route_grant(request, ctx)
        safe_name = _sanitize_filename(file.filename or "video.mp4")
        stem, ext = os.path.splitext(safe_name)
        kind = _classify_media_kind(ext)
        if kind == "other":
            raise HTTPException(status_code=400, detail=f"Unsupported file extension '{ext}'. Upload a video, image, or audio file.")
        if grant and grant.get("role") == "ktv_only" and kind != "audio":
            raise HTTPException(status_code=403, detail="KTV PIN sessions may only upload audio files (.mp3, .m4a, .aac, .wav, .ogg, .flac).")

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
