"""外部依赖登录态探测与设备流登录引导的回归测试。

控制台横幅、概览页常驻面板、设置抽屉都靠 DwsAuthProbe.status() 返回的
state 决定（ok / refreshing / expired / missing / error）。契约漂移会让页面
误报「正常」或误显示「已过期」，所以逐个分支钉死。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.dingtalk_dws import DwsAuthProbe, DwsError
from core import webui_assets as W

CFG = {"adapter.dws_bin": "/opt/dws"}


class FakeClient:
    def __init__(self, payload=None, exc=None):
        self.payload = payload
        self.exc = exc
        self.calls: list[list[str]] = []

    def run(self, args, **kwargs):
        self.calls.append(args)
        if self.exc:
            raise self.exc
        return self.payload


def patch_probe(monkeypatch, payload=None, exc=None):
    client = FakeClient(payload=payload, exc=exc)
    monkeypatch.setattr(DwsAuthProbe, "_client", lambda self, cfg: client)
    return client


def test_probe_uses_configured_binary(monkeypatch):
    """dws 不在 PATH，路径必须来自 adapter.dws_bin。"""
    client = patch_probe(monkeypatch, payload={"data": {"token_valid": True}})
    DwsAuthProbe(binary="dws").status(CFG)
    assert client.calls == [["auth", "status"]]


def test_status_ok(monkeypatch):
    """token 有效 → state=ok，带账号/组织/到期时间。"""
    patch_probe(monkeypatch, payload={"data": {
        "token_valid": True, "authenticated": True,
        "user_name": "测试用户", "corp_name": "测试公司",
        "expires_at": "2026-12-28T12:36:58+08:00",
    }})
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is True
    assert r["state"] == "ok"
    assert r["message"] == "登录态正常"
    assert r["user"] == "测试用户"
    assert r["org"] == "测试公司"
    assert r["expires_at"] == "2026-12-28T12:36:58+08:00"
    # 引导文案始终带着，未登录时用户才知道下一步做什么
    assert r["login_hint"]


def test_status_refreshing(monkeypatch):
    """access token 失效但 refresh token 还在 → 待续期，不算过期。"""
    patch_probe(monkeypatch, payload={"data": {
        "token_valid": False, "authenticated": True, "refresh_token_valid": True,
    }})
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is True
    assert r["state"] == "refreshing"
    assert r["message"] == "访问令牌待自动续期"


def test_status_expired(monkeypatch):
    """彻底失效 → expired，前端横幅提示重新授权。"""
    patch_probe(monkeypatch, payload={"data": {
        "token_valid": False, "authenticated": False, "refresh_token_valid": False,
    }})
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is False
    assert r["state"] == "expired"
    assert "重新登录" in r["message"]


def test_status_missing_when_dws_absent(monkeypatch):
    """容器里找不到 dws → missing，而不是抛异常。"""
    patch_probe(monkeypatch, exc=DwsError("找不到 dws 可执行文件: /opt/dws"))
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is False
    assert r["state"] == "missing"
    assert "登录" in r["message"]


def test_status_error_on_other_exception(monkeypatch):
    patch_probe(monkeypatch, exc=DwsError("接口返回 500"))
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is False
    assert r["state"] == "error"
    assert "500" in r["message"]


def test_status_error_on_garbage_payload(monkeypatch):
    """返回不是 dict → error，不能当成正常。"""
    patch_probe(monkeypatch, payload="not-a-dict")
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is False
    assert r["state"] == "error"


def test_status_error_on_unknown_structure(monkeypatch):
    """结构变了（dict 但无任何已知字段）→ error，不是「已过期」。"""
    patch_probe(monkeypatch, payload={"data": {"something_new": 1}})
    r = DwsAuthProbe().status(CFG)
    assert r["ok"] is False
    assert r["state"] == "error"


def test_status_tolerates_flat_payload(monkeypatch):
    """部分版本把字段平铺在顶层，不能只认 data。"""
    patch_probe(monkeypatch, payload={
        "token_valid": True, "authenticated": True, "user_name": "平铺用户",
    })
    r = DwsAuthProbe().status(CFG)
    assert r["state"] == "ok"
    assert r["user"] == "平铺用户"


def test_start_login_returns_pending(monkeypatch):
    """发起设备流登录 → 先进入 pending，等 dws 回填设备码。"""
    class FakePopen:
        def __init__(self, args, **kwargs):
            self.args = args
            self.stdout = None

        def poll(self):
            return None

        def terminate(self):
            pass

    import adapters.dingtalk_dws as mod
    monkeypatch.setattr(mod.subprocess, "Popen", FakePopen)
    # 起真线程去 pump 一个假进程会抛线程异常，直接掐掉
    monkeypatch.setattr(DwsAuthProbe, "_watch", lambda self, proc: None)
    r = DwsAuthProbe().start_login(CFG)
    assert r["ok"] is True
    assert r["state"] == "pending"
    assert r["user_code"] == ""
    assert r["verification_url"] == ""


def test_start_login_reports_failure(monkeypatch):
    """Popen 失败（dws 不在容器里）→ ok=False，页面提示而不是静默。"""
    import adapters.dingtalk_dws as mod

    def boom(*a, **k):
        raise FileNotFoundError("no dws")

    monkeypatch.setattr(mod.subprocess, "Popen", boom)
    r = DwsAuthProbe().start_login(CFG)
    assert r["ok"] is False
    assert r["state"] == "failed"


def test_login_result_is_idle_before_start():
    assert DwsAuthProbe().login_result(CFG)["state"] == "idle"


# ---------- Web 控制台：依赖状态可见性 ----------

def _script() -> str:
    m = re.search(r"<script>(.*)</script>", W.APP_HTML, re.DOTALL)
    assert m, "APP_HTML 里应有内联脚本"
    return m.group(1)


def test_console_exposes_dependency_panel():
    """概览页不留常驻大面板：顶栏按钮 + 异常横幅 + 登录抽屉。"""
    assert 'id="btnDeps"' in W.APP_HTML
    assert 'id="depDrawer"' in W.APP_HTML
    assert 'id="depsBody"' in W.APP_HTML
    assert 'id="depsBodyPage"' not in W.APP_HTML
    assert "外部依赖登录态" in W.APP_HTML


def test_console_exposes_banner():
    """过期时要有置顶横幅与「立即登录」入口。"""
    assert 'id="depBanner"' in W.APP_HTML
    assert 'id="btnDepLogin"' in W.APP_HTML
    assert 'id="btnDepMore"' in W.APP_HTML


def test_console_panels_share_one_renderer():
    """抽屉/设置两处共用 renderDepsInto，概览页不留常驻面板。"""
    js = _script()
    assert "function renderDepsInto(" in js
    assert "renderDepsInto($('depsBody'))" in js
    assert "renderDepsInto($('depsBodyPage'))" not in js
    assert "renderDepsInto($('setDepsBody'))" in js


def test_console_login_session_syncs_all_panels():
    """设备码要同时出现在所有面板，不能只显示第一处。"""
    js = _script()
    assert "class=\"login-box\" data-dep=" in js
    assert "querySelectorAll('.login-box[data-dep=" in js
    assert "loginBox_" not in js


def test_console_banner_shows_on_bad_state_only():
    """横幅只在过期/缺失/异常时出现，正常时不打扰。"""
    js = _script()
    assert "dep-banner show" in js
    assert "bn.classList.remove('show')" in js


def test_console_probe_wired():
    """main.py --web 必须注入依赖探测，否则面板永远空白。"""
    root = Path(__file__).resolve().parents[1]
    main_py = (root / "main.py").read_text(encoding="utf-8")
    assert "DEPENDENCY_PROBES" in main_py
    assert "probes=probes" in main_py


def test_web_api_exposes_dependencies():
    """后端路由：GET /api/dependencies 与登录引导接口。"""
    root = Path(__file__).resolve().parents[1]
    webui = (root / "core" / "webui.py").read_text(encoding="utf-8")
    assert '"/api/dependencies"' in webui
    assert "/api/dependencies/" in webui
    assert "start_login" in webui
    assert "login_result" in webui
