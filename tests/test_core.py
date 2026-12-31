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
    AccountHandler, HandlerContext, HandlerResult, MatchResult, Outcome, SkipReason,
    WorkItem,
)
from core.engine import Engine, _should_notify_failure  # noqa: E402
from core.registry import HandlerRegistry  # noqa: E402
from core.state import RETRY_BACKOFF_MINUTES, StateStore  # noqa: E402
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


class FailHandler(AccountHandler):
    """模拟「重名冲突」这类必须人工核实的失败。"""

    name = "fail"
    priority = 10
    calls = 0

    def matches(self, ctx):
        return MatchResult.yes()

    def execute(self, ctx):
        type(self).calls += 1
        return HandlerResult(
            action="demo_create", result="failed", message="重名冲突，需人工核实",
        )


def make_fail_engine(tmp_path, **overrides):
    """构造一个「永远失败」的引擎，返回 (engine, source, sink, notifier, handler)。"""
    source = FakeSource([WorkItem("iid-fail")])
    sink, notifier = FakeSink(), FakeNotifier()
    reg = HandlerRegistry()
    handler = FailHandler()
    FailHandler.calls = 0
    reg.register(handler)
    engine = Engine(make_cfg(tmp_path, **overrides), source=source, sink=sink,
                    notifier=notifier, registry=reg)
    return engine, source, sink, notifier, handler


def expire_backoff(engine, instance_id="iid-fail"):
    """把退避时间改到过去，模拟退避已到期。"""
    engine.store.conn.execute(
        "UPDATE processed SET next_retry_at='2000-01-01 00:00:00' WHERE instance_id=?",
        (instance_id,),
    )
    engine.store.conn.commit()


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


# ---------- 失败退避（failed 不是终态，但不能每轮无脑重跑） ----------

def test_failed_backoff_skips_pipeline_until_due(tmp_path):
    """失败后未到退避时间：整条链路不再重跑，也不重复发通知。"""
    engine, _source, _sink, notifier, handler = make_fail_engine(tmp_path)

    r1 = engine.run()
    assert r1.failed == 1
    assert handler.calls == 1
    assert engine.store.get_status("iid-fail") == "failed"
    assert engine.store.get_retry_count("iid-fail") == 1
    assert engine.store.retry_due("iid-fail") is False
    assert len(notifier.outcomes) == 1

    # 退避期内再跑一轮：插件不再被调用，通知也不再发
    r2 = engine.run()
    assert r2.skipped == 1 and r2.failed == 0
    assert handler.calls == 1
    assert len(notifier.outcomes) == 1
    engine.close()


def test_failed_backoff_expires_and_retries(tmp_path):
    """退避到期后自动重试，失败次数累加，退避档位变长。"""
    engine, _source, _sink, _notifier, handler = make_fail_engine(tmp_path)
    engine.run()
    first_due = engine.store.conn.execute(
        "SELECT next_retry_at FROM processed WHERE instance_id=?", ("iid-fail",)
    ).fetchone()[0]

    expire_backoff(engine)
    r = engine.run()
    assert r.failed == 1
    assert handler.calls == 2
    assert engine.store.get_retry_count("iid-fail") == 2
    second_due = engine.store.conn.execute(
        "SELECT next_retry_at FROM processed WHERE instance_id=?", ("iid-fail",)
    ).fetchone()[0]
    assert second_due > first_due  # 第 2 次失败排到更晚（2 分钟 → 5 分钟）
    engine.close()


def test_failed_item_is_not_auto_approved(tmp_path):
    """动作失败不自动同意审批：否则「审批通过但账号没建」等于静默丢单。"""
    engine, _source, sink, _notifier, _handler = make_fail_engine(tmp_path)
    engine.run()
    assert sink.calls == []
    assert engine.store.get_status("iid-fail") == "failed"
    engine.close()


def test_duplicate_failed_events_are_deduped(tmp_path):
    """同一句失败文案重复重试，控制台只留首条事件。"""
    engine, _source, _sink, _notifier, _handler = make_fail_engine(tmp_path)
    engine.run()
    expire_backoff(engine)
    engine.run()
    expire_backoff(engine)
    engine.run()

    failed_events = [e for e in engine.store.query_events() if e["result"] == "failed"]
    assert len(failed_events) == 1
    assert engine.store.get_retry_count("iid-fail") == 3
    engine.close()


def test_failure_notification_throttle():
    """失败告警：第 1 次必发，之后每 6 次再发一次。"""
    o = Outcome(instance_id="x", result="failed")
    assert _should_notify_failure(o, 1) is True
    for attempt in range(2, 6):
        assert _should_notify_failure(o, attempt) is False
    assert _should_notify_failure(o, 6) is True
    assert _should_notify_failure(o, 12) is True
    # 非失败结果照常发
    assert _should_notify_failure(Outcome(instance_id="x", result="ok"), 3) is True


