"""回收容器 PID 1 收养的孤儿进程，避免僵尸堆积撑爆 pids 上限。

某些 CLI（如 dws）每次执行会派生短命子进程并在退出时未 wait，这些子进程会被
容器 PID 1（本程序）收养。PID 1 不 reap 收养的子进程时，僵尸持续累积，最终
触发 ``pthread_create failed: Resource temporarily unavailable``，导致后续 CLI
调用全部失败。

本模块启动一个后台线程持续 waitpid(-1, WNOHANG)，并把回收到的退出状态按 pid
暂存，供 subprocess.Popen 在自身 waitpid 被抢先时补回 returncode（避免把成功
的命令误判为失败）。
"""
from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict

log = logging.getLogger(__name__)


class OrphanReaper:
    MAX_CACHED = 256
    INTERVAL = 1.0

    def __init__(self, interval: float = INTERVAL) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._reaped: OrderedDict[int, int] = OrderedDict()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="orphan-reaper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.reap()

    def reap(self) -> int:
        """回收所有已退出的子进程，返回本次回收数。"""
        count = 0
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            except OSError as exc:
                log.debug("reap waitpid 异常: %s", exc)
                break
            if pid <= 0:
                break
            count += 1
            with self._lock:
                self._reaped[pid] = status
                while len(self._reaped) > self.MAX_CACHED:
                    self._reaped.popitem(last=False)
        return count

    def take(self, pid: int) -> int | None:
        """取出被本 reaper 抢先回收的子进程退出码；未被抢先返回 None。"""
        with self._lock:
            status = self._reaped.pop(pid, None)
        if status is None:
            return None
        return os.waitstatus_to_exitcode(status)


ORPHAN_REAPER = OrphanReaper()
