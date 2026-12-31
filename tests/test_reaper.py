"""孤儿进程回收器与 CLI 退出码补回的回归测试。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters import dingtalk_dws
from core.reaper import OrphanReaper


def test_reap_without_children_is_noop():
    assert OrphanReaper().reap() >= 0


def test_take_restores_exit_code():
    r = OrphanReaper()
    r._reaped[4242] = 0
    assert r.take(4242) == 0
    assert r.take(4242) is None

    r._reaped[4243] = 2 << 8
    assert r.take(4243) == 2


def test_dws_run_recovers_when_reaper_wins_waitpid(monkeypatch):
    """回收线程抢先 waitpid 后，CLI 成功/失败都必须按真实退出码判定。"""
    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.pid = 999
            self.returncode = None

        def communicate(self, timeout=None):
            return '{"ok": true}', ""

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(dingtalk_dws.ORPHAN_REAPER, "take", lambda pid: 0)
    assert dingtalk_dws.DwsClient("dws").run(["auth", "status"]) == {"ok": True}

    monkeypatch.setattr(dingtalk_dws.ORPHAN_REAPER, "take", lambda pid: 2)
    try:
        dingtalk_dws.DwsClient("dws").run(["auth", "status"])
    except dingtalk_dws.DwsError as exc:
        assert "exit=2" in str(exc)
    else:
        raise AssertionError("非零退出码必须抛 DwsError")
