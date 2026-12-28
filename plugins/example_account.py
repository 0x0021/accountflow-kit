"""示例业务插件：演示如何接入自己的账号系统。

二次开发时复制本文件改名即可，只需改三处：
1. ``name`` 与 ``matches()``：判断哪些工单归本插件处理；
2. ``execute()``：调用你的外部系统客户端（通过 ``ctx.require_service('...')`` 获取），
   返回 ``HandlerResult``；不适用时抛 ``SkipReason``；
3. ``settings_spec()``：暴露需要在 Web 设置页调整的参数（可选）。

注意：插件不写状态库、不发通知、不点审批，这些由 Engine 统一收尾。
"""
from __future__ import annotations

import logging
from typing import Any

from core.contracts import (
    AccountHandler,
    HandlerContext,
    HandlerResult,
    MatchResult,
    SkipReason,
)

log = logging.getLogger(__name__)


def _field_value(detail: dict[str, Any], field_id: str, label_keyword: str = "") -> str:
    """按字段 id 或 label 关键字从详情里取表单值（兼容不同 OA 字段结构）。"""
    fields = detail.get("fields") or {}
    if field_id and field_id in fields:
        return _flatten(fields[field_id])
    if label_keyword:
        for f in fields.values():
            if isinstance(f, dict) and label_keyword in str(f.get("label") or ""):
                return _flatten(f)
    return ""


def _flatten(value: Any) -> str:
    if isinstance(value, dict):
        for k in ("value", "text", "label", "name"):
            if value.get(k) not in (None, ""):
                return _flatten(value[k])
        return ""
    if isinstance(value, list):
        return ",".join(_flatten(x) for x in value if x)
    return str(value or "")


class ExampleAccountHandler(AccountHandler):
    """演示：表单「相关系统」含目标系统时，创建/更新一个外部账号。"""

    name = "example_account"
    priority = 100

    def settings_spec(self) -> list[dict[str, Any]]:
        return [
            {"key": "example.enabled", "label": "启用示例账号插件", "type": "bool",
             "group": "示例插件"},
            {"key": "example.system_keyword", "label": "相关系统关键字", "type": "str",
             "group": "示例插件", "help": "表单「相关系统」选项含此词时才处理"},
            {"key": "example.system_field", "label": "相关系统字段 ID", "type": "str",
             "group": "示例插件", "help": "留空则按 label 关键字匹配"},
        ]

    def matches(self, ctx: HandlerContext) -> MatchResult:
        if not bool(ctx.cfg.get("example.enabled", False)):
            return MatchResult.no("示例插件未启用")
        kw = str(ctx.cfg.get("example.system_keyword", "EXAMPLE") or "")
        fid = str(ctx.cfg.get("example.system_field", "") or "")
        systems = _field_value(ctx.detail, fid, "相关系统")
        if kw and kw.upper() in systems.upper():
            return MatchResult.yes(f"相关系统含 {kw}")
        return MatchResult.no("相关系统不匹配")

    def execute(self, ctx: HandlerContext) -> HandlerResult:
        # 表单里取申请人 / 账号 / 有效期，字段 id 由使用者按实际表单填写
        applicant = _field_value(ctx.detail, "", "申请人") or ctx.item.originator_name
        username = _field_value(ctx.detail, "", "账号") or ctx.item.originator_id
        expire = _field_value(ctx.detail, "", "截止日期")
        if not username:
            raise SkipReason("未解析出账号，转人工")

        client = ctx.service("account_client")
        if client is None:
            # 未注入真实客户端时：预览模式给出预览，正式模式明确失败，绝不装着成功
            if ctx.dry_run:
                return HandlerResult(
                    action="example_create", result="preview",
                    message=f"[预览] 将创建账号 {username}（未注入 account_client）",
                    username=username,
                )
            return HandlerResult(
                action="example_create", result="failed",
                message="缺少 account_client 服务，请在 main.py 注入真实客户端",
                username=username,
            )

        if ctx.dry_run:
            return HandlerResult(
                action="example_create", result="preview",
                message=f"[预览] 将开通 {username}", username=username,
            )
        created = client.create_account(username=username, applicant=applicant, expire_date=expire)
        return HandlerResult(
            action="example_create", result="ok",
            message=f"账号 {username} 已开通", username=created,
        )

    def on_skip(self, ctx: HandlerContext, exc: SkipReason) -> None:
        """SkipReason(excluded=True) 时可在此闭环外部任务；默认空实现。"""
        if exc.excluded:
            log.info("排除规则命中，可在此同步完成外部任务: %s", ctx.instance_id)


HANDLER = ExampleAccountHandler()
