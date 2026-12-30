"""通用周期任务原语：跨进程锁与节流判断。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.periodic import exclusive_lock, should_run


def test_should_run_interval_and_fail_retry():
    now = datetime(2026, 12, 30, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    recent = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
    old = (now - timedelta(minutes=40)).isoformat(timespec="seconds")

    assert should_run(None, now, 30) is True
    assert should_run("bad-ts", now, 30) is True
    assert should_run(recent, now, 30) is False
    assert should_run(old, now, 30) is True
    # 失败后 5 分钟即可重试，不必等满 30 分钟
    assert should_run(recent, now, 30, last_status="failed") is True
    assert should_run((now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                      now, 30, last_status="failed") is False


def test_should_run_naive_aware_mix():
    now = datetime(2026, 12, 30, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    assert should_run("2026-12-30T09:50:00", now, 30) is False
    assert should_run("2026-12-30T09:00:00", now, 30) is True


def test_exclusive_lock_non_blocking(tmp_path):
    path = tmp_path / "task.lock"
    with exclusive_lock(path) as acquired:
        assert acquired is True
        with exclusive_lock(path) as second:
            assert second is False
    with exclusive_lock(path) as again:
        assert again is True
