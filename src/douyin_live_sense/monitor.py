import asyncio
import logging
import os
import random
import shutil
import time

from .audio import FFmpegCapture, SegmentWriter
from .config import Settings
from .preferences import Preferences
from .security import redact
from .source import DouyinSource, LiveSource, NeedsAttention, SourceError, normalize_room
from .storage import Storage, utc_now

logger = logging.getLogger(__name__)


class MonitorConflict(Exception):
    pass


class RoomGuard:
    """One Douyin room's guard loop and state."""

    def __init__(
        self,
        monitor: "Monitor",
        room_id: str,
        *,
        realtime_analysis: bool = False,
        last_error: str | None = None,
    ):
        self.monitor = monitor
        self.room_id = room_id
        self.enabled = False
        self.realtime_analysis = realtime_analysis
        self.state = "needs_attention" if last_error else "stopped"
        self.last_error = last_error
        self.session: dict | None = None
        self.anchor_name = ""
        self.title = ""
        self.last_audio_at: str | None = None
        self.retry_deadline: float | None = None
        self.writer: SegmentWriter | None = None
        self.retry_index = 0
        self.transient_gap_id: int | None = None
        self.task: asyncio.Task | None = None

    @property
    def store(self) -> Storage:
        return self.monitor.store

    @property
    def settings(self) -> Settings:
        return self.monitor.settings

    def persist(self) -> None:
        # A room removed while a stop is in flight must not resurrect its row.
        if self.monitor.rooms.get(self.room_id) is not self:
            return
        self.store.upsert_room_guard(
            self.room_id,
            enabled=self.enabled,
            realtime_analysis=self.realtime_analysis,
            last_error=self.last_error or "",
        )

    def _disk_status(self) -> dict:
        free_bytes: int | None = None
        total_bytes: int | None = None
        try:
            stat = os.statvfs(self.store.data_dir)
            free_bytes = stat.f_bavail * stat.f_frsize
            total_bytes = stat.f_blocks * stat.f_frsize
        except (AttributeError, OSError):
            try:
                usage = shutil.disk_usage(self.store.data_dir)
                free_bytes = usage.free
                total_bytes = getattr(usage, "total", None)
            except (OSError, StopIteration):
                pass
        if free_bytes is None:
            return {
                "free_bytes": None,
                "total_bytes": None,
                "min_free_bytes": self.settings.min_free_bytes,
                "low_disk": False,
                "critical_disk": False,
                "estimated_hours": None,
            }
        # 16-bit mono PCM: 2 bytes/sample * sample_rate * 3600 seconds/hour
        bytes_per_hour = max(1, self.settings.sample_rate * 2 * 3600)
        warn_threshold = (
            max(self.settings.min_free_bytes * 5, 5_000_000_000)
            if self.settings.min_free_bytes
            else 0
        )
        return {
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
            "min_free_bytes": self.settings.min_free_bytes,
            "low_disk": bool(warn_threshold and free_bytes < warn_threshold),
            "critical_disk": bool(
                self.settings.min_free_bytes and free_bytes < self.settings.min_free_bytes
            ),
            "estimated_hours": round(free_bytes / bytes_per_hour, 1),
        }

    def status(self) -> dict:
        session_id = self.session["id"] if self.session else None
        count, seconds = self.store.totals(session_id)
        if self.writer:
            seconds += self.writer.open_samples / self.settings.sample_rate
        return {
            "room_id": self.room_id,
            "enabled": self.enabled,
            "state": self.state,
            "realtime_analysis": self.realtime_analysis,
            "anchor_name": self.anchor_name,
            "title": self.title,
            "session_id": session_id,
            "started_at": self.session["started_at"] if self.session else None,
            "last_audio_at": self.last_audio_at,
            "last_error": self.last_error,
            "segment_count": count,
            "captured_seconds": seconds,
            "retry_in_seconds": max(0, self.retry_deadline - time.monotonic())
            if self.retry_deadline
            else None,
        }

    async def cancel_task(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        elif self.task:
            self.task.result()
        self.task = None

    def _finish_session(self, reason: str) -> None:
        if self.session:
            if reason == "offline" and self.transient_gap_id is not None:
                self.store.delete_event(self.transient_gap_id)
            self.transient_gap_id = None
            self.store.finish_session(self.session["id"], reason)
            self.session = None

    def _on_audio(self, received_at: str) -> None:
        if self.state != "recording":
            self.store.close_gap(self.session["id"], received_at)
            self.transient_gap_id = None
            logger.info("开始采集直播间 %s，场次 %s", self.room_id, self.session["id"])
        self.state = "recording"
        self.last_audio_at = received_at
        self.last_error = None
        self.retry_index = 0

    async def _sleep(self, seconds: float, jitter: bool = False) -> None:
        if jitter:
            seconds = seconds * random.uniform(0.9, 1.1)
        # Test seam: tests may replace Monitor._sleep before starting a guard.
        override = self.monitor.__dict__.get("_sleep")
        if override is not None:
            await override(seconds)
            return
        self.retry_deadline = time.monotonic() + seconds
        try:
            await asyncio.sleep(seconds)
        finally:
            self.retry_deadline = None

    async def _run(self) -> None:
        monitor = self.monitor
        try:
            while self.enabled:
                capture_failure = False
                try:
                    self.state = "reconnecting" if self.session else "checking"
                    room = await monitor.source.resolve(self.room_id)
                    self.anchor_name, self.title = room.anchor_name, room.title
                    self.retry_index = 0
                    if not room.is_live:
                        self._finish_session("offline")
                        self.state = "waiting"
                        self.last_error = None
                        self.retry_index = 0
                        await self._sleep(self.settings.poll_seconds, jitter=True)
                        continue
                    if (
                        self.session
                        and room.source_live_id
                        and self.session["source_live_id"]
                        and room.source_live_id != self.session["source_live_id"]
                    ):
                        self._finish_session("new_live")
                    if not self.session:
                        self.session = self.store.create_session(
                            self.room_id, room.source_live_id, room.anchor_name, room.title
                        )
                    self.writer = SegmentWriter(
                        self.store, self.settings, self.session["id"],
                        segment_seconds=monitor.segment_seconds,
                    )
                    try:
                        await monitor.capture.run(room, self.writer, self._on_audio)
                        capture_failure = True
                        raise SourceError("采集连接已关闭，重新检查直播状态。")
                    except SourceError:
                        capture_failure = True
                        raise
                    finally:
                        self.writer.close()
                        self.writer = None
                except NeedsAttention:
                    raise
                except SourceError as error:
                    self.last_error = redact(str(error), self.settings.cookie)
                    logger.warning(
                        "直播间 %s: %s %s",
                        self.room_id,
                        self.last_error,
                        redact(error.diagnostic, self.settings.cookie),
                    )
                    self.state = "reconnecting"
                    if self.session:
                        gap_id = self.store.open_gap(
                            self.session["id"],
                            self.last_error,
                            self.store.last_segment_end(self.session["id"]),
                        )
                        if capture_failure and gap_id is not None:
                            self.transient_gap_id = gap_id
                    unavailable_markers = ("无法查看", "不存在", "已被封禁", "已下架")
                    if any(marker in self.last_error for marker in unavailable_markers):
                        raise NeedsAttention(
                            "无法解析该直播间，请确认直播间 ID 是否存在或已被封禁。"
                        ) from error
                    delays = self.settings.retry_delays
                    if self.retry_index < len(delays):
                        delay = delays[self.retry_index]
                    else:
                        base_max = max(delays) if delays else 30.0
                        if base_max >= 1.0:
                            step = self.retry_index - len(delays) + 1
                            delay = min(base_max * (2**step), max(300.0, base_max))
                        else:
                            delay = base_max
                    self.retry_index += 1
                    await self._sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            message = (
                str(error)
                if isinstance(error, NeedsAttention)
                else f"{type(error).__name__}: {error}"
            )
            self.last_error = redact(message, self.settings.cookie)
            logger.error("直播间 %s 守卫需要处理: %s", self.room_id, self.last_error)
            if isinstance(error, SourceError) and error.diagnostic:
                logger.error("详情: %s", redact(error.diagnostic, self.settings.cookie))
            self.enabled = False
            self.state = "needs_attention"
            self.persist()
            self.store.set_guard(self.room_id, False, self.last_error)
            if self.session:
                self.store.event(self.session["id"], "needs_attention", self.last_error)
                self.store.open_gap(
                    self.session["id"],
                    self.last_error,
                    self.store.last_segment_end(self.session["id"]),
                )


class Monitor:
    def __init__(
        self,
        store: Storage,
        settings: Settings,
        source: LiveSource | None = None,
        capture: FFmpegCapture | None = None,
        preferences: Preferences | None = None,
    ):
        self.store = store
        self.settings = settings
        self.preferences = preferences
        self.source = source or DouyinSource(settings.cookie, settings.resolve_seconds)
        self.capture = capture or FFmpegCapture(settings)
        self.lock = asyncio.Lock()
        self.rooms: dict[str, RoomGuard] = {}
        for saved in store.room_guards():
            self.rooms[saved["room_id"]] = RoomGuard(
                self,
                saved["room_id"],
                realtime_analysis=bool(saved["realtime_analysis"]),
                last_error=saved["last_error"],
            )
        self.mode: str | None = None
        self.local_source: str | None = None
        self._local_session: dict | None = None
        self._local_writer: SegmentWriter | None = None
        self._local_enabled = False
        self._local_last_audio_at: str | None = None
        self._local_last_error: str | None = None
        self._compat_session: dict | None = None
        self._compat_enabled = False

    # --- Compatibility views over the primary room / local recording ---
    def _primary_room(self) -> RoomGuard | None:
        for room in self.rooms.values():
            if room.enabled:
                return room
        return next(iter(self.rooms.values()), None)

    @property
    def enabled(self) -> bool:
        if self.mode == "local" and self._local_enabled:
            return True
        if any(room.enabled for room in self.rooms.values()):
            return True
        return self._compat_enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._compat_enabled = bool(value)

    @property
    def session(self) -> dict | None:
        if self.mode == "local":
            return self._local_session
        primary = self._primary_room()
        if primary is not None and primary.session:
            return primary.session
        for room in self.rooms.values():
            if room.session:
                return room.session
        return self._compat_session

    @session.setter
    def session(self, value: dict | None) -> None:
        if self.mode == "local":
            self._local_session = value
            return
        primary = self._primary_room()
        if primary is not None:
            primary.session = value
        else:
            self._compat_session = value

    @property
    def room_id(self) -> str | None:
        if self.mode == "local":
            return "local"
        primary = self._primary_room()
        if primary is not None:
            return primary.room_id
        guard = self.store.guard()
        return guard["room_id"]

    @room_id.setter
    def room_id(self, value: str | None) -> None:
        primary = self._primary_room()
        if primary is not None and value not in {None, "local"}:
            primary.room_id = value

    @property
    def state(self) -> str:
        if self.mode == "local":
            return "recording" if self._local_enabled else "stopped"
        primary = self._primary_room()
        if primary is not None:
            return primary.state
        guard = self.store.guard()
        return "needs_attention" if guard["last_error"] else "stopped"

    @state.setter
    def state(self, value: str) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.state = value

    @property
    def task(self) -> asyncio.Task | None:
        primary = self._primary_room()
        return primary.task if primary else None

    @task.setter
    def task(self, value: asyncio.Task | None) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.task = value

    @property
    def last_error(self) -> str | None:
        if self.mode == "local":
            return self._local_last_error
        primary = self._primary_room()
        return primary.last_error if primary else self.store.guard()["last_error"]

    @last_error.setter
    def last_error(self, value: str | None) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.last_error = value
        else:
            self._local_last_error = value

    @property
    def retry_index(self) -> int:
        primary = self._primary_room()
        return primary.retry_index if primary else 0

    @retry_index.setter
    def retry_index(self, value: int) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.retry_index = value

    @property
    def anchor_name(self) -> str:
        if self.mode == "local" and self._local_session:
            return self._local_session["anchor_name"]
        primary = self._primary_room()
        return primary.anchor_name if primary else ""

    @anchor_name.setter
    def anchor_name(self, value: str) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.anchor_name = value

    @property
    def title(self) -> str:
        if self.mode == "local" and self._local_session:
            return self._local_session["title"]
        primary = self._primary_room()
        return primary.title if primary else ""

    @title.setter
    def title(self, value: str) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.title = value

    @property
    def last_audio_at(self) -> str | None:
        if self.mode == "local":
            return self._local_last_audio_at
        primary = self._primary_room()
        return primary.last_audio_at if primary else None

    @last_audio_at.setter
    def last_audio_at(self, value: str | None) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.last_audio_at = value
        else:
            self._local_last_audio_at = value

    @property
    def writer(self) -> SegmentWriter | None:
        if self.mode == "local":
            return self._local_writer
        primary = self._primary_room()
        return primary.writer if primary else None

    @writer.setter
    def writer(self, value: SegmentWriter | None) -> None:
        if self.mode == "local":
            self._local_writer = value
            return
        primary = self._primary_room()
        if primary is not None:
            primary.writer = value

    @property
    def retry_deadline(self) -> float | None:
        primary = self._primary_room()
        return primary.retry_deadline if primary else None

    @retry_deadline.setter
    def retry_deadline(self, value: float | None) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary.retry_deadline = value

    # --- Lifecycle ---
    async def restore(self) -> None:
        for failure in self.store.recover():
            logger.error("音频恢复失败: %s", failure)
        self.store.close_stale_epochs()
        self.store.finish_local_sessions("service_restart")
        # Rebuild cards from persisted room_guards (keeps stopped cards).
        self.rooms = {}
        for saved in self.store.room_guards():
            self.rooms[saved["room_id"]] = RoomGuard(
                self,
                saved["room_id"],
                realtime_analysis=bool(saved["realtime_analysis"]),
                last_error=saved["last_error"],
            )
        for saved in self.store.room_guards():
            if saved["enabled"]:
                async with self.lock:
                    room = self.rooms[saved["room_id"]]
                    if not room.enabled:
                        self._start_room_locked(room, bool(saved["realtime_analysis"]))

    def _start_room_locked(self, room: RoomGuard, realtime_analysis: bool) -> None:
        room.session = self.store.open_session(room.room_id)
        room.anchor_name = room.session["anchor_name"] if room.session else ""
        room.title = room.session["title"] if room.session else ""
        room.last_audio_at = None
        room.last_error = None
        room.retry_index = 0
        room.transient_gap_id = None
        room.enabled = True
        room.realtime_analysis = realtime_analysis
        room.state = "checking"
        room.persist()
        self.store.set_guard(room.room_id, True)
        self.store.set_realtime(realtime_analysis)
        if room.session:
            self.store.open_gap(
                room.session["id"],
                "服务重新启动或重新启用守卫",
                self.store.last_segment_end(room.session["id"]),
            )
        room.task = asyncio.create_task(room._run(), name=f"douyin-monitor-{room.room_id}")

    async def start(self, value: str, realtime_analysis: bool = False) -> dict:
        room_id = normalize_room(value)
        result = await self.start_many([room_id], realtime_analysis)
        room = self.rooms.get(room_id)
        if room is not None:
            # Single-room callers expect this room's fields at the top level.
            merged = {**result, **room.status()}
            merged["rooms"] = result["rooms"]
            merged["active_count"] = result["active_count"]
            merged["max_rooms"] = result["max_rooms"]
            merged["realtime_count"] = result["realtime_count"]
            merged["segment_seconds"] = result["segment_seconds"]
            merged["data_dir"] = result["data_dir"]
            merged["time_basis"] = result["time_basis"]
            merged["started_rooms"] = result["started_rooms"]
            return merged
        return result

    async def start_many(self, values: list[str], realtime_analysis: bool = False) -> dict:
        room_ids: list[str] = []
        seen: set[str] = set()
        for value in values:
            room_id = normalize_room(value)
            if room_id not in seen:
                seen.add(room_id)
                room_ids.append(room_id)
        async with self.lock:
            if self.mode == "local" and self._local_enabled:
                raise MonitorConflict("正在进行本机录音，请先停止本机录音。")
            enabled_count = sum(1 for room in self.rooms.values() if room.enabled)
            to_start = [
                room_id
                for room_id in room_ids
                if not (room_id in self.rooms and self.rooms[room_id].enabled)
            ]
            if enabled_count + len(to_start) > self.settings.max_rooms:
                raise MonitorConflict(
                    f"最多同时守卫 {self.settings.max_rooms} 个直播间，请先停止其他直播间。"
                )
            if to_start and not shutil.which(self.settings.ffmpeg):
                raise NeedsAttention("未找到 FFmpeg。请先安装 FFmpeg 并加入 PATH。")
            started: list[str] = []
            for room_id in room_ids:
                room = self.rooms.get(room_id)
                if room is not None and room.enabled:
                    continue
                if room is None:
                    room = RoomGuard(self, room_id)
                    self.rooms[room_id] = room
                self._start_room_locked(room, realtime_analysis)
                started.append(room_id)
            result = self.status()
            result["started_rooms"] = started
            return result

    async def _stop_room_locked(self, room: RoomGuard) -> None:
        room.enabled = False
        room.persist()
        await room.cancel_task()
        room._finish_session("stopped")
        room.state = "stopped"
        room.last_error = None
        room.persist()
        self.store.set_guard(room.room_id, False)
        if not any(r.enabled for r in self.rooms.values()):
            self.store.set_realtime(False)

    async def stop(self, room_id: str | None = None) -> dict:
        async with self.lock:
            if room_id is not None:
                room = self.rooms.get(room_id)
                if room is None:
                    raise KeyError(room_id)
                if room.enabled:
                    await self._stop_room_locked(room)
                return self.status()
            if self.mode == "local":
                return self._finish_local("stopped")
            enabled_rooms = [room for room in self.rooms.values() if room.enabled]
            for room in enabled_rooms:
                room.enabled = False
                room.persist()
            if enabled_rooms:
                await asyncio.gather(*(room.cancel_task() for room in enabled_rooms))
            for room in enabled_rooms:
                room._finish_session("stopped")
                room.state = "stopped"
                room.last_error = None
                room.persist()
                self.store.set_guard(room.room_id, False)
            if enabled_rooms:
                self.store.set_realtime(False)
            return self.status()

    def remove_room(self, room_id: str) -> None:
        room = self.rooms.get(room_id)
        if room is None:
            raise KeyError(room_id)
        if room.enabled:
            raise MonitorConflict("请先停止该直播间守卫再移除。")
        del self.rooms[room_id]
        self.store.delete_room_guard(room_id)

    def set_room_realtime(self, room_id: str, enabled: bool) -> dict:
        room = self.rooms.get(room_id)
        if room is None:
            raise KeyError(room_id)
        room.realtime_analysis = enabled
        room.persist()
        self.store.set_realtime(enabled)
        return room.status()

    def active_session_ids(self) -> set[str]:
        ids = {
            room.session["id"] for room in self.rooms.values() if room.session
        }
        if self.mode == "local" and self._local_session:
            ids.add(self._local_session["id"])
        if self._compat_session and not self.rooms and self.mode != "local":
            ids.add(self._compat_session["id"])
        return ids

    def live_realtime_session_ids(self) -> set[str]:
        ids = {
            room.session["id"]
            for room in self.rooms.values()
            if room.enabled and room.realtime_analysis and room.session
        }
        if (
            self.mode == "local"
            and self._local_enabled
            and self._local_session
            and self.store.guard()["realtime_analysis"]
        ):
            ids.add(self._local_session["id"])
        if (
            self._compat_session
            and self._compat_enabled
            and not self.rooms
            and self.store.guard()["realtime_analysis"]
        ):
            ids.add(self._compat_session["id"])
        return ids

    # --- Local recording ---
    async def start_local(self, source: str, realtime_analysis: bool = False) -> dict:
        if source not in {"system", "microphone"}:
            raise ValueError("未知的录音来源。")
        async with self.lock:
            if self.mode == "local" and self._local_enabled:
                raise MonitorConflict("正在监听或录音，请先停止当前任务。")
            if any(room.enabled for room in self.rooms.values()):
                raise MonitorConflict("正在监听或录音，请先停止当前任务。")
            self.local_source = source
            self.mode = "local"
            self._local_session = self.store.create_session(
                "local", source, "本机录音", "系统声音" if source == "system" else "麦克风输入"
            )
            self._local_last_audio_at = None
            self._local_last_error = None
            self._local_enabled = True
            self.store.set_realtime(realtime_analysis)
            self.store.set_guard("local", False)
            self._local_writer = SegmentWriter(
                self.store, self.settings, self._local_session["id"],
                segment_seconds=self.segment_seconds,
            )
            return self.status()

    def segment_seconds(self) -> float:
        if self.preferences is None:
            return float(self.settings.segment_seconds)
        return float(self.preferences.segment_seconds())

    def feed_local(self, pcm: bytes) -> None:
        if self.mode != "local" or not self._local_enabled or self._local_writer is None:
            raise MonitorConflict("本机录音未在运行。")
        if self.state != "recording":
            self.store.close_gap(self._local_session["id"], utc_now())
        now = utc_now()
        self._local_writer.feed(pcm, now)
        self._local_last_audio_at = now
        self._local_last_error = None

    async def stop_local(self, reason: str = "stopped") -> dict:
        async with self.lock:
            if self.mode != "local":
                return self.status()
            return self._finish_local(reason)

    def _finish_local(self, reason: str) -> dict:
        if self._local_writer:
            self._local_writer.close()
            self._local_writer = None
        if self._local_session:
            self.store.finish_session(self._local_session["id"], reason)
            self._local_session = None
        self._local_enabled = False
        self.mode = None
        self.local_source = None
        self._local_last_error = None
        self.store.set_realtime(False)
        return self.status()

    async def shutdown(self) -> None:
        async with self.lock:
            if self.mode == "local":
                self._finish_local("stopped")
                return
            enabled_rooms = [room for room in self.rooms.values() if room.enabled]
            if enabled_rooms:
                await asyncio.gather(*(room.cancel_task() for room in enabled_rooms))
            for room in enabled_rooms:
                if room.session:
                    self.store.open_gap(
                        room.session["id"],
                        "服务关闭，等待下次启动恢复",
                        self.store.last_segment_end(room.session["id"]),
                    )

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    # Legacy single-room helpers kept for compatibility with older tests/callers.
    async def _cancel_task(self) -> None:
        primary = self._primary_room()
        if primary is not None:
            await primary.cancel_task()

    def _finish_session(self, reason: str) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary._finish_session(reason)

    def _on_audio(self, received_at: str) -> None:
        primary = self._primary_room()
        if primary is not None:
            primary._on_audio(received_at)

    async def _run(self) -> None:
        primary = self._primary_room()
        if primary is not None:
            await primary._run()

    def _disk_status(self) -> dict:
        free_bytes: int | None = None
        total_bytes: int | None = None
        try:
            stat = os.statvfs(self.store.data_dir)
            free_bytes = stat.f_bavail * stat.f_frsize
            total_bytes = stat.f_blocks * stat.f_frsize
        except (AttributeError, OSError):
            try:
                usage = shutil.disk_usage(self.store.data_dir)
                free_bytes = usage.free
                total_bytes = getattr(usage, "total", None)
            except (OSError, StopIteration):
                pass
        if free_bytes is None:
            return {
                "free_bytes": None,
                "total_bytes": None,
                "min_free_bytes": self.settings.min_free_bytes,
                "low_disk": False,
                "critical_disk": False,
                "estimated_hours": None,
            }
        # 16-bit mono PCM: 2 bytes/sample * sample_rate * 3600 seconds/hour
        bytes_per_hour = max(1, self.settings.sample_rate * 2 * 3600)
        warn_threshold = (
            max(self.settings.min_free_bytes * 5, 5_000_000_000)
            if self.settings.min_free_bytes
            else 0
        )
        return {
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
            "min_free_bytes": self.settings.min_free_bytes,
            "low_disk": bool(warn_threshold and free_bytes < warn_threshold),
            "critical_disk": bool(
                self.settings.min_free_bytes and free_bytes < self.settings.min_free_bytes
            ),
            "estimated_hours": round(free_bytes / bytes_per_hour, 1),
        }

    def status(self) -> dict:
        primary = self._primary_room()
        session = self.session
        session_id = session["id"] if session else None
        count, seconds = self.store.totals(session_id)
        writer = self.writer
        if writer:
            seconds += writer.open_samples / self.settings.sample_rate
        if self.mode == "local":
            mode = "local"
            realtime = bool(self.store.guard()["realtime_analysis"])
            state = "recording" if self._local_enabled else "stopped"
        elif primary is not None:
            mode = "douyin"
            realtime = primary.realtime_analysis
            state = primary.state
        else:
            mode = None
            realtime = bool(self.store.guard()["realtime_analysis"])
            state = self.store.guard()["last_error"] and "needs_attention" or "stopped"
        rooms = [room.status() for room in self.rooms.values()]
        return {
            "state": state,
            "enabled": self.enabled,
            "mode": mode,
            "source": self.local_source if self.mode == "local" else None,
            "realtime_analysis": realtime,
            "room_id": self.room_id,
            "anchor_name": self.anchor_name,
            "title": self.title,
            "session_id": session_id,
            "started_at": session["started_at"] if session else None,
            "last_audio_at": self.last_audio_at,
            "last_error": self.last_error,
            "segment_count": count,
            "captured_seconds": seconds,
            "segment_seconds": self.segment_seconds(),
            "retry_in_seconds": primary.retry_deadline - time.monotonic()
            if primary is not None and primary.retry_deadline
            else None,
            "data_dir": str(self.store.data_dir),
            "time_basis": "音频接收时间（北京时间）",
            "rooms": rooms,
            "active_count": sum(1 for room in self.rooms.values() if room.enabled),
            "max_rooms": self.settings.max_rooms,
            "realtime_count": sum(
                1 for room in self.rooms.values() if room.enabled and room.realtime_analysis
            ),
            "disk": self._disk_status(),
        }
