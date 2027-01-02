"""钉钉 A2UI 通知卡片构建。

所有主动推送统一走卡片：标题 + 状态标签 + 导语 Markdown + 事实面板 + 补充说明。
排布遵循钉钉 AI 卡片 Detail 模式的键值行约定：标题行 `Row(Text weight=1 + Tag)`；
事实行 `Row(align=start, gap=8)`，标签用不带 weight 的次要色 `Text`（带冒号），
值用 `Text(weight=1)` 占满剩余宽度——标签自然宽度、值紧随其后并自动换行。
事实区放在一块浅色圆角 `Card` 面板里，与导语/补充说明形成层次。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

CATALOG_ID = "https://dingtalk.com/card/a2ui/catalogs/public/catalog.json"

# 结果 → (标签文案, Tag 主题)
RESULT_BADGE: dict[str, tuple[str, str]] = {
    "ok": ("成功", "green"),
    "preview": ("预览", "blue"),
    "failed": ("需处理", "red"),
    "waiting": ("等待中", "orange"),
    "skipped": ("跳过", "gray"),
    "fail": ("失败", "red"),
    "skip": ("跳过", "gray"),
}

FAILURE_NOTE = "已转人工处理，请核查后手动操作"


def badge(result: str) -> tuple[str, str]:
    """结果口径 → 卡片右上角状态标签（文案, 主题）。"""
    return RESULT_BADGE.get(str(result or ""), (str(result or "通知"), "blue"))


@dataclass
class Card:
    """一张可发送的 A2UI 卡片。

    messages: 创建时的完整 A2UI 消息数组（createSurface + updateComponents）
    delta:    FINISH 时提交的非空状态更新（仅更新 /meta/finished）
    summary:  客户端无法渲染卡片时的降级短文案
    text:     与原 Markdown 通知等价的可读正文，用于日志/回归断言
    """
    surface_id: str
    title: str
    summary: str
    messages: list[dict[str, Any]]
    delta: list[dict[str, Any]]
    artifact_id: str = "lead"
    text: str = ""


def _plain_value(text: str) -> str:
    """去掉行内代码/强调的外壳，供纯 Text 组件展示（Text 不解析 Markdown）。"""
    s = str(text or "").strip()
    if len(s) > 2 and s.startswith("`") and s.endswith("`"):
        s = s[1:-1]
    elif len(s) > 4 and s.startswith("**") and s.endswith("**"):
        s = s[2:-2]
    return re.sub(r"`([^`]*)`", r"\1", s).strip()


def build_card(
    *,
    key: str,
    title: str,
    status: str = "",
    theme: str = "",
    lead: str = "",
    facts: list[tuple[str, str]] | None = None,
    notes: str = "",
    footer: str = "",
    summary: str = "",
    fallback_text: str = "",
) -> Card:
    """构建静态 A2UI 卡片（标题/状态/导语/事实面板/说明/页脚）。

    facts 的每个元素是 (标签, 值)；值可带反引号/加粗（来自 Markdown 模板），
    渲染为纯 Text 时去掉外壳。
    """
    surface_id = "vpn-card-" + uuid.uuid4().hex[:16]
    comps: list[dict[str, Any]] = []
    root_children: list[str] = []

    header_children = ["title"] + (["status"] if status else [])
    comps.append({
        "id": "header", "component": "Row", "align": "center",
        "gap": 8, "children": header_children,
    })
    comps.append({
        "id": "title", "component": "Text", "text": title or "通知",
        "bold": True, "weight": 1,
    })
    if status:
        comps.append({
            "id": "status", "component": "Tag", "text": status,
            "theme": theme or "blue",
        })
    root_children.append("header")

    if lead:
        comps.append({"id": "lead", "component": "Markdown", "content": lead})
        root_children.append("lead")

    clean_facts: list[tuple[str, str]] = [
        (str(k or "").strip(), str(v or "").strip())
        for k, v in (facts or [])
        if str(v or "").strip()
    ]
    if clean_facts:
        fact_ids: list[str] = []
        for i, (label, value) in enumerate(clean_facts):
            rid = f"row{i}"
            kid = f"k{i}"
            vid = f"v{i}"
            fact_ids.append(rid)
            shown = _plain_value(value)
            if label:
                label_text = label if label.endswith(("：", ":")) else f"{label}："
                comps.append({
                    "id": rid, "component": "Row", "gap": 8, "align": "start",
                    "children": [kid, vid],
                })
                comps.append({
                    "id": kid, "component": "Text", "text": label_text,
                    "colorToken": "common_level2_base_color",
                })
                comps.append({
                    "id": vid, "component": "Text", "text": shown,
                    "colorToken": "common_level1_base_color",
                    "weight": 1, "maxLine": 10,
                })
            else:
                comps.append({
                    "id": rid, "component": "Row", "gap": 8, "align": "start",
                    "children": [vid],
                })
                comps.append({
                    "id": vid, "component": "Text", "text": shown,
                    "colorToken": "common_level1_base_color",
                    "weight": 1, "maxLine": 10,
                })
        comps.append({
            "id": "facts", "component": "Column", "gap": 8, "children": fact_ids,
        })
        comps.append({
            "id": "factsCard", "component": "Card", "padding": 12,
            "cornerRadius": 8, "borderWidth": 0.5,
            "backgroundColorToken": "common_fg_z1_color",
            "borderColorToken": "common_line_hard_color",
            "child": "facts",
        })
        root_children.append("factsCard")

    if notes:
        comps.append({"id": "notes", "component": "Markdown", "content": notes})
        root_children.append("notes")

    if footer:
        comps.append({
            "id": "footer", "component": "Text", "text": footer,
            "variant": "caption", "colorToken": "common_level3_base_color",
        })
        root_children.append("footer")

    comps.append({
        "id": "root", "component": "Column", "gap": 8, "children": root_children,
    })

    messages: list[dict[str, Any]] = [
        {
            "version": "v1.0",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": CATALOG_ID,
                "dataModel": {"meta": {"finished": False}},
            },
        },
        {
            "version": "v1.0",
            "updateComponents": {
                "surfaceId": surface_id,
                "components": comps,
            },
        },
    ]
    delta: list[dict[str, Any]] = [{
        "version": "v1.0",
        "updateDataModel": {
            "surfaceId": surface_id,
            "path": "/meta/finished",
            "value": True,
        },
    }]

    artifact_id = "lead" if lead else ("facts" if clean_facts else (
        "notes" if notes else "root"))
    if not summary:
        summary = "：".join(p for p in (title, status) if p) or "通知"
    if not fallback_text:
        parts: list[str] = [title]
        if lead:
            parts.append(lead)
        for label, value in clean_facts:
            parts.append(f"- {label}：{value}" if label else f"- {value}")
        if notes:
            parts.append(notes)
        fallback_text = "\n".join(p for p in parts if p)

    return Card(
        surface_id=surface_id,
        title=title,
        summary=summary,
        messages=messages,
        delta=delta,
        artifact_id=artifact_id,
        text=fallback_text,
    )


def _split_bullet(body: str) -> tuple[str, str] | None:
    """把「标签：值」拆成键值对；不像键值对返回 None。"""
    for sep in ("：", ": "):
        if sep in body:
            label, value = body.split(sep, 1)
            label = label.strip().strip("*` ").strip()
            value = value.strip()
            if label and value:
                return label, value
    return None


def card_from_markdown(
    key: str,
    markdown: str,
    *,
    title: str = "",
    status: str = "",
    theme: str = "",
    footer: str = "",
    summary: str = "",
) -> Card:
    """把现有 Markdown 通知正文转成卡片结构。

    兼容 Web 可配置模板：首行 `**标题**` 抽为卡片标题；`- 标签：值` 抽为
    对齐的事实行；其余段落作为导语/补充说明保留 Markdown 原样。
    这样所有现有通知文案（含自定义模板）无需改写即可卡片化。
    """
    raw_lines = str(markdown or "").splitlines()
    parsed_title = title
    idx = 0
    while idx < len(raw_lines) and not raw_lines[idx].strip():
        idx += 1
    if idx < len(raw_lines):
        first = raw_lines[idx].strip()
        if first.startswith("**") and first.endswith("**") and len(first) > 4:
            inner = first[2:-2].strip()
            if inner.startswith("【") and "】" in inner:
                inner = inner[1:inner.index("】")].strip()
            if inner:
                parsed_title = inner
            idx += 1

    lead_lines: list[str] = []
    facts: list[tuple[str, str]] = []
    note_lines: list[str] = []
    seen_fact = False
    for raw in raw_lines[idx:]:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("- "):
            kv = _split_bullet(line[2:].strip())
            if kv:
                facts.append(kv)
                seen_fact = True
                continue
        if seen_fact:
            note_lines.append(line)
        else:
            lead_lines.append(line)

    return build_card(
        key=key,
        title=parsed_title or title or "通知",
        status=status,
        theme=theme,
        lead="\n".join(lead_lines),
        facts=facts,
        notes="\n\n".join(note_lines),
        footer=footer,
        summary=summary,
        fallback_text=str(markdown or ""),
    )
