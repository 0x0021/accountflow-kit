"""Web 手动唤醒 worker 的轻量文件信号。"""
from __future__ import annotations

from pathlib import Path

from core.wakeup import request_wakeup, wait_or_wakeup, wakeup_path


def test_request_wakeup_interrupts_sleep(tmp_path: Path):
    data_dir = tmp_path / "data"
    flag = wakeup_path(data_dir)
    assert wait_or_wakeup(0.02, data_dir, tick=0.01) is False
    request_wakeup(data_dir)
    assert flag.exists()
    assert wait_or_wakeup(60, data_dir, tick=0.01) is True
    assert not flag.exists()
