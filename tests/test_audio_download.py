import time
import zipfile
from urllib.parse import unquote

from conftest import FakeCapture, FakeSource, login
from fastapi.testclient import TestClient

from douyin_live_sense.app import audio_member_names, create_app, session_start_label
from douyin_live_sense.audio import SegmentWriter
from douyin_live_sense.auth import sign_download_token
from douyin_live_sense.monitor import Monitor
from douyin_live_sense.storage import Storage, utc_now


def make_client(settings, auth):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    return store, TestClient(create_app(settings, monitor, auth=auth), base_url="http://127.0.0.1")


def add_ready_segments(store, settings, session_id, count):
    segments = []
    for index in range(count):
        writer = SegmentWriter(store, settings, session_id)
        writer.feed(bytes([index + 1, 0]) * 8, utc_now())
        segment_id = writer.segment["id"]
        writer.close()
        segments.append(store.segment(segment_id))
    return segments


def test_session_zip_contains_all_ready_segments(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播/甲", "标题")
    segments = add_ready_segments(store, settings, session["id"], 3)
    source_data = {segment["id"]: store.segment_path(segment).read_bytes() for segment in segments}
    try:
        with client:
            login(client)
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/zip"
            expected_name = f"主播甲 · {session_start_label(session['started_at'])}.zip"
            assert expected_name in unquote(response.headers["content-disposition"])
            import io

            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                expected_members = audio_member_names("主播甲", segments)
                assert archive.namelist() == expected_members
                for segment, member in zip(segments, expected_members, strict=True):
                    assert archive.read(member) == source_data[segment["id"]]
    finally:
        client.close()
        store.close()


def test_session_zip_skips_pending_segments(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    ready = add_ready_segments(store, settings, session["id"], 1)[0]
    store.reserve_segment(session["id"], "pending-epoch", utc_now(), settings.sample_rate)
    try:
        with client:
            login(client)
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 200
            import io

            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert archive.namelist() == audio_member_names("主播", [ready])
    finally:
        client.close()
        store.close()


def test_session_zip_404_when_empty(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    try:
        with client:
            login(client)
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 404
            assert response.json()["detail"] == "此场次尚无已保存完成的音频切片。"
    finally:
        client.close()
        store.close()


def test_session_zip_404_unknown_session(settings, auth):
    store, client = make_client(settings, auth)
    try:
        with client:
            login(client)
            response = client.get("/api/sessions/missing/audio.zip")
            assert response.status_code == 404
            assert response.json()["detail"] == "场次不存在。"
    finally:
        client.close()
        store.close()


def test_zip_temp_file_is_cleaned_up(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    try:
        with client:
            login(client)
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 200
            assert not list((settings.data_dir / "tmp").glob("*.zip"))
    finally:
        client.close()
        store.close()


def test_zip_download_requires_login(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    try:
        with client:
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 401
    finally:
        client.close()
        store.close()


def add_synthetic_segments(store, session_id, count):
    for _ in range(count):
        segment = store.reserve_segment(session_id, "epoch-synthetic", utc_now(), 16_000)
        path = store.segment_path(segment)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"RIFF" + b"\x00" * 32)
        store.complete_segment(segment["id"], 16_000)


def test_session_zip_includes_more_than_one_thousand_segments(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_synthetic_segments(store, session["id"], 1001)
    try:
        with client:
            login(client)
            response = client.get(f"/api/sessions/{session['id']}/audio.zip")
            assert response.status_code == 200
            import io

            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                names = archive.namelist()
                assert len(names) == 1001
                assert len(set(names)) == 1001
    finally:
        client.close()
        store.close()


def make_mcp_client(settings, auth):
    from dataclasses import replace

    resolved = replace(settings, mcp_enabled=True, public_url="https://example.test")
    store = Storage(resolved.data_dir)
    monitor = Monitor(store, resolved, FakeSource(), FakeCapture())
    return store, TestClient(
        create_app(resolved, monitor, auth=auth), base_url="http://127.0.0.1"
    )


def test_signed_download_works_without_cookie(settings, auth):
    store, client = make_mcp_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    token = sign_download_token(auth.secret, session["id"], int(time.time()) + 60)
    try:
        with client:
            response = client.get(f"/api/download/{token}")
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/zip"
    finally:
        client.close()
        store.close()


def test_signed_download_rejects_expired_and_tampered(settings, auth):
    store, client = make_mcp_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    expired = sign_download_token(auth.secret, session["id"], int(time.time()) - 1)
    valid = sign_download_token(auth.secret, session["id"], int(time.time()) + 60)
    try:
        with client:
            assert client.get(f"/api/download/{expired}").status_code == 403
            assert client.get(f"/api/download/{valid}x").status_code == 403
    finally:
        client.close()
        store.close()


def test_signed_download_404_after_session_deleted(settings, auth):
    store, client = make_mcp_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    token = sign_download_token(auth.secret, session["id"], int(time.time()) + 60)
    store.delete_session(session["id"])
    try:
        with client:
            response = client.get(f"/api/download/{token}")
            assert response.status_code == 404
            assert response.json()["detail"] == "场次不存在。"
    finally:
        client.close()
        store.close()


def test_signed_download_route_absent_when_mcp_disabled(settings, auth):
    store, client = make_client(settings, auth)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready_segments(store, settings, session["id"], 1)
    token = sign_download_token(auth.secret, session["id"], int(time.time()) + 60)
    try:
        with client:
            login(client)
            assert client.get(f"/api/download/{token}").status_code == 404
    finally:
        client.close()
        store.close()
