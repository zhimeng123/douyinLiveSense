import asyncio
import io
import logging
import re
import time
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Route

from . import archive
from .analysis import AnalysisService
from .analysis_audio import read_sources, wav_bytes
from .auth import (
    COOKIE_NAME,
    SESSION_COOKIE_PATH,
    AuthStore,
    LoginLimiter,
    sign_session,
    verify_download_token,
    verify_session,
)
from .config import Settings
from .model_manager import (
    DependenciesMissing,
    DownloadConflict,
    ModelManager,
    TokenInvalid,
    TokenRequired,
)
from .models import model_status
from .monitor import Monitor, MonitorConflict
from .platform_support import analysis_supported
from .preferences import MAX_SEGMENT_SECONDS, MIN_SEGMENT_SECONDS, MODES, Preferences
from .source import NeedsAttention, normalize_room, parse_rooms
from .storage import InstanceLock, Storage
from .transcripts import chronological, speaker_label

PUBLIC_PATHS = frozenset(
    {
        "/login",
        "/login.html",
        "/login.js",
        "/style.css",
        "/app.js",
        "/favicon.ico",
        "/api/login",
    }
)
logger = logging.getLogger(__name__)


def header_value(scope: dict, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return ""


def session_start_label(timestamp: str) -> str:
    """场次开启时间，按北京时间显示为 2026/11/21 20:52:31。"""
    return (
        datetime.fromisoformat(timestamp)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .strftime("%Y/%m/%d %H:%M:%S")
    )


def segment_start_label(timestamp: str) -> str:
    """音频切片开始时间，按北京时间格式化为文件名安全的形式：2026-11-21 20-52-31。"""
    return (
        datetime.fromisoformat(timestamp)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .strftime("%Y-%m-%d %H-%M-%S")
    )


def audio_member_name(anchor: str, segment: dict, seen: set[str]) -> str:
    """压缩包内单个音频成员名：主播名 · 该段开始时间；同名时补序号，避免互相覆盖。"""
    base = f"{anchor or '直播'} · {segment_start_label(segment['start_at'])}"
    name = f"{base}.wav"
    index = 2
    while name in seen:
        name = f"{base} ({index}).wav"
        index += 1
    seen.add(name)
    return name


def audio_member_names(anchor: str, segments: list[dict]) -> list[str]:
    """压缩包内音频成员名：主播名 · 该段开始时间；同名时补序号，避免互相覆盖。"""
    seen: set[str] = set()
    return [audio_member_name(anchor, segment, seen) for segment in segments]


def request_scheme(scope: dict, settings: Settings) -> str:
    if settings.trust_proxy:
        forwarded = header_value(scope, b"x-forwarded-proto").split(",")[0].strip().lower()
        if forwarded in {"http", "https"}:
            return forwarded
    return scope.get("scheme", "http")


def client_ip(scope: dict, settings: Settings) -> str:
    if settings.trust_proxy:
        parts = [
            part.strip()
            for part in header_value(scope, b"x-forwarded-for").split(",")
            if part.strip()
        ]
        if parts:
            return parts[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


def session_token(scope: dict) -> str:
    for part in header_value(scope, b"cookie").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name == COOKIE_NAME:
            return value
    return ""


def bearer_token(scope: dict) -> str:
    value = header_value(scope, b"authorization").strip()
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


class AuthMiddleware:
    """Reject unauthenticated HTTP and WebSocket traffic, except public assets."""

    def __init__(
        self,
        app,
        *,
        auth: AuthStore,
        settings: Settings,
        limiter: LoginLimiter,
    ):
        self.app = app
        self.auth = auth
        self.settings = settings
        self.limiter = limiter

    def _session(self, scope: dict) -> dict | None:
        token = session_token(scope)
        if not token:
            return None
        return verify_session(self.auth.secret, token)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if self.settings.mcp_enabled and (path == "/mcp" or path.startswith("/mcp/")):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            ip = client_ip(scope, self.settings)
            retry_after = self.limiter.retry_after(ip)
            if retry_after:
                body = '{"detail":"尝试次数过多，请稍后再试。"}'.encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"content-length", str(len(body)).encode()),
                            (b"retry-after", str(retry_after).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            token = bearer_token(scope)
            if token and self.auth.verify(token):
                self.limiter.reset(ip)
                await self.app(scope, receive, send)
                return
            self.limiter.fail(ip)
            logger.warning("MCP 鉴权失败：%s", ip)
            body = '{"detail":"MCP 密码无效或缺失。"}'.encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b'Bearer realm="ValuSense"'),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        if self.settings.mcp_enabled and path.startswith("/api/download/"):
            await self.app(scope, receive, send)
            return
        session = self._session(scope)
        if session:
            scope.setdefault("state", {})["session"] = session
        if session or path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if path == "/api" or path.startswith("/api/"):
            # 中文按 UTF-8 是 3 字节，长度必须按实际 body 计算，否则响应会被截断。
            body = '{"detail":"请先登录。"}'.encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [(b"location", b"/login"), (b"content-length", b"0")],
            }
        )
        await send({"type": "http.response.body", "body": b""})


