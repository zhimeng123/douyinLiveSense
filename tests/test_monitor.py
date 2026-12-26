import asyncio
import time
from dataclasses import replace
from datetime import datetime

import pytest
from conftest import DISCONNECT, FakeCapture, FakeSource, eventually, live_room

from douyin_live_sense.monitor import Monitor, MonitorConflict
from douyin_live_sense.source import NeedsAttention, RoomInfo, SourceError
from douyin_live_sense.storage import Storage


async def test_start_idempotence_and_concurrent_multi_room(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    try:
        results = await asyncio.gather(
            monitor.start("123"), monitor.start("123"), monitor.start("456"), return_exceptions=True
        )
        assert not any(isinstance(r, Exception) for r in results)
        assert results[0]["room_id"] == "123" and results[1]["room_id"] == "123"
        assert {r["room_id"] for r in results} == {"123", "456"}
        task123 = monitor.rooms["123"].task
        await monitor.start("123")
        assert monitor.rooms["123"].task is task123
        await eventually(lambda: monitor.rooms["123"].state == "recording")
        await eventually(lambda: monitor.rooms["456"].state == "recording")
        session_id = monitor.rooms["123"].session["id"]
        await monitor.stop("123")
        assert monitor.rooms["123"].state == "stopped"
        assert monitor.rooms["456"].enabled and monitor.rooms["456"].state == "recording"
        assert store.room_guard("123")["enabled"] == 0
        assert store.session(session_id)["end_reason"] == "stopped"
        assert store.totals(session_id)[1] == 8 / 16000
        await monitor.stop()
        assert monitor.rooms["456"].state == "stopped"
    finally:
        await monitor.shutdown()
        store.close()


async def test_wait_start_live_then_offline_keeps_guard_enabled(settings):
    store = Storage(settings.data_dir)
    offline = RoomInfo("123", False, anchor_name="主播")
    source = FakeSource(offline, live_room(), offline)
    capture = FakeCapture((b"\x01\x02" * 8, DISCONNECT))
    monitor = Monitor(store, settings, source, capture)
    try:
        await monitor.start("123")
        await eventually(lambda: len(store.sessions()) == 1 and monitor.state == "waiting")
        session = store.sessions()[0]
        assert session["end_reason"] == "offline" and session["segment_count"] == 1
        assert monitor.enabled and store.guard()["enabled"]
        before = time.monotonic()
        await monitor.stop()
        assert time.monotonic() - before < 0.1
        calls = len(source.calls)
        await asyncio.sleep(0.02)
        assert len(source.calls) == calls
    finally:
        await monitor.shutdown()
        store.close()


async def test_offline_end_removes_transient_gap(settings):
    store = Storage(settings.data_dir)
    source = FakeSource(live_room(), RoomInfo("123", False, anchor_name="主播"))
    capture = FakeCapture((b"\x01\x02" * 8, DISCONNECT))
    monitor = Monitor(store, settings, source, capture)
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "waiting")
        session = store.sessions()[0]
        assert session["end_reason"] == "offline" and session["ended_at"]
        assert not [event for event in store.events(session["id"]) if event["kind"] == "gap"]
        assert store.totals(session["id"])[0] == 1
    finally:
        await monitor.stop()
        store.close()


async def test_reconnect_preserves_session_new_epoch_and_gap(settings):
    store = Storage(settings.data_dir)
    capture = FakeCapture((b"\x01\x02" * 8, DISCONNECT), (b"\x03\x04" * 8, None))
    source = FakeSource()
    monitor = Monitor(store, settings, source, capture)
    try:
        await monitor.start("123")
        await eventually(lambda: capture.calls == 2 and monitor.state == "recording")
        session_id = monitor.session["id"]
        assert len(store.sessions()) == 1 and len(source.calls) == 2
        assert monitor.last_error is None and monitor.retry_index == 0
        await monitor.stop()
        segments = store.segments(session_id)
        assert segments[0]["epoch_id"] != segments[1]["epoch_id"]
        assert datetime.fromisoformat(segments[1]["start_at"]) > datetime.fromisoformat(
            segments[0]["end_at"]
        )
        gaps = [event for event in store.events(session_id) if event["kind"] == "gap"]
        assert len(gaps) == 1 and gaps[0]["ended_at"] is not None
    finally:
        await monitor.shutdown()
        store.close()


async def test_network_error_still_retries(settings):
    store = Storage(settings.data_dir)
    source = FakeSource(SourceError("DNS failed"), SourceError("timeout"), live_room())
    monitor = Monitor(store, settings, source, FakeCapture())
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "recording")
        assert len(source.calls) == 3 and monitor.enabled
        assert monitor.last_error is None
    finally:
        await monitor.stop()
        store.close()


