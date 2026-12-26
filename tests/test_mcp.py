import asyncio
import json
from dataclasses import replace

import pytest
from conftest import TEST_PASSWORD, FakeCapture, FakeSource, login
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError

from douyin_live_sense.app import create_app
from douyin_live_sense.auth import LoginLimiter
from douyin_live_sense.monitor import Monitor
from douyin_live_sense.storage import Storage, utc_now

TOOL_NAMES = {
    "list_recording_collections",
    "get_recording_collection",
    "get_recording_collection_download_link",
    "get_recording_transcript",
    "delete_recording_collection",
}

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


def build(settings, auth, *, limiter=None):
    resolved = replace(settings, mcp_enabled=True, public_url="https://example.test")
    store = Storage(resolved.data_dir)
    monitor = Monitor(store, resolved, FakeSource(), FakeCapture())
    app = create_app(resolved, monitor, auth=auth, limiter=limiter)
    return store, monitor, app, TestClient(app, base_url="http://127.0.0.1")


def add_ready(store, session_id):
    segment = store.reserve_segment(session_id, "epoch-1", utc_now(), 16_000)
    path = store.segment_path(segment)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + b"\x00" * 32)
    store.complete_segment(segment["id"], 16_000)


def call(app, name, arguments):
    return asyncio.run(app.state.mcp_server.call_tool(name, arguments))


def payload(result):
    return json.loads(result.content[0].text)


