import time
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import FastAPI
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette

from . import archive
from .auth import DOWNLOAD_TOKEN_TTL, sign_download_token
from .config import Settings


def base_url(settings: Settings) -> str:
    return settings.public_url or f"http://127.0.0.1:{settings.port}"


def build_mcp_server(app: FastAPI, settings: Settings) -> tuple[MCPServer, Starlette]:
    mcp = MCPServer(
        "ValuSense",
        version="0.1.0",
        instructions=(
            "ValuSense 录音档案：列出、查看、下载（链接 6 小时有效）和删除录音集合。删除不可恢复。"
        ),
    )

    @mcp.tool(description="列出录音集合（场次），按开始时间倒序。")
    async def list_recording_collections(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        items = archive.list_sessions(app.state.store, limit, offset)
        return {"count": len(items), "limit": limit, "offset": offset, "items": items}

    @mcp.tool(description="获取某个录音集合的详细信息，包含切片数与总时长。")
    async def get_recording_collection(session_id: str) -> dict[str, Any]:
        try:
            return archive.session_detail(app.state.store, session_id)
        except archive.ArchiveError as error:
            raise ToolError(error.message) from error

    @mcp.tool(description="获取某个录音集合的整场 ZIP 下载链接，6 小时内有效，无需登录 Cookie。")
    async def get_recording_collection_download_link(session_id: str) -> dict[str, Any]:
        store = app.state.store
        if not store.session(session_id):
            raise ToolError("场次不存在。")
        if not store.segments(session_id, limit=1):
            raise ToolError("此场次尚无已保存完成的音频切片。")
        expires_at = int(time.time()) + DOWNLOAD_TOKEN_TTL
        token = sign_download_token(app.state.auth.secret, session_id, expires_at)
        return {
            "url": f"{base_url(settings)}/api/download/{token}",
            "expires_at": datetime.fromtimestamp(expires_at, UTC).isoformat(),
            "expires_in_seconds": DOWNLOAD_TOKEN_TTL,
        }

    @mcp.tool(
        description="删除某个录音集合及其音频和分析记录，不可恢复。",
        annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True),
    )
    async def delete_recording_collection(session_id: str) -> dict[str, Any]:
        try:
            archive.delete_session(app.state.store, app.state.monitor, session_id)
        except archive.ArchiveError as error:
            raise ToolError(error.message) from error
        return {"deleted": session_id}

    hosts: list[str] = []
    for host in settings.allowed_hosts:
        hosts.extend([host, f"{host}:*"])
    origins = [
        f"{scheme}://{host}{suffix}"
        for host in settings.allowed_hosts
        for scheme in ("http", "https")
        for suffix in ("", ":*")
    ]
    if settings.public_url:
        parsed = urlsplit(settings.public_url)
        origins.append(f"{parsed.scheme}://{parsed.netloc}")
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=security,
    )
    return mcp, mcp_app