class StartRequest(BaseModel):
    room: str = Field(default="", max_length=4096)
    rooms: list[str] | None = None
    realtime_analysis: bool = False


class StopRequest(BaseModel):
    room: str | None = None


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class PasswordChangeRequest(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=12, max_length=256)
    revoke_others: bool = False


class RealtimeRequest(BaseModel):
    enabled: bool
    room: str | None = None


class PreferencesRequest(BaseModel):
    recognition: bool | None = None
    mode: str | None = None
    segment_seconds: int | None = None


class TokenRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)


class ModelDownloadRequest(BaseModel):
    parts: list[str] = Field(min_length=1)


class AnalysisRequest(BaseModel):
    retry: bool = False


class SegmentAnalysisRequest(BaseModel):
    reanalyse: bool = False
    retry: bool = False


def create_app(
    settings: Settings | None = None,
    monitor: Monitor | None = None,
    analysis: AnalysisService | None = None,
    auth: AuthStore | None = None,
    preferences=None,
    limiter: LoginLimiter | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    auth = auth or AuthStore(settings.auth_path)
    if not auth.exists():
        raise RuntimeError("尚未设置登录密码，请先运行 ./scripts/setup.sh 或 init-auth。")
    limiter = limiter or LoginLimiter()
    preferences = Preferences(
        settings.data_dir / "preferences.json", settings.segment_seconds
    ) if preferences is None else preferences

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = monitor.store if monitor else None
        instance_lock = None
        async with AsyncExitStack() as stack:
            if getattr(app.state, "mcp_server", None) is not None:
                await stack.enter_async_context(app.state.mcp_server.session_manager.run())
            try:
                settings.data_dir.mkdir(parents=True, exist_ok=True)
                instance_lock = InstanceLock(store.data_dir if store else settings.data_dir)
                store = store or Storage(settings.data_dir)
                app.state.monitor = monitor or Monitor(
                    store, settings, preferences=preferences
                )
                if getattr(app.state.monitor, "preferences", None) is None:
                    # 注入的 Monitor 也要读同一份偏好，否则切片时长会静默回落到环境默认值。
                    app.state.monitor.preferences = preferences
                app.state.store = store
                await app.state.monitor.restore()
                app.state.analysis = analysis or AnalysisService(
                    app.state.monitor, settings, preferences=preferences
                )
                await app.state.analysis.start()
                try:
                    yield
                finally:
                    await app.state.monitor.shutdown()
                    await app.state.analysis.shutdown()
            finally:
                if instance_lock:
                    instance_lock.close()
                if not monitor and store:
                    store.close()

    app = FastAPI(title="抖音直播监听守卫", lifespan=lifespan)
    app.state.auth = auth
    app.state.limiter = limiter
    app.state.preferences = preferences
    app.state.models = ModelManager(settings)
    if settings.mcp_enabled:
        origin = settings.public_url or f"http://127.0.0.1:{settings.port}"
        host = urlsplit(origin).hostname or ""
        if origin.startswith("http://") and host not in {"127.0.0.1", "localhost", "::1"}:
            logger.warning("DLS_MCP 已开启但使用明文 HTTP：登录密码会在网络中明文传输。")
    app.add_middleware(AuthMiddleware, auth=auth, settings=settings, limiter=limiter)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

    @app.middleware("http")
    async def local_only(request, call_next):
        path = request.url.path
        if path == "/mcp" or path.startswith("/mcp/"):
            return await call_next(request)
        # Bind to loopback and reject cross-origin mutations from unrelated websites.
        # Local browser requests have a matching Origin or no Origin.
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            scheme = request_scheme(request.scope, settings)
            expected = f"{scheme}://{request.headers.get('host', '')}"
            if origin != expected:
                return JSONResponse({"detail": "不允许来自其他网站的操作。"}, status_code=403)
        return await call_next(request)

    def cookie_secure(scope: dict) -> bool:
        if settings.secure_cookies == "always":
            return True
        if settings.secure_cookies == "never":
            return False
        return request_scheme(scope, settings) == "https"

    @app.get("/login")
    async def login_page(request: Request):
        if getattr(request.state, "session", None):
            return RedirectResponse("/")
        return FileResponse(Path(__file__).parent / "static" / "login.html")

    @app.post("/api/login")
    async def login(body: LoginRequest, request: Request):
        ip = client_ip(request.scope, settings)
        retry_after = app.state.limiter.retry_after(ip)
        if retry_after:
            return JSONResponse(
                {"detail": "尝试次数过多，请稍后再试。"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        if not app.state.auth.verify(body.password):
            app.state.limiter.fail(ip)
            raise HTTPException(401, "密码错误。")
        app.state.limiter.reset(ip)
        expires_at = int(time.time()) + settings.session_days * 86_400
        token = sign_session(app.state.auth.secret, app.state.auth.username, expires_at)
        response = JSONResponse(
            {
                "authenticated": True,
                "username": app.state.auth.username,
                "expires_at": expires_at,
            }
        )
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=settings.session_days * 86_400,
            httponly=True,
            samesite="lax",
            secure=cookie_secure(request.scope),
            path=SESSION_COOKIE_PATH,
        )
        return response

    @app.get("/api/auth")
    async def get_auth(request: Request):
        session = request.state.session
        return {
            "authenticated": True,
            "username": session["u"],
            "expires_at": session["exp"],
        }

    @app.post("/api/logout")
    async def logout():
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE_NAME, path=SESSION_COOKIE_PATH)
        return response

    @app.post("/api/password")
    async def change_password(body: PasswordChangeRequest, request: Request):
        if not app.state.auth.verify(body.current):
            raise HTTPException(400, "当前密码不正确。")
        app.state.auth.set_password(body.new, rotate_secret=body.revoke_others)
        response = JSONResponse({"ok": True, "revoked_others": body.revoke_others})
        if body.revoke_others:
            expires_at = int(time.time()) + settings.session_days * 86_400
            token = sign_session(app.state.auth.secret, app.state.auth.username, expires_at)
            response.set_cookie(
                COOKIE_NAME,
                token,
                max_age=settings.session_days * 86_400,
                httponly=True,
                samesite="lax",
                secure=cookie_secure(request.scope),
                path=SESSION_COOKIE_PATH,
            )
        return response

    @app.get("/api/monitor")
    async def get_monitor():
        return app.state.monitor.status()

    def requested_rooms(body: StartRequest) -> list[str]:
        parts: list[str] = []
        if body.rooms:
            parts.extend(body.rooms)
        if body.room and body.room.strip():
            parts.append(body.room)
        if not parts or all(not part.strip() for part in parts):
            raise HTTPException(422, "请输入至少一个直播间 ID 或链接。")
        rooms: list[str] = []
        seen: set[str] = set()
        for part in parts:
            if not part.strip():
                continue
            try:
                parsed = parse_rooms(part)
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
            for room_id in parsed:
                if room_id not in seen:
                    seen.add(room_id)
                    rooms.append(room_id)
        if not rooms:
            raise HTTPException(422, "请输入至少一个直播间 ID 或链接。")
        return rooms

    @app.post("/api/monitor/start")
    async def start_monitor(body: StartRequest):
        if body.realtime_analysis and not app.state.preferences.enabled():
            raise HTTPException(409, "请先在“网站配置 → 识别方式配置”选择“纯本地模型识别”。")
        rooms = requested_rooms(body)
        try:
            result = await app.state.monitor.start_many(rooms, body.realtime_analysis)
            app.state.analysis.sync_live()
            return result
        except MonitorConflict as error:
            raise HTTPException(409, str(error)) from error
        except (ValueError, NeedsAttention) as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/api/monitor/stop")
    async def stop_monitor(body: StopRequest | None = None):
        previous = app.state.monitor.status()
        if body is not None and body.room:
            try:
                room_id = normalize_room(body.room)
            except ValueError as error:
                raise HTTPException(404, "直播间守卫不存在。") from error
            try:
                result = await app.state.monitor.stop(room_id)
            except KeyError as error:
                raise HTTPException(404, "直播间守卫不存在。") from error
            for room in previous.get("rooms", []):
                if (
                    room["room_id"] == room_id
                    and room["realtime_analysis"]
                    and room["session_id"]
                ):
                    app.state.analysis.request(room["session_id"])
            app.state.analysis.sync_live()
            return result
        result = await app.state.monitor.stop()
        if previous.get("mode") == "local":
            if previous["realtime_analysis"] and previous["session_id"]:
                app.state.analysis.request(previous["session_id"])
        else:
            for room in previous.get("rooms", []):
                if room["realtime_analysis"] and room["session_id"]:
                    app.state.analysis.request(room["session_id"])
        app.state.analysis.sync_live()
        return result

    @app.delete("/api/monitor/rooms/{room_id}")
    async def delete_room(room_id: str):
        try:
            normalized = normalize_room(room_id)
        except ValueError as error:
            raise HTTPException(404, "直播间守卫不存在。") from error
        try:
            app.state.monitor.remove_room(normalized)
        except KeyError as error:
            raise HTTPException(404, "直播间守卫不存在。") from error
        except MonitorConflict as error:
            raise HTTPException(409, str(error)) from error
        return {"removed": normalized, "ok": True}

    @app.put("/api/monitor/rooms/{room_id}/realtime")
    async def set_room_realtime(room_id: str, body: RealtimeRequest):
        try:
            normalized = normalize_room(room_id)
        except ValueError as error:
            raise HTTPException(404, "直播间守卫不存在。") from error
        if normalized not in app.state.monitor.rooms:
            raise HTTPException(404, "直播间守卫不存在。")
        if body.enabled and not app.state.preferences.enabled():
            raise HTTPException(409, "请先在“网站配置 → 识别方式配置”选择“纯本地模型识别”。")
        if app.state.monitor.enabled:
            try:
                await app.state.analysis.set_realtime(body.enabled, room_id=normalized)
            except KeyError as error:
                raise HTTPException(404, "直播间守卫不存在。") from error
            except MonitorConflict as error:
                raise HTTPException(409, str(error)) from error
        else:
            app.state.monitor.set_room_realtime(normalized, body.enabled)
        room = app.state.monitor.rooms[normalized]
        return {"room_id": normalized, "realtime_analysis": body.enabled, **room.status()}

    @app.websocket("/api/local/audio")
    async def local_audio(websocket: WebSocket):
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host", "")
        if origin and origin != f"{request_scheme(websocket.scope, settings)}://{host}":
            await websocket.close(code=1008)
            return
        source = websocket.query_params.get("source", "microphone")
        realtime = websocket.query_params.get("realtime", "false") == "true"
        await websocket.accept()
        try:
            status = await app.state.monitor.start_local(source, realtime)
        except (MonitorConflict, ValueError) as error:
            await websocket.send_json({"error": str(error)})
            await websocket.close()
            return
        await websocket.send_json({"session_id": status["session_id"], "source": status["source"]})
        app.state.analysis.sync_live()
        error_message = None
        try:
            while True:
                try:
                    message = await asyncio.wait_for(
                        websocket.receive(), app.state.monitor.settings.idle_seconds
                    )
                except TimeoutError:
                    error_message = "长时间未收到音频，已结束本机录音。"
                    break
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data:
                    try:
                        app.state.monitor.feed_local(data)
                    except NeedsAttention as error:
                        error_message = str(error)
                        break
        except WebSocketDisconnect:
            pass
        finally:
            previous = app.state.monitor.status()
            await app.state.monitor.stop_local("stopped")
            app.state.analysis.sync_live()
            if previous["realtime_analysis"] and previous["session_id"]:
                app.state.analysis.request(previous["session_id"])
            if error_message:
                try:
                    await websocket.send_json({"error": error_message})
                    await websocket.close()
                except (RuntimeError, WebSocketDisconnect):
                    pass

    @app.get("/api/analysis/status")
    async def get_analysis_status():
        return app.state.analysis.status()

    @app.get("/api/analysis/queue")
    async def get_queue(
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return app.state.analysis.queue(limit, offset)

    @app.put("/api/analysis/realtime")
    async def set_realtime(body: RealtimeRequest):
        if body.enabled and not app.state.preferences.enabled():
            raise HTTPException(409, "请先在“网站配置 → 识别方式配置”选择“纯本地模型识别”。")
        room_id: str | None = None
        if body.room:
            try:
                room_id = normalize_room(body.room)
            except ValueError as error:
                raise HTTPException(404, "直播间守卫不存在。") from error
        try:
            return await app.state.analysis.set_realtime(body.enabled, room_id=room_id)
        except KeyError as error:
            raise HTTPException(404, "直播间守卫不存在。") from error
        except MonitorConflict as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/api/analysis/requests")
    async def get_analysis_requests(
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        service = app.state.analysis
        return service.storage.requests(service.current_job, limit, offset)

    @app.get("/api/analysis/requests/{run_id}/segments")
    async def get_request_segments(
        run_id: str,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        service = app.state.analysis
        try:
            return service.storage.request_segments(run_id, service.current_job, limit, offset)
        except KeyError as error:
            raise HTTPException(404, "分析请求不存在。") from error

    @app.post("/api/sessions/{session_id}/analysis")
    async def start_analysis(session_id: str, body: AnalysisRequest | None = None):
        if not app.state.store.session(session_id):
            raise HTTPException(404, "场次不存在。")
        if not app.state.preferences.enabled():
            raise HTTPException(409, "请先在“网站配置 → 识别方式配置”选择“纯本地模型识别”。")
        try:
            return app.state.analysis.request(session_id, body.retry if body else False)
        except KeyError as error:
            raise HTTPException(404, "场次不存在。") from error

    @app.get("/api/sessions/{session_id}/analysis")
    async def get_analysis(session_id: str):
        if not app.state.store.session(session_id):
            raise HTTPException(404, "场次不存在。")
        return app.state.analysis.storage.status(session_id)

    @app.get("/api/sessions/{session_id}/utterances")
    async def get_utterances(
        session_id: str,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        if not app.state.store.session(session_id):
            raise HTTPException(404, "场次不存在。")
        storage = app.state.analysis.storage
        run = storage.latest(session_id)
        rows = storage.utterances(run["id"], after, limit) if run else []
        numbers = {p["id"]: p["number"] for p in storage.profiles(run["id"])} if run else {}
        return utterance_page(run, rows, numbers, after)

    def utterance_page(run, rows, numbers, after):
        cursor = max((row["ordinal"] for row in rows), default=after)
        for row in rows:
            row["speaker_label"] = speaker_label(row, numbers)
            row["cross_segment"] = len({source["segment_id"] for source in row["sources"]}) > 1
        return {
            "run_id": run["id"] if run else None,
            "items": sorted(rows, key=chronological),
            "next_cursor": cursor,
        }

    def require_segment(segment_id: str):
        segment = app.state.store.segment(segment_id)
        if not segment:
            raise HTTPException(404, "切片不存在。")
        if segment["state"] != "ready":
            raise HTTPException(409, "切片尚未保存完成。")
        return segment

    @app.post("/api/segments/{segment_id}/analysis")
    async def start_segment_analysis(segment_id: str, body: SegmentAnalysisRequest | None = None):
        require_segment(segment_id)
        if not app.state.preferences.enabled():
            raise HTTPException(409, "请先在“网站配置 → 识别方式配置”选择“纯本地模型识别”。")
        body = body or SegmentAnalysisRequest()
        return app.state.analysis.request_segment(segment_id, body.reanalyse, body.retry)

    @app.get("/api/preferences")
    async def get_preferences():
        return preferences_payload()

    def preferences_payload() -> dict:
        supported, reason = analysis_supported()
        prefs = app.state.preferences
        return {
            "mode": prefs.mode(),
            "recognition": prefs.enabled(),
            "segment_seconds": prefs.segment_seconds(),
            "segment_min_seconds": MIN_SEGMENT_SECONDS,
            "segment_max_seconds": MAX_SEGMENT_SECONDS,
            "locked": bool(app.state.monitor.enabled),
            "supported": supported,
            "reason": reason,
        }

    @app.get("/api/models")
    async def get_models():
        return app.state.models.status()

    @app.put("/api/models/token")
    async def set_model_token(body: TokenRequest):
        try:
            result = app.state.models.set_token(body.token)
        except TokenInvalid as error:
            raise HTTPException(400, "Token 无效或已过期。") from error
        return {**result, "token": app.state.models.status()["token"]}

    @app.delete("/api/models/token")
    async def clear_model_token():
        app.state.models.clear_token()
        return {"ok": True}

    @app.post("/api/models/download", status_code=202)
    async def start_model_download(body: ModelDownloadRequest):
        try:
            job = app.state.models.start_download(body.parts)
        except TokenRequired:
            return JSONResponse(
                {
                    "detail": "人物判断需要 Hugging Face Token。",
                    "needs_token": True,
                },
                status_code=400,
            )
        except DependenciesMissing as error:
            raise HTTPException(
                409,
                detail={
                    "detail": "分析依赖未安装，请运行 ./scripts/setup.sh。",
                    "needs_dependencies": True,
                },
            ) from error
        except DownloadConflict as error:
            raise HTTPException(409, "已有模型下载任务在运行。") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return JSONResponse({"job_id": job["id"]}, status_code=202)

    @app.post("/api/models/download/cancel")
    async def cancel_model_download():
        cancelled = app.state.models.cancel_download()
        return {"ok": True, "cancelled": cancelled, "job": app.state.models.job()}

    @app.get("/api/models/job")
    async def get_model_job():
        return app.state.models.job()

    @app.put("/api/preferences")
    async def set_preferences(body: PreferencesRequest):
        prefs = app.state.preferences
        requested_mode = body.mode
        if requested_mode is None and body.recognition is not None:
            requested_mode = "models" if body.recognition else "record"
        if requested_mode is not None:
            if requested_mode not in MODES:
                raise HTTPException(422, "识别方式必须为 record、models 或 feishu。")
            if requested_mode == "feishu":
                raise HTTPException(409, "飞书秒记尚未支持。")
            if requested_mode != prefs.mode() and app.state.monitor.enabled:
                monitor = app.state.monitor
                if getattr(monitor, "mode", None) == "local":
                    reason = "本机录音进行中"
                else:
                    active = [
                        room_id for room_id, room in monitor.rooms.items() if room.enabled
                    ]
                    reason = (
                        f"直播间 {', '.join(active)} 守卫进行中"
                        if active
                        else "任务进行中"
                    )
                raise HTTPException(
                    409, f"{reason}，无法更改识别方式。请先停止相关任务。"
                )
            if requested_mode == "models":
                supported, reason = analysis_supported()
                if not supported:
                    raise HTTPException(409, reason)
                readiness = model_status(settings)
                if not readiness["ready"]:
                    missing = []
                    for component in readiness.get("components", {}).values():
                        missing.extend(component.get("missing", []))
                    raise HTTPException(
                        409,
                        detail={"detail": "模型未就绪。", "missing": sorted(set(missing))},
                    )
        if body.segment_seconds is not None and not (
            MIN_SEGMENT_SECONDS <= body.segment_seconds <= MAX_SEGMENT_SECONDS
        ):
            raise HTTPException(
                422,
                f"切片时长必须在 {MIN_SEGMENT_SECONDS} 到 {MAX_SEGMENT_SECONDS} 秒之间。",
            )
        prefs.update(mode=requested_mode, segment_seconds=body.segment_seconds)
        return preferences_payload()

    @app.get("/api/segments/{segment_id}/analysis")
    async def get_segment_analysis(segment_id: str):
        require_segment(segment_id)
        return app.state.analysis.storage.segment_status(segment_id)

    @app.get("/api/segments/{segment_id}/utterances")
    async def get_segment_utterances(
        segment_id: str,
        scope: Annotated[str, Query(pattern="^(session|segment)$")] = "session",
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        require_segment(segment_id)
        storage = app.state.analysis.storage
        run, rows = storage.segment_utterances(segment_id, scope, after, limit)
        numbers = {p["id"]: p["number"] for p in storage.profiles(run["id"])} if run else {}
        return utterance_page(run, rows, numbers, after)

    @app.get("/api/segments/{segment_id}/transcript")
    async def get_segment_transcript(
        segment_id: str,
        format: Annotated[str, Query(pattern="^(txt|md|jsonl)$")] = "txt",
    ):
        require_segment(segment_id)
        run = app.state.analysis.storage.latest_segment(segment_id, completed=True)
        if not run:
            raise HTTPException(404, "此切片尚无完成的单片复核结果。")
        return transcript_response(run, format, f"{segment_id}-review-v{run['revision']}")

    @app.get("/api/utterances/{utterance_id}/audio")
    async def get_utterance_audio(utterance_id: str):
        row = app.state.analysis.storage.utterance(utterance_id)
        if not row:
            raise HTTPException(404, "发言不存在。")
        try:
            pcm = read_sources(app.state.store.data_dir, row["sources"])
        except FileNotFoundError as error:
            raise HTTPException(404, "原始音频文件已不存在。") from error
        return Response(wav_bytes(pcm), media_type="audio/wav")

    @app.get("/api/sessions/{session_id}/transcript")
    async def get_transcript(
        session_id: str,
        format: Annotated[str, Query(pattern="^(txt|md|jsonl)$")] = "txt",
    ):
        run = app.state.analysis.storage.latest(session_id)
        if not run:
            raise HTTPException(404, "此场次尚未请求分析。")
        return transcript_response(run, format, session_id)

    def transcript_response(run: dict, format: str, filename: str):
        try:
            paths = app.state.analysis.export(run)
        except OSError as error:
            raise HTTPException(
                503, "文档暂时无法保存，请检查磁盘；分析记录仍在数据库中。"
            ) from error
        return FileResponse(
            paths[format], media_type="text/plain; charset=utf-8", filename=f"{filename}.{format}"
        )

    @app.get("/api/sessions")
    async def get_sessions(
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
        room_id: str | None = None,
    ):
        return archive.list_sessions(app.state.store, limit, offset, room_id=room_id)

    @app.get("/api/sessions/{session_id}/segments")
    async def get_segments(
        session_id: str,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        around: Annotated[int | None, Query(ge=1)] = None,
    ):
        if not app.state.store.session(session_id):
            raise HTTPException(404, "场次不存在。")
        if around is not None:
            count = app.state.store.db.execute(
                "SELECT COUNT(*) FROM segments WHERE session_id=? AND state='ready' AND sequence<?",
                (session_id, around),
            ).fetchone()[0]
            offset = count // limit * limit
        segments = app.state.analysis.storage.segment_summaries(
            app.state.store.segments(session_id, limit, offset)
        )
        for segment in segments:
            segment["page_offset"] = offset
        return segments

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str):
        try:
            return archive.session_detail(app.state.store, session_id)
        except archive.ArchiveError as error:
            raise HTTPException(error.status, error.message) from error

    @app.get("/api/sessions/{session_id}/events")
    async def get_events(session_id: str):
        if not app.state.store.session(session_id):
            raise HTTPException(404, "场次不存在。")
        return app.state.store.events(session_id)

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str):
        try:
            deleted = archive.delete_session(app.state.store, app.state.monitor, session_id)
        except archive.ArchiveError as error:
            raise HTTPException(error.status, error.message) from error
        return {"deleted": deleted}

    async def session_zip_response(session_id: str) -> StreamingResponse:
        store = app.state.store
        session = store.session(session_id)
        if not session:
            raise HTTPException(404, "场次不存在。")
        first_page = store.segments(session_id, limit=1)
        if not first_page:
            raise HTTPException(404, "此场次尚无已保存完成的音频切片。")
        if not store.segment_path(first_page[0]).is_file():
            raise HTTPException(404, "音频文件已不存在。")

        anchor = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]', "", session["anchor_name"] or "")[:40]
        filename = f"{anchor or '直播'} · {session_start_label(session['started_at'])}.zip"
        disposition = f"attachment; filename*=UTF-8''{quote(filename, safe='')}"

        class _UnseekableBuffer(io.RawIOBase):
            def __init__(self) -> None:
                self._buf = bytearray()
                self._pos = 0

            def writable(self) -> bool:
                return True

            def seekable(self) -> bool:
                return False

            def write(self, data: bytes) -> int:
                self._buf.extend(data)
                self._pos += len(data)
                return len(data)

            def tell(self) -> int:
                return self._pos

            def drain(self) -> bytes:
                out = bytes(self._buf)
                self._buf.clear()
                return out

        def zip_stream():
            sink = _UnseekableBuffer()
            seen: set[str] = set()
            with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as zf:
                offset = 0
                while True:
                    page = store.segments(session_id, limit=500, offset=offset)
                    if not page:
                        break
                    for segment in page:
                        member = audio_member_name(anchor, segment, seen)
                        path = store.segment_path(segment)
                        with path.open("rb") as source_file, zf.open(member, "w") as target:
                            while chunk := source_file.read(1024 * 1024):
                                target.write(chunk)
                                if buffered := sink.drain():
                                    yield buffered
                        if buffered := sink.drain():
                            yield buffered
                    offset += len(page)
            if buffered := sink.drain():
                yield buffered

        return StreamingResponse(
            zip_stream(),
            media_type="application/zip",
            headers={"Content-Disposition": disposition},
        )

    @app.get("/api/sessions/{session_id}/audio.zip")
    async def download_session_audio(session_id: str):
        return await session_zip_response(session_id)

    if settings.mcp_enabled:

        @app.get("/api/download/{token}")
        async def download_signed(token: str):
            payload = verify_download_token(app.state.auth.secret, token)
            if payload is None:
                raise HTTPException(403, "下载链接无效或已过期。")
            return await session_zip_response(payload["s"])

    @app.get("/api/segments/{segment_id}/audio")
    async def get_audio(segment_id: str, download: bool = False):
        segment = app.state.store.segment(segment_id)
        if not segment or segment["state"] != "ready":
            raise HTTPException(404, "音频不存在或尚未保存完成。")
        path = app.state.store.segment_path(segment)
        if not path.is_file():
            raise HTTPException(404, "音频文件已不存在。")
        return FileResponse(
            path,
            media_type="audio/wav",
            filename=path.name if download else None,
        )

    if settings.mcp_enabled:
        from .mcp_server import build_mcp_server

        mcp_server, mcp_app = build_mcp_server(app, settings)
        app.state.mcp_server = mcp_server
        app.router.routes.append(
            Route("/mcp", endpoint=mcp_app, methods=["GET", "POST", "DELETE"])
        )

    static = Path(__file__).parent / "static"
    app.mount("/", StaticFiles(directory=static, html=True), name="web")
    return app
