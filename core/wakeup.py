"""Web 手动触发后立即唤醒 worker 的轻量文件信号。

worker 与 web 挂载同一 data/ 卷，无需跨容器 RPC：
Web 写 data/worker.wakeup，worker 休眠时每 2 秒检查一次该标志，
发现即删掉并提前结束休眠，立刻跑下一轮（仍走 Engine 全部幂等/停用逻辑）。
"""
from __future__ import annotations

import time
from pathlib import Path

WAKEUP_NAME = "worker.wakeup"


def wakeup_path(data_dir: Path) -> Path:
    return Path(data_dir) / WAKEUP_NAME


def request_wakeup(data_dir: Path) -> None:
    """写一个唤醒标志（原子替换，避免读半截）。"""
    target = wakeup_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(str(time.time()), encoding="utf-8")
    tmp.replace(target)


def wait_or_wakeup(seconds: float, data_dir: Path, tick: float = 2.0) -> bool:
    """休眠至多 seconds 秒；期间检测到唤醒标志则立即返回 True。"""
    flag = wakeup_path(data_dir)
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if flag.exists():
            try:
                flag.unlink()
            except FileNotFoundError:
                pass
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(tick, left))