async def test_transient_resolve_failures_keep_retrying_with_backoff(settings):
    store = Storage(settings.data_dir)
    errors = [SourceError("解析失败") for _ in range(6)]
    source = FakeSource(*errors, live_room())
    monitor = Monitor(store, settings, source, FakeCapture())
    waits = []

    async def record_sleep(seconds):
        waits.append(seconds)

    monitor._sleep = record_sleep
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "recording")
        assert len(source.calls) == 7
        assert waits == [0.01, 0.02, 0.03, 0.04, 0.04, 0.04]
        assert monitor.enabled and monitor.last_error is None
    finally:
        await monitor.stop()
        store.close()


async def test_unavailable_room_stops_immediately(settings):
    store = Storage(settings.data_dir)
    source = FakeSource(SourceError("该内容暂时无法无法查看"))
    monitor = Monitor(store, settings, source, FakeCapture())
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "needs_attention")
        assert len(source.calls) == 1
        assert "无法解析该直播间" in monitor.status()["last_error"]
        assert "连续 5 次" not in monitor.status()["last_error"]
        assert not monitor.enabled and not store.guard()["enabled"]
    finally:
        await monitor.shutdown()
        store.close()


async def test_backoff_wait_is_interruptible_by_stop(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(SourceError("network failed")), FakeCapture())
    waits = []

    async def record_sleep(seconds):
        waits.append(seconds)
        if len(waits) >= 1:
            await asyncio.Event().wait()

    monitor._sleep = record_sleep
    try:
        await monitor.start("123")
        await eventually(lambda: len(waits) >= 1)
        assert waits == [0.01]
        await monitor.stop()
    finally:
        await monitor.shutdown()
        store.close()


async def test_attention_visible_redacted_and_not_restored(settings):
    store = Storage(settings.data_dir)
    settings = replace(settings, cookie="sessionid=private-secret")
    source = FakeSource(
        NeedsAttention("login required https://cdn.test/live?sign=secret sessionid=private-secret")
    )
    monitor = Monitor(store, settings, source, FakeCapture())
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "needs_attention")
        assert not monitor.enabled and not store.guard()["enabled"]
        assert (
            "private-secret" not in monitor.last_error and "sign=secret" not in monitor.last_error
        )
        restored = Monitor(store, settings, source, FakeCapture())
        await restored.restore()
        assert restored.state == "needs_attention" and restored.task is None
    finally:
        await monitor.shutdown()
        store.close()


async def test_shutdown_restore_keeps_session_and_manual_stop_disables(settings):
    store = Storage(settings.data_dir)
    first = Monitor(store, settings, FakeSource(), FakeCapture())
    second = None
    try:
        await first.start("123")
        await eventually(lambda: first.state == "recording")
        session_id = first.session["id"]
        await first.shutdown()
        assert store.guard()["enabled"] and store.session(session_id)["ended_at"] is None
        second = Monitor(store, settings, FakeSource(), FakeCapture())
        await second.restore()
        await eventually(lambda: second.state == "recording")
        assert second.session["id"] == session_id
        await second.stop()
        third = Monitor(store, settings, FakeSource(), FakeCapture())
        await third.restore()
        assert third.task is None and third.state == "stopped"
    finally:
        await first.shutdown()
        if second:
            await second.shutdown()
        store.close()


async def test_new_broadcast_closes_old_session(settings):
    store = Storage(settings.data_dir)
    source = FakeSource(live_room(live_id="old"), live_room(live_id="new"))
    capture = FakeCapture((b"\x01\x02" * 8, DISCONNECT), (b"\x03\x04" * 8, None))
    monitor = Monitor(store, settings, source, capture)
    try:
        await monitor.start("123")
        await eventually(lambda: capture.calls == 2 and monitor.state == "recording")
        sessions = store.sessions()
        assert len(sessions) == 2
        assert sessions[0]["source_live_id"] == "new"
        assert sessions[1]["end_reason"] == "new_live"
    finally:
        await monitor.stop()
        store.close()


