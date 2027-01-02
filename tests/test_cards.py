"""A2UI 卡片通知：结构、解析、发送链路与本地去重。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.dingtalk_dws import DingTalkNotifier, DwsClient
from core.cards import CATALOG_ID, build_card, card_from_markdown
from core.contracts import Outcome
from core.state import StateStore


def _comps(card):
    return {c["id"]: c for c in card.messages[1]["updateComponents"]["components"]}


def _fact_rows(card):
    """提取事实区为 [(标签, 值)]，并校验官方键值行结构（Text 标签 + Text 值）。"""
    comps = _comps(card)
    assert comps["factsCard"]["component"] == "Card"
    assert comps["factsCard"]["child"] == "facts"
    rows = []
    for rid in comps["facts"]["children"]:
        row = comps[rid]
        assert row["component"] == "Row"
        assert row["align"] == "start" and row["gap"] == 8
        k, v = (comps[i] for i in row["children"])
        assert k["component"] == "Text" and v["component"] == "Text"
        assert "weight" not in k and v["weight"] == 1
        assert k["text"].endswith("：")
        rows.append((k["text"][:-1], v["text"]))
    return rows


def test_card_from_markdown_parses_header_and_fact_rows():
    md = (
        "**【账号开通】ok**\n\n"
        "- 申请人：张三\n"
        "- 账号：`zhangsan`\n"
        "- 工单：`OA:1`"
    )
    card = card_from_markdown("k", md, status="成功", theme="green")
    comps = _comps(card)
    assert comps["title"]["text"] == "账号开通"
    assert comps["status"] == {"id": "status", "component": "Tag",
                               "text": "成功", "theme": "green"}
    assert _fact_rows(card) == [
        ("申请人", "张三"),
        ("账号", "zhangsan"),
        ("工单", "OA:1"),
    ]
    assert card.messages[0]["createSurface"]["catalogId"] == CATALOG_ID
    assert card.delta[0]["updateDataModel"]["path"] == "/meta/finished"


def test_send_dm_creates_and_finishes_a2ui_card(monkeypatch):
    dws = DwsClient("dws")
    calls = []
    responses = [
        {"ok": True, "result": {"result": {"bizId": "biz-1"}}},
        {"success": True},
    ]

    def fake_run(args, **kw):
        calls.append(list(args))
        return responses.pop(0)

    monkeypatch.setattr(dws, "run", fake_run)
    card = build_card(key="k", title="账号开通", status="成功", theme="green",
                      lead="正文", facts=[("账号", "`zhangsan`")])
    assert dws.send_dm("4365310", card.text, idempotency_key="k1", card=card)
    assert calls[0][:2] == ["chat", "+messages-send"]
    assert "--a2ui-messages" in calls[0]
    assert "--idempotency-key" not in calls[0]
    assert calls[1][:3] == ["chat", "message", "update-a2ui-card"]
    assert calls[1][calls[1].index("--biz-id") + 1] == "biz-1"
    assert calls[1][calls[1].index("--flow-status") + 1] == "FINISH"


def test_send_dm_card_dedupes_via_notifications_ledger(monkeypatch):
    dws = DwsClient("dws")
    with tempfile.TemporaryDirectory() as td:
        store = StateStore(Path(td) / "state.sqlite3", None)
        dws.notify_store = store
        calls = []

        def fake_run(args, **kw):
            calls.append(list(args))
            if "+messages-send" in args:
                return {"ok": True, "result": {"result": {"bizId": "biz-x"}}}
            return {"success": True}

        monkeypatch.setattr(dws, "run", fake_run)
        card = build_card(key="k", title="通知", status="成功", theme="green",
                          lead="正文")
        assert dws.send_dm("u1", card.text, idempotency_key="same", card=card)
        assert dws.send_dm("u1", card.text, idempotency_key="same", card=card)
        assert len(calls) == 2
        assert store.notification_sent("card:same:u1")


def test_notifier_sends_card_payload():
    class FakeDws:
        def __init__(self):
            self.calls = []

        def send_dm(self, uid, text, *, idempotency_key="", card=None):
            self.calls.append((uid, text, idempotency_key, card))
            return True

    class Cfg(dict):
        def get(self, key, default=None):
            return dict.get(self, key, default)

    cfg = Cfg({
        "notification.enabled": True,
        "notification.on_success": True,
        "notification.user_id": "u1",
        "app.dry_run": False,
    })
    dws = FakeDws()
    o = Outcome(instance_id="OA:1", applicant="张三", username="zhangsan",
                action="账号开通", result="ok", message="已创建")
    assert DingTalkNotifier(dws).send(o, cfg) is True
    uid, _text, _key, card = dws.calls[0]
    assert uid == "u1" and card is not None
    comps = _comps(card)
    assert comps["title"]["text"] == "账号开通"
    assert comps["status"]["theme"] == "green"
    assert ("账号", "zhangsan") in _fact_rows(card)
