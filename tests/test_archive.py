import pytest
from conftest import FakeCapture, FakeSource

from douyin_live_sense import archive
from douyin_live_sense.monitor import Monitor
from douyin_live_sense.storage import Storage, utc_now


def make(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    return store, monitor


def add_ready(store, session_id, seconds=1):
    segment = store.reserve_segment(session_id, "epoch-1", utc_now(), 16_000)
    store.complete_segment(segment["id"], 16_000 * seconds)
    return store.segment(segment["id"])


def test_session_detail_adds_counts(settings):
    store, _ = make(settings)
    session = store.create_session("123", "live", "主播", "标题")
    add_ready(store, session["id"])
    detail = archive.session_detail(store, session["id"])
    assert detail["segment_count"] == 1
    assert detail["duration_seconds"] == pytest.approx(1.0)
    store.close()


def test_session_detail_missing_raises_404(settings):
    store, _ = make(settings)
    with pytest.raises(archive.ArchiveError) as error:
        archive.session_detail(store, "missing")
    assert error.value.status == 404
    assert error.value.message == "场次不存在。"
    store.close()


def test_delete_blocks_recording(settings):
    store, monitor = make(settings)
    session = store.create_session("123", "live", "主播", "标题")
    monitor.session = session
    with pytest.raises(archive.ArchiveError) as error:
        archive.delete_session(store, monitor, session["id"])
    assert error.value.status == 409
    assert "正在采集中" in error.value.message
    store.close()


def test_delete_blocks_pending_analysis(settings):
    store, monitor = make(settings)
    session = store.create_session("123", "live", "主播", "标题")
    with store.db:
        store.db.execute(
            "INSERT INTO analysis_runs(id,session_id,config_key,config_json,created_at,state) "
            "VALUES (?,?,?,?,?,'pending')",
            ("run-1", session["id"], "k", "{}", utc_now()),
        )
    with pytest.raises(archive.ArchiveError) as error:
        archive.delete_session(store, monitor, session["id"])
    assert error.value.status == 409
    assert "正在分析中" in error.value.message
    store.close()


def test_delete_removes_session(settings):
    store, monitor = make(settings)
    session = store.create_session("123", "live", "主播", "标题")
    assert archive.delete_session(store, monitor, session["id"]) == session["id"]
    assert store.session(session["id"]) is None
    store.close()


def test_delete_blocks_any_active_room_session(settings):
    store, monitor = make(settings)
    monitor.upsert_room_guard("111", enabled=True) if hasattr(monitor, "upsert_room_guard") else None
    from douyin_live_sense.monitor import RoomGuard
    room1 = RoomGuard(monitor, "111"); room1.enabled = True
    room2 = RoomGuard(monitor, "222"); room2.enabled = True
    monitor.rooms = {"111": room1, "222": room2}
    s1 = store.create_session("111", "l1", "A", "T")
    s2 = store.create_session("222", "l2", "B", "T")
    room1.session, room2.session = s1, s2
    for session in (s1, s2):
        with pytest.raises(archive.ArchiveError) as error:
            archive.delete_session(store, monitor, session["id"])
        assert error.value.status == 409
    store.close()