async def test_disk_failure_keeps_tail_and_requests_action(settings, monkeypatch):
    store = Storage(settings.data_dir)
    settings = replace(settings, min_free_bytes=100)
    free = iter([1000, 0])
    monkeypatch.setattr(
        "douyin_live_sense.audio.shutil.disk_usage",
        lambda path: type("Usage", (), {"free": next(free)})(),
    )
    monitor = Monitor(store, settings, FakeSource(), FakeCapture((b"\x01\x02" * 64, None)))
    try:
        await monitor.start("123")
        await eventually(lambda: monitor.state == "needs_attention")
        assert store.totals(monitor.session["id"])[1] == 32 / 16000
        assert not monitor.enabled
    finally:
        await monitor.stop()
        store.close()


async def test_missing_ffmpeg_is_actionable(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(
        store, replace(settings, ffmpeg="nonexistent-ffmpeg"), FakeSource(), FakeCapture()
    )
    with pytest.raises(NeedsAttention, match="FFmpeg"):
        await monitor.start("123")
    assert not monitor.enabled and monitor.task is None
    store.close()


async def test_start_many_respects_max_rooms(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, replace(settings, max_rooms=2), FakeSource(), FakeCapture())
    try:
        result = await monitor.start_many(["111", "222"])
        assert result["active_count"] == 2 and result["max_rooms"] == 2
        assert set(result["started_rooms"]) == {"111", "222"}
        with pytest.raises(MonitorConflict, match="最多同时守卫 2"):
            await monitor.start("333")
        # Idempotent restart of an enabled room does not count against the cap.
        await monitor.start("111")
    finally:
        await monitor.stop()
        store.close()


class RoomSelectiveSource(FakeSource):
    async def resolve(self, room_id):
        if room_id == "111":
            raise NeedsAttention("login required for 111")
        return await super().resolve(room_id)


async def test_room_failure_is_isolated(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, RoomSelectiveSource(), FakeCapture())
    try:
        await monitor.start_many(["111", "222"])
        await eventually(lambda: monitor.rooms["111"].state == "needs_attention")
        await eventually(lambda: monitor.rooms["222"].state == "recording")
        assert not monitor.rooms["111"].enabled
        assert monitor.rooms["222"].enabled
        assert store.room_guard("111")["enabled"] == 0
        assert store.room_guard("222")["enabled"] == 1
    finally:
        await monitor.stop()
        store.close()


async def test_local_recording_is_mutually_exclusive_with_rooms(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    try:
        await monitor.start_local("microphone")
        with pytest.raises(MonitorConflict):
            await monitor.start("123")
        await monitor.stop_local()
        await monitor.start("123")
        with pytest.raises(MonitorConflict):
            await monitor.start_local("microphone")
    finally:
        await monitor.stop()
        store.close()


async def test_restore_keeps_stopped_cards_and_remove_room(settings):
    store = Storage(settings.data_dir)
    first = Monitor(store, settings, FakeSource(), FakeCapture())
    second = None
    try:
        await first.start_many(["111", "222"])
        await eventually(lambda: first.rooms["111"].state == "recording")
        await first.stop("222")
        await first.shutdown()
        second = Monitor(store, settings, FakeSource(), FakeCapture())
        await second.restore()
        assert set(second.rooms) == {"111", "222"}
        await eventually(lambda: second.rooms["111"].state == "recording")
        assert not second.rooms["222"].enabled
        with pytest.raises(MonitorConflict):
            second.remove_room("111")
        second.remove_room("222")
        assert "222" not in second.rooms and store.room_guard("222") is None
        with pytest.raises(KeyError):
            second.remove_room("222")
        # Per-room realtime toggle persists independently.
        second.rooms["111"].realtime_analysis = False
        updated = second.set_room_realtime("111", True)
        assert updated["realtime_analysis"] is True
        assert store.room_guard("111")["realtime_analysis"] == 1
        with pytest.raises(KeyError):
            second.set_room_realtime("missing", True)
        with pytest.raises(KeyError):
            await second.stop("missing")
    finally:
        if second:
            await second.stop()
        await first.shutdown()
        store.close()


async def test_remove_during_stop_does_not_resurrect(settings):
    store = Storage(settings.data_dir)
    monitor = Monitor(store, settings, FakeSource(), FakeCapture())
    try:
        await monitor.start("111")
        await eventually(lambda: monitor.rooms["111"].state == "recording")
        room = monitor.rooms["111"]
        original_cancel = room.cancel_task
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_cancel():
            started.set()
            await release.wait()
            await original_cancel()

        room.cancel_task = slow_cancel
        stop_task = asyncio.create_task(monitor.stop("111"))
        await eventually(lambda: started.is_set())
        monitor.remove_room("111")
        release.set()
        await stop_task
        assert "111" not in monitor.rooms
        assert store.room_guard("111") is None
    finally:
        await monitor.stop()
        store.close()
