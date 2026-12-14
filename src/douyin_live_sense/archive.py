from .monitor import Monitor
from .storage import Storage


class ArchiveError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
        self.status = status


def list_sessions(
    store: Storage, limit: int = 20, offset: int = 0, room_id: str | None = None
) -> list[dict]:
    return store.sessions(limit, offset, room_id=room_id)


def session_detail(store: Storage, session_id: str) -> dict:
    session = store.session(session_id)
    if not session:
        raise ArchiveError("场次不存在。", 404)
    session["segment_count"], session["duration_seconds"] = store.totals(session_id)
    return session


def delete_session(store: Storage, monitor: Monitor, session_id: str) -> str:
    if not store.session(session_id):
        raise ArchiveError("场次不存在。", 404)
    if session_id in monitor.active_session_ids():
        raise ArchiveError("该合集正在采集中，请先停止采集再删除。", 409)
    busy = store.db.execute(
        "SELECT 1 FROM analysis_runs WHERE session_id=? "
        "AND state IN ('pending','processing') LIMIT 1",
        (session_id,),
    ).fetchone()
    if busy:
        raise ArchiveError("该合集正在分析中，请等待分析结束后再删除。", 409)
    store.delete_session(session_id)
    return session_id