def test_failed_retry_notification_is_throttled(tmp_path):
    """退避重试期间不重复刷通知（第 2 次失败不发）。"""
    engine, _source, _sink, notifier, _handler = make_fail_engine(tmp_path)
    engine.run()
    assert len(notifier.outcomes) == 1
    expire_backoff(engine)
    engine.run()
    assert len(notifier.outcomes) == 1
    engine.close()


def test_terminal_state_resets_retry_count(tmp_path):
    """落终态清零重试计数，下次真失败从头退避。"""
    engine, _source, _sink, _notifier, _handler = make_fail_engine(tmp_path)
    engine.run()
    assert engine.store.get_retry_count("iid-fail") == 1
    engine.store.mark("iid-fail", "done", "已人工处理")
    assert engine.store.get_retry_count("iid-fail") == 0
    assert engine.store.conn.execute(
        "SELECT next_retry_at FROM processed WHERE instance_id=?", ("iid-fail",)
    ).fetchone()[0] == ""
    engine.close()


def test_backoff_levels_are_ordered():
    assert RETRY_BACKOFF_MINUTES[0] < RETRY_BACKOFF_MINUTES[-1]
    assert RETRY_BACKOFF_MINUTES[-1] == 240


def test_old_database_gets_backoff_columns(tmp_path):
    """老库（无退避列）升级后自动补列，不丢历史。"""
    import sqlite3

    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE processed (
            instance_id TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO processed VALUES('old-1','done','x','2026-01-01 00:00:00','2026-01-01 00:00:00')"
    )
    conn.commit()
    conn.close()

    store = StateStore(db)
    cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(processed)").fetchall()}
    assert {"retry_count", "next_retry_at"} <= cols
    assert store.get_status("old-1") == "done"
    assert store.get_retry_count("old-1") == 0
    store.close()


def test_merge_results_transient_not_in_detail(tmp_path):
    """transient 供插件向通知层传递初始密码等敏感值，绝不进入落库的 detail。"""
    from core.engine import RunResult

    engine = Engine.__new__(Engine)  # _merge_results 不依赖实例状态
    outcome = Outcome(instance_id="iid-transient")
    hr = HandlerResult(
        action="demo_create", result="ok", message="已开通",
        detail={"user": "alice"},
        transient={"initial_password": "S3cret!"},
    )
    engine._merge_results(outcome, [hr], RunResult())
    assert outcome.detail == {"user": "alice"}
    assert outcome.transient["initial_password"] == "S3cret!"


def test_merge_results_keeps_per_plugin_result_when_none_applied():
    """无写号动作的多插件结果：整单 waiting，但每个插件的真实 result/message 仍可还原。"""
    from core.engine import RunResult

    engine = Engine.__new__(Engine)
    outcome = Outcome(instance_id="iid-mixed")
    hrs = [
        HandlerResult(action="acct_skip", result="skipped", message="无账号"),
        HandlerResult(action="acct_wait", result="waiting", message="等待条件满足"),
    ]
    engine._merge_results(outcome, hrs, RunResult())
    assert outcome.result == "waiting"
    assert outcome.action == "acct_skip+acct_wait"
    assert outcome.detail["plugin_results"] == {
        "acct_skip": "skipped", "acct_wait": "waiting",
    }
    assert outcome.detail["plugin_messages"] == {
        "acct_skip": "无账号", "acct_wait": "等待条件满足",
    }


def test_watch_items_and_manual_dismiss(tmp_path):
    """需要关注过滤已终结工单的过时中间态，人工闭环只改视图表、可恢复。"""
    store = StateStore(tmp_path / "state.sqlite3")
    rows = [
        ("2026-12-29 09:11:23", "T-100", "张三", "acct_wait_org", "waiting"),
        ("2026-12-29 09:15:51", "T-100", "张三", "acct_create", "ok"),
        ("2026-12-29 10:00:00", "T-200", "李四", "acct_ambiguous", "failed"),
        ("2026-12-29 08:00:00", "T-300", "王五", "acct_wait_org", "waiting"),
    ]
    for ts, iid, name, action, result in rows:
        store.conn.execute(
            "INSERT INTO events (ts,instance_id,applicant,action,result) VALUES (?,?,?,?,?)",
            (ts, iid, name, action, result),
        )
    store.conn.execute(
        "INSERT INTO processed (instance_id,status,created_at,updated_at) VALUES (?,?,?,?)",
        ("T-300", "done", rows[0][0], rows[0][0]),
    )
    store.conn.commit()

    items = store.watch_items()
    assert [(i["instance_id"], i["action"]) for i in items] == [("T-200", "acct_ambiguous")]
    key = items[0]["watch_key"]
    assert key == "T-200|acct"

    assert store.dismiss_watch(key, "李四 · 已人工核实")
    assert not store.dismiss_watch("")
    assert store.watch_items() == []
    closed = store.dismissed_watch()
    assert len(closed) == 1 and closed[0]["key"] == key
    # 业务账本不被闭环动作改写
    assert store.get_status("T-300") == "done"
    store.restore_watch(key)
    assert len(store.watch_items()) == 1 and store.dismissed_watch() == []
    store.close()


