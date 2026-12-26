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
from .transcripts import chronological, speaker_label


def base_url(settings: Settings) -> str:
    return settings.public_url or f"http://127.0.0.1:{settings.port}"


def build_mcp_server(app: FastAPI, settings: Settings) -> tuple[MCPServer, Starlette]:
    mcp = MCPServer(
        "ValuSense",
        version="0.1.0",
        instructions=(
            "ValuSense 录音档案：列出、查看、读取转写文本、下载音频（链接 6 小时有效）"
            "和删除录音集合。删除不可恢复。"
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
        description="读取或检索某个录音集合的普通话转写文本（按时间顺序分页）。"
        "可用 query 按关键词过滤，用 next_cursor 继续翻页。"
    )
    async def get_recording_transcript(
        session_id: str,
        after: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
        query: str = "",
    ) -> dict[str, Any]:
        store = app.state.store
        if not store.session(session_id):
            raise ToolError("场次不存在。")
        storage = app.state.analysis.storage
        run = storage.latest(session_id)
        if not run:
            return {
                "session_id": session_id,
                "run_id": None,
                "state": "not_requested",
                "count": 0,
                "items": [],
                "next_cursor": after,
                "has_more": False,
            }
        numbers = {p["id"]: p["number"] for p in storage.profiles(run["id"])}
        needle = query.strip().lower()
        items: list[dict[str, Any]] = []
        cursor = after
        has_more = False
        batch_size = max(limit + 1, 100) if needle else limit + 1
        while True:
            rows = storage.utterances(run["id"], cursor, batch_size)
            if not rows:
                break
            for row in rows:
                if needle and needle not in row["text"].lower():
                    cursor = row["ordinal"]
                    continue
                if len(items) >= limit:
                    has_more = True
                    break
                cursor = row["ordinal"]
                items.append(
                    {
                        "ordinal": row["ordinal"],
                        "id": row["id"],
                        "start_at": row["start_at"],
                        "end_at": row["end_at"],
                        "speaker_label": speaker_label(row, numbers),
                        "text": row["text"],
                    }
                )
            if has_more or len(rows) < batch_size:
                break
        items.sort(key=chronological)
        return {
            "session_id": session_id,
            "run_id": run["id"],
            "state": run["state"],
            "count": len(items),
            "items": items,
            "next_cursor": cursor,
            "has_more": has_more,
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
