"""通用周期性后台任务原语：跨进程非阻塞文件锁 + 按间隔节流 + 失败快速重试。

供常驻 worker 与 Web 控制台共用，避免两个进程同时执行同一类后台维护动作。
不依赖任何业务模型或数据源。
"""
from __future__ import annotations

import fcntl
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[bool]:
    """尝试获取非阻塞独占文件锁；被占用时 yield False，不阻塞调用方。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def should_run(
    last_ts: str | None,
    now: datetime,
    interval_minutes: int,
    *,
    last_status: str = "ok",
    fail_retry_minutes: int = 5,
) -> bool:
    """按上次执行时间与状态判断本轮是否该触发。

    无历史记录或时间不可解析时立即执行；失败按 fail_retry_minutes 快速重试，
    正常按 interval_minutes 节流。
    """
    if not last_ts:
        return True
    try:
        prev = datetime.fromisoformat(last_ts)
    except ValueError:
        return True
    if (prev.tzinfo is None) != (now.tzinfo is None):
        prev = prev.replace(tzinfo=now.tzinfo)
    cool = fail_retry_minutes if last_status == "failed" else interval_minutes
    elapsed = (now - prev).total_seconds()
    return elapsed < 0 or elapsed >= cool * 60