def test_processed_stats_excludes_dismissed_and_stale_failed(tmp_path):
    """待人工 failed 动态排除已闭环和退避到期后长期无活动的条目。"""
    from datetime import timedelta

    from core.timeutil import now_local

    store = StateStore(tmp_path / "state.sqlite3")
    now = now_local()
    fmt = "%Y-%m-%d %H:%M:%S"
    store.mark_failed("T-100", "活跃", attempt=1)
    store.mark_failed("T-200", "已闭环", attempt=2)
    store.dismiss_watch("T-200|acct", "已处理")
    store.mark_failed("T-300", "退避到期过久", attempt=3)
    store.mark_failed("T-400", "总龄超 7 天", attempt=1)
    store.conn.execute(
        "UPDATE processed SET updated_at=?, next_retry_at=? WHERE instance_id=?",
        ((now - timedelta(hours=30)).strftime(fmt),
         (now - timedelta(hours=26)).strftime(fmt), "T-300"),
    )
    store.conn.execute(
        "UPDATE processed SET updated_at=?, next_retry_at=? WHERE instance_id=?",
        ((now - timedelta(days=10)).strftime(fmt),
         (now + timedelta(hours=1)).strftime(fmt), "T-400"),
    )
    store.conn.commit()

    assert store.processed_stats() == {"failed": 1}
    assert store.get_status("T-200") == "failed"  # 视图过滤不动账本
    store.close()


def test_query_events_masks_secret_detail(tmp_path):
    """事件查询视图不回显初始密码等凭据，库内审计原文保留。"""
    import json

    from core.state import StateStore

    store = StateStore(tmp_path / "state.sqlite3")
    detail = json.dumps({"employee": "张三", "initial_password": "Abc12345"}, ensure_ascii=False)
    store.record_event("account_create", "ok", instance_id="I-1",
                       applicant="张三", message="已创建", detail=detail)
    out = store.query_events()
    assert out and "Abc12345" not in (out[0]["detail"] or "")
    assert json.loads(out[0]["detail"])["initial_password"] == "***"
    raw = store.conn.execute(
        "SELECT detail FROM events WHERE instance_id='I-1'"
    ).fetchone()[0]
    assert "Abc12345" in raw
    store.close()


def test_query_events_waiting_filter_skips_settled_waiting(tmp_path):
    """「结果=等待中」只留当前真在等的：已终结（后续事件/账本/队列）的不再命中。"""
    from core.state import StateStore

    store = StateStore(tmp_path / "state.sqlite3")
    rows = [
        ("2026-12-29 09:11:23", "TODO:100", "甲", "ad_wait_org", "waiting"),
        ("2026-12-29 09:15:51", "TODO:100", "甲", "ad_create", "ok"),
        ("2026-12-21 09:30:00", "TODO:200", "乙", "ad_wait_org", "waiting"),
        ("2026-12-21 09:30:00", "TODO:300", "丙", "ad_wait_org", "waiting"),
        ("2026-12-21 19:00:00", "TODO:400", "丁", "ad_conflict", "failed"),
        ("2026-12-22 09:30:00", "TODO:400", "丁", "ad_wait_org", "waiting"),
    ]
    for ts, iid, name, action, result in rows:
        store.conn.execute(
            "INSERT INTO events (ts,instance_id,applicant,action,result) VALUES (?,?,?,?,?)",
            (ts, iid, name, action, result),
        )
    store.conn.execute(
        "INSERT INTO processed (instance_id,status,created_at,updated_at) VALUES (?,?,?,?)",
        ("TODO:200", "done", rows[2][0], rows[2][0]),
    )
    store.enqueue_delay("TODO:300", task_type="onboard", employee="丙")
    store.conn.execute("UPDATE delay_queue SET status='done' WHERE task_id='TODO:300'")
    store.enqueue_delay("TODO:400", task_type="onboard", employee="丁")
    store.conn.commit()

    waiting = store.query_events(result="waiting")
    assert {r["instance_id"] for r in waiting} == {"TODO:400"}
    # 未筛选时历史 waiting 步骤仍保留在时间线里
    all_rows = store.query_events()
    assert {r["instance_id"] for r in all_rows if r["result"] == "waiting"} == {
        "TODO:100", "TODO:200", "TODO:300", "TODO:400",
    }
    store.close()
