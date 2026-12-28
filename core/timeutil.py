"""统一时区与分时段轮询调度。

全程序固定使用配置指定的时区（默认 +08:00），不依赖宿主机时区。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

DEFAULT_TZ = timezone(timedelta(hours=8))


def tz_from_offset(offset: str = "+08:00") -> timezone:
    """解析 '+08:00' / '-05:00' 形式；非法值回落 +08:00。"""
    try:
        sign = 1 if offset[0] == "+" else -1
        hh, mm = offset[1:].split(":")
        return timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))
    except (IndexError, ValueError, TypeError):
        return DEFAULT_TZ


def now_local(cfg: Any = None) -> datetime:
    tz = tz_from_offset(cfg.get("app.timezone", "+08:00")) if cfg else DEFAULT_TZ
    return datetime.now(tz)


def bounds_ms(cfg: Any, now: datetime | None = None) -> tuple[int, int]:
    """按 lookback_days 计算 (start_ms, end_ms)，供按时间窗拉待办的适配器使用。"""
    current = now or now_local(cfg)
    days = int(cfg.get("app.lookback_days", 7))
    start = (current.date() - timedelta(days=days))
    end = current.date()
    to_ms = lambda d: int(datetime.combine(d, time.min, tzinfo=current.tzinfo).timestamp() * 1000)
    return to_ms(start), to_ms(end) + 86400 * 1000 - 1


def poll_interval_seconds(cfg: Any, now: datetime | None = None) -> int:
    """按配置的白天/夜间时段返回休眠秒数，跨时段时截断到边界。"""
    current = now or now_local(cfg)
    d_start = int(cfg.get("app.poll.day_start", 8))
    d_end = int(cfg.get("app.poll.day_end", 20))
    day_sec = int(cfg.get("app.poll.day_interval", 120))
    night_sec = int(cfg.get("app.poll.night_interval", 3600))
    if d_start <= current.hour < d_end:
        interval = day_sec
        boundary = current.replace(hour=d_end, minute=0, second=0, microsecond=0)
    else:
        interval = night_sec
        boundary = current.replace(hour=d_start, minute=0, second=0, microsecond=0)
        if boundary <= current:
            boundary += timedelta(days=1)
    return max(1, min(interval, int((boundary - current).total_seconds())))