def headers(password=TEST_PASSWORD):
    return {
        "Authorization": f"Bearer {password}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def test_mcp_rejects_missing_password(settings, auth):
    store, _, _, client = build(settings, auth)
    try:
        with client:
            response = client.post(
                "/mcp",
                json=INITIALIZE,
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert response.status_code == 403
            assert response.json()["detail"] == "MCP 密码无效或缺失。"
    finally:
        client.close()
        store.close()


def test_mcp_rate_limits_wrong_password(settings, auth):
    store, _, _, client = build(
        settings, auth, limiter=LoginLimiter(max_failures=2, lock_seconds=60)
    )
    try:
        with client:
            for bad in ("wrong-1", "wrong-2"):
                assert client.post("/mcp", json=INITIALIZE, headers=headers(bad)).status_code == 403
            response = client.post("/mcp", json=INITIALIZE, headers=headers("wrong-3"))
            assert response.status_code == 429
            assert "Retry-After" in response.headers
    finally:
        client.close()
        store.close()


def test_mcp_accepts_password_and_lists_tools(settings, auth):
    store, _, app, client = build(settings, auth)
    try:
        with client:
            response = client.post("/mcp", json=INITIALIZE, headers=headers())
            assert response.status_code == 200
            assert "ValuSense" in response.text
            tools = asyncio.run(app.state.mcp_server.list_tools())
            assert {tool.name for tool in tools} == TOOL_NAMES
    finally:
        client.close()
        store.close()


def test_mcp_tools_list_detail_link_delete(settings, auth):
    store, _, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready(store, session["id"])
    try:
        with client:
            listed = payload(call(app, "list_recording_collections", {"limit": 10}))
            assert listed["items"][0]["id"] == session["id"]

            detail = payload(call(app, "get_recording_collection", {"session_id": session["id"]}))
            assert detail["id"] == session["id"]
            assert detail["segment_count"] == 1

            link = payload(
                call(app, "get_recording_collection_download_link", {"session_id": session["id"]})
            )
            assert link["url"].startswith("https://example.test/api/download/")
            assert link["expires_in_seconds"] == 21_600
            assert "T" in link["expires_at"]

            deleted = payload(
                call(app, "delete_recording_collection", {"session_id": session["id"]})
            )
            assert deleted == {"deleted": session["id"]}
            assert store.session(session["id"]) is None
    finally:
        client.close()
        store.close()


def test_mcp_delete_blocked_while_recording(settings, auth):
    store, monitor, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    monitor.session = session
    try:
        with client:
            with pytest.raises(ToolError, match="正在采集中"):
                call(app, "delete_recording_collection", {"session_id": session["id"]})
            assert store.session(session["id"]) is not None
    finally:
        client.close()
        store.close()


def test_mcp_delete_blocked_while_analysing(settings, auth):
    store, _, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    try:
        with client:
            app.state.analysis.task.cancel()
            with store.db:
                store.db.execute(
                    "INSERT INTO analysis_runs"
                    "(id,session_id,config_key,config_json,created_at,state) "
                    "VALUES (?,?,?,?,?,'pending')",
                    ("run-1", session["id"], "k", "{}", utc_now()),
                )
            with pytest.raises(ToolError, match="正在分析中"):
                call(app, "delete_recording_collection", {"session_id": session["id"]})
            assert store.session(session["id"]) is not None
    finally:
        client.close()
        store.close()


def test_mcp_link_for_empty_session_fails(settings, auth):
    store, _, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    try:
        with client:
            with pytest.raises(ToolError, match="尚无已保存完成的音频切片"):
                call(app, "get_recording_collection_download_link", {"session_id": session["id"]})
    finally:
        client.close()
        store.close()


def test_mcp_missing_session_fails(settings, auth):
    store, _, app, client = build(settings, auth)
    try:
        with client:
            with pytest.raises(ToolError, match="场次不存在"):
                call(app, "get_recording_collection", {"session_id": "missing"})
    finally:
        client.close()
        store.close()


def test_mcp_routes_absent_when_disabled(settings, auth):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    app = create_app(settings, monitor, auth=auth)
    client = TestClient(app, base_url="http://127.0.0.1")
    try:
        with client:
            login(client)
            assert client.get("/mcp").status_code == 404
            assert client.get("/api/download/anything").status_code == 404
    finally:
        client.close()
        store.close()


def test_signed_link_from_tool_downloads_without_cookie(settings, auth):
    store, _, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready(store, session["id"])
    try:
        with client:
            link = payload(
                call(app, "get_recording_collection_download_link", {"session_id": session["id"]})
            )
            path = link["url"].split("example.test", 1)[1]
            response = client.get(path)
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/zip"
    finally:
        client.close()
        store.close()


def test_mcp_transcript_pagination_and_search(settings, auth):
    store, _, app, client = build(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    try:
        with client:
            empty = payload(call(app, "get_recording_transcript", {"session_id": session["id"]}))
            assert empty["run_id"] is None and empty["items"] == [] and empty["has_more"] is False

            with pytest.raises(ToolError, match="场次不存在"):
                call(app, "get_recording_transcript", {"session_id": "missing"})

            now = utc_now()
            with store.db:
                store.db.execute(
                    "INSERT INTO analysis_runs"
                    "(id,session_id,config_key,config_json,created_at,state) "
                    "VALUES (?,?,?,?,?,'complete')",
                    ("run-t", session["id"], "cfg-t", "{}", now),
                )
                store.db.execute(
                    "INSERT INTO analysis_jobs"
                    "(id,run_id,job_key,sequence,kind,state,payload_json) "
                    "VALUES (?,?,?,?,?,'complete','{}')",
                    ("job-t", "run-t", "k1", 1, "segment"),
                )
                store.db.execute(
                    "INSERT INTO speaker_profiles"
                    "(id,run_id,number,namespace,embedding_json,clean_samples) "
                    "VALUES (?,?,?,?, '[]', 1)",
                    ("spk-1", "run-t", 1, "ns"),
                )
                texts = ["大家好，欢迎来到直播间", "今天讲产品优化", "谢谢支持"]
                for idx, text in enumerate(texts):
                    store.db.execute(
                        "INSERT INTO utterances"
                        "(id,run_id,job_id,start_at,end_at,speaker_ids_json,"
                        "text,flags_json,sources_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            f"utt-{idx}",
                            "run-t",
                            "job-t",
                            now,
                            now,
                            json.dumps(["spk-1"]),
                            text,
                            "[]",
                            "[]",
                        ),
                    )

            page1 = payload(
                call(app, "get_recording_transcript", {"session_id": session["id"], "limit": 2})
            )
            assert page1["count"] == 2 and page1["has_more"] is True
            assert [item["text"] for item in page1["items"]] == [
                "大家好，欢迎来到直播间",
                "今天讲产品优化",
            ]
            assert page1["items"][0]["speaker_label"] == "人物 1"

            page2 = payload(
                call(
                    app,
                    "get_recording_transcript",
                    {"session_id": session["id"], "after": page1["next_cursor"], "limit": 2},
                )
            )
            assert page2["count"] == 1 and page2["has_more"] is False
            assert page2["items"][0]["text"] == "谢谢支持"

            searched = payload(
                call(
                    app,
                    "get_recording_transcript",
                    {"session_id": session["id"], "query": "产品"},
                )
            )
            assert searched["count"] == 1
            assert searched["items"][0]["text"] == "今天讲产品优化"
    finally:
        client.close()
        store.close()
