"""通用内核回归测试：证明 Engine 与任何业务系统无关。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import Config  # noqa: E402
from core.contracts import (  # noqa: E402
    AccountHandler, HandlerContext, HandlerResult, MatchResult, SkipReason, WorkItem,
)
from core.engine import Engine  # noqa: E402
from core.registry import HandlerRegistry  # noqa: E402
from core.state import StateStore  # noqa: E402
from core.webui import WebServer  # noqa: E402
from plugins.example_account import ExampleAccountHandler  # noqa: E402


class FakeSource:
    name = "fake"

    def __init__(self, items: list[WorkItem]) -> None:
        self.items = items
        self.detail_calls = 0

    def fetch(self, cfg):
        return list(self.items)

    def get_detail(self, item, cfg):
        self.detail_calls += 1
        return {"fields": {"f_system": {"value": "VPN"}, "f_user": {"value": "alice"}}}


class FakeSink:
    name = "fake"

    def __init__(self, task_ids: list[str] | None = None) -> None:
        self.task_ids = task_ids if task_ids is not None else ["t1"]
        self.calls: list[str] = []

    def approve(self, item, remark, cfg):
        self.calls.append(item.instance_id)
        return list(self.task_ids)


class FakeNotifier:
    name = "fake"

    def __init__(self) -> None:
        self.outcomes = []

    def send(self, outcome, cfg):
        self.outcomes.append(outcome)
        return True


class DemoHandler(AccountHandler):
    name = "demo"
    priority = 10

    def matches(self, ctx):
        return MatchResult.yes() if ctx.detail.get("fields", {}).get("f_system", {}).get("value") == "VPN" else MatchResult.no()

    def execute(self, ctx):
        if ctx.detail["fields"]["f_user"]["value"] == "skipme":
            raise SkipReason("测试跳过", excluded=True)
        return HandlerResult(
            action="demo_create", result="ok", message="已开通",
            username=ctx.detail["fields"]["f_user"]["value"],
        )


def make_cfg(tmp_path: Path, **overrides) -> Config:
    raw = {
        "app": {"name": "TestFlow", "dry_run": False, "auto_approve": True},
        "state": {"db_path": "data/state.sqlite3"},
        "logging": {"level": "INFO", "dir": "data/logs"},
        "web": {"username": "admin", "auth_enabled": True},
    }
    raw.update(overrides)
    return Config(raw, tmp_path / "config.yaml")


def test_full_pipeline_and_lazy_detail(tmp_path):
    source = FakeSource([WorkItem("iid-1", title="申请")])
    sink, notifier = FakeSink(), FakeNotifier()
    reg = HandlerRegistry()
    reg.register(DemoHandler())
    engine = Engine(make_cfg(tmp_path), source=source, sink=sink, notifier=notifier, registry=reg)

    r = engine.run()
    assert source.detail_calls == 1
    assert r.processed == 1 and r.approved == 1 and r.notified == 1
    assert sink.calls == ["iid-1"]
    assert engine.store.get_status("iid-1") == "done"
    assert engine.store.query_events()[0]["username"] == "alice"
    assert notifier.outcomes[0].approve_result == "ok"
    engine.close()


def test_account_done_only_retries_approval(tmp_path):
    source = FakeSource([WorkItem("iid-2")])
    sink, notifier = FakeSink(), FakeNotifier()
    reg = HandlerRegistry()
    reg.register(DemoHandler())
    engine = Engine(make_cfg(tmp_path), source=source, sink=sink, notifier=notifier, registry=reg)

    # 第一模拟「动作成功但审批暂时失败」
    source.items = [WorkItem("iid-2")]
    sink.task_ids = []
    engine.run()
    assert engine.store.get_status("iid-2") == "account_done"
    assert len(notifier.outcomes) == 1

    # 下一轮只补审批，不重做动作、不再发创建事件
    sink.task_ids = ["t1"]
    sink.calls.clear()
    r = engine.run()
    assert sink.calls == ["iid-2"]
    assert r.approved == 1
    assert engine.store.get_status("iid-2") == "done"
    assert [e["action"] for e in reversed(engine.store.query_events())] == ["demo_create", "approve_retry"]
    engine.close()


def test_skip_reason_and_on_skip_hook(tmp_path):
    calls = []

    class SkipHandler(DemoHandler):
        def on_skip(self, ctx, exc):
            calls.append((ctx.instance_id, exc.excluded))

    source = FakeSource([WorkItem("iid-3")])
    source.get_detail = lambda item, cfg: {"fields": {"f_system": {"value": "VPN"}, "f_user": {"value": "skipme"}}}
    reg = HandlerRegistry()
    reg.register(SkipHandler())
    engine = Engine(make_cfg(tmp_path), source=source, sink=FakeSink(), registry=reg)
    r = engine.run()
    assert r.skipped == 1
    assert engine.store.get_status("iid-3") == "skipped"
    assert calls == [("iid-3", True)]
    engine.close()


def test_multi_handler_merge(tmp_path):
    class Second(AccountHandler):
        name = "second"
        priority = 20

        def matches(self, ctx):
            return MatchResult.yes()

        def execute(self, ctx):
            return HandlerResult(action="second_sync", result="ok", message="同步完成")

    source = FakeSource([WorkItem("iid-4")])
    reg = HandlerRegistry()
    reg.register(DemoHandler())
    reg.register(Second())
    engine = Engine(make_cfg(tmp_path), source=source, sink=FakeSink(), registry=reg)
    r = engine.run()
    assert r.processed == 1
    assert engine.store.query_events()[0]["action"] == "demo_create+second_sync"
    engine.close()


def test_settings_override_without_touching_config(tmp_path):
    cfg = make_cfg(tmp_path)
    original_day = cfg.get("app.lookback_days")
    source = FakeSource([])
    store = StateStore(cfg.state_db(), cfg)
    store.save_settings({"app.lookback_days": 30, "logging.level": "DEBUG"})
    engine = Engine(cfg, source=source, store=store)
    engine.run()
    assert cfg.get("app.lookback_days") == 30
    assert cfg.get("logging.level") == "DEBUG"
    assert original_day is None
    assert cfg.get("app.lookback_days") == 30
    assert (tmp_path / "config.yaml").exists() is False
    engine.close()


def test_example_handler_settings_and_preview(tmp_path):
    cfg = make_cfg(tmp_path, example={"enabled": True, "system_keyword": "VPN"}, app={"dry_run": True})
    h = ExampleAccountHandler()
    assert any(s["key"] == "example.system_keyword" for s in h.settings_spec())
    ctx = HandlerContext(
        cfg=cfg, source=None, sink=None, notifier=None, store=None,
        item=WorkItem("x", originator_id="u-1"),
        detail={"fields": {"a": {"label": "相关系统", "value": "VPN,OTHER"}}},
        outcome=None, dry_run=True,
    )
    assert h.matches(ctx).matched
    hr = h.execute(ctx)
    assert hr.result == "preview"


def test_web_health():
    import threading
    from urllib.request import urlopen

    cfg = Config({"web": {"host": "127.0.0.1", "port": 0, "auth_enabled": False}}, "/tmp/cfg.yaml")
    with tempfile.TemporaryDirectory() as d:
        store = StateStore(Path(d) / "state.sqlite3", cfg)
        srv = WebServer(cfg, store).handler_class()
        from http.server import ThreadingHTTPServer
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urlopen(f"http://127.0.0.1:{httpd.server_port}/api/health") as resp:
                assert resp.status == 200
        finally:
            httpd.shutdown()
            httpd.server_close()
            store.close()


def test_web_dependency_status_and_login_guide(tmp_path):
    import json
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.request import Request, urlopen

    class FakeProbe:
        name = "fake"
        label = "测试依赖"

        def status(self, cfg):
            return {"ok": False, "state": "expired", "message": "登录态已过期",
                    "login_hint": "在此登录"}

        def start_login(self, cfg):
            return {"ok": True, "state": "pending", "user_code": "ABCD-1234",
                    "verification_url": "https://example.com/verify"}

        def login_result(self, cfg):
            return {"state": "ok", "message": "登录成功"}

    cfg = Config({"web": {"host": "127.0.0.1", "port": 0, "auth_enabled": False}}, "/tmp/cfg.yaml")
    with tempfile.TemporaryDirectory() as d:
        store = StateStore(Path(d) / "state.sqlite3", cfg)
        srv = WebServer(cfg, store, probes={"fake": FakeProbe()}).handler_class()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        try:
            with urlopen(base + "/api/dependencies") as resp:
                body = json.loads(resp.read())
                assert body["items"]["fake"]["state"] == "expired"
            req = Request(base + "/api/dependencies/fake/login", method="POST")
            with urlopen(req) as resp:
                body = json.loads(resp.read())
                assert body["user_code"] == "ABCD-1234"
            with urlopen(base + "/api/dependencies/fake/login") as resp:
                assert json.loads(resp.read())["state"] == "ok"
        finally:
            httpd.shutdown()
            httpd.server_close()
            store.close()
