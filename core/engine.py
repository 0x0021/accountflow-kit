"""通用编排器：拉待办 → 状态过滤 → 路由匹配 → 执行插件 → 审批 → 落账/通知。

Engine 不含任何业务系统知识：不认识钉钉、AnyLink、AD、CRM，也不认识表单字段 id。
三类外部能力全部通过构造函数注入：

    Engine(cfg, source=..., sink=..., notifier=..., registry=..., services={...})

幂等状态机
----------
account_done  动作已写成功、审批待补；下轮只补审批，绝不重做动作/重发凭据
done          全流程完成
skipped       判定不适用（终态）
waiting       前置条件未满足，已入插件的延迟队列，由 tick() 接管
failed        动作失败，下轮重试
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .config import Config, apply_settings, build_settings_spec, default_settings
from .contracts import (
    AccountHandler,
    ApprovalSink,
    HandlerContext,
    HandlerResult,
    Notifier,
    Outcome,
    SkipReason,
    WorkItem,
    WorkSource,
)
from .registry import HandlerRegistry
from .state import StateStore

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    fetched: int = 0
    processed: int = 0
    skipped: int = 0
    failed: int = 0
    approved: int = 0
    notified: int = 0
    actions: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"待办 {self.fetched} | 处理 {self.processed} | 跳过 {self.skipped} | "
                f"失败 {self.failed} | 审批 {self.approved} | 通知 {self.notified}")


class Engine:
    def __init__(
        self,
        cfg: Config,
        *,
        source: WorkSource,
        sink: ApprovalSink | None = None,
        notifier: Notifier | None = None,
        registry: HandlerRegistry | None = None,
        services: dict[str, Any] | None = None,
        store: StateStore | None = None,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.sink = sink or _NullSink()
        self.notifier = notifier or _NullNotifier()
        self.store = store or StateStore(cfg.state_db(), cfg)
        self.registry = registry or HandlerRegistry()
        self.services: dict[str, Any] = dict(services or {})
        self.settings_spec = build_settings_spec(
            [s for h in self.registry.handlers(include_disabled=True) for s in h.settings_spec()]
        )
        self._base_settings = default_settings(cfg, self.settings_spec)
        log.info("已启用插件: %s | 数据源: %s | 审批出口: %s | 通知: %s",
                 ", ".join(self.registry.names()) or "(无)",
                 source.name, self.sink.name, self.notifier.name)

    # ---------- 主流水线 ----------
    def run(self) -> RunResult:
        result = RunResult()
        # 1) 运行期设置覆盖内存配置（settings 为空时回滚到启动快照）
        try:
            saved = self.store.get_settings()
            apply_settings(self.cfg, saved or self._base_settings)
            logging.getLogger().setLevel(
                getattr(logging, str(self.cfg.get("logging.level", "INFO")).upper(), logging.INFO)
            )
            if saved:
                log.info("已应用 %d 项运行期设置", len(saved))
        except Exception as exc:  # noqa: BLE001
            log.warning("读取运行期设置失败，沿用当前配置: %s", exc)

        dry_run = bool(self.cfg.dry_run)

        # 2) 插件预检：任一失败则中止本轮（防止依赖不全时批量误操作）
        try:
            for handler in self.registry.handlers():
                handler.prepare(self.cfg, self.services)
        except Exception as exc:  # noqa: BLE001
            log.error("插件预检失败，中止本轮: %s", exc)
            return result

        # 3) 插件延迟队列巡检（不占用本轮待办名额）
        for handler in self.registry.handlers():
            try:
                for hr in handler.tick(self.cfg, self.services) or []:
                    self._emit_tick(hr, result)
            except Exception:
                log.exception("插件 %s 延迟队列巡检失败", handler.name)

        # 4) 拉待办 + 逐单处理
        try:
            items = self.source.fetch(self.cfg) or []
        except Exception:
            log.exception("拉取待办失败，本轮中止")
            return result
        result.fetched = len(items)
        cap = int(self.cfg.get("app.max_items_per_run", 50))
        for item in items[:cap]:
            self._process_item(item, result, dry_run)
        return result

    def _process_item(self, item: WorkItem, result: RunResult, dry_run: bool) -> None:
        iid = item.instance_id
        status = self.store.get_status(iid)
        if status in ("done", "skipped", "waiting"):
            log.debug("跳过已处理实例 %s (status=%s)", iid, status)
            result.skipped += 1
            return
        if status == "account_done":
            # 只补审批，绝不重复写号/发凭据
            o = self._retry_approval(item, result, dry_run)
            if o is not None:
                self._emit(o, result)
            return

        o = Outcome(instance_id=iid, applicant=item.originator_name)
        ctx: HandlerContext | None = None
        try:
            detail = dict(item.raw or {})
            # OA 待办列表常只带 instance_id；详情按需 lazy 加载，避免 matches 见空字段
            if not detail.get("fields") and hasattr(self.source, "get_detail"):
                extra = self.source.get_detail(item, self.cfg) or {}
                detail.update(extra)
            ctx = HandlerContext(
                cfg=self.cfg, source=self.source, sink=self.sink, notifier=self.notifier,
                store=self.store, item=item, detail=detail, outcome=o,
                dry_run=dry_run, services=self.services,
                meta={"source": item.source},
            )
            hits = self.registry.match(ctx)
            if not hits:
                raise SkipReason("无插件认领此工单")
            log.info("实例 %s 路由到插件: %s", iid, ", ".join(h.name for h, _ in hits))

            hrs: list[HandlerResult] = []
            for handler, mr in hits:
                log.debug("插件 %s 命中原因: %s", handler.name, mr.reason)
                hr = handler.execute(ctx)
                if hr is not None:
                    hrs.append(hr)
            self._merge_results(o, hrs, result)
            mark_detail = next((h.mark_detail for h in hrs if h.mark_detail), "") or o.message or "动作已完成"

            if o.result == "waiting":
                result.skipped += 1
                if not dry_run:
                    self.store.mark(iid, "waiting", mark_detail)
            elif o.result == "failed":
                result.failed += 1
                o.error = o.message
                if not dry_run:
                    self.store.mark(iid, "failed", mark_detail)
            else:
                result.processed += 1
                no_approval = any(h.approve_result == "skipped" for h in hrs)
                if not dry_run:
                    self.store.mark(iid, "done" if no_approval else "account_done", mark_detail)

            # 动作成功后同意审批；失败保留 account_done 下轮补审批
            if not any(h.approve_result == "skipped" for h in hrs):
                remark = next((h.approve_remark for h in hrs if h.approve_remark),
                              str(self.cfg.get("app.approve_remark", "")))
                self._approve_after_action(item, o, result, remark, dry_run)
        except SkipReason as exc:
            o.action, o.result, o.error = "skip", "skipped", str(exc)
            result.skipped += 1
            if not (dry_run or self.store.is_done(iid) or self.store.is_account_done(iid)):
                self.store.mark(iid, "skipped", str(exc))
            log.info("跳过 %s: %s", iid, exc)
            if ctx is not None:
                for handler, _ in self.registry.match(ctx):
                    try:
                        handler.on_skip(ctx, exc)
                    except Exception:
                        log.exception("插件 %s 的 on_skip 闭环失败", handler.name)
        except Exception as exc:  # noqa: BLE001
            o.action, o.result, o.error = "fail", "failed", repr(exc)
            result.failed += 1
            if not (dry_run or self.store.is_done(iid) or self.store.is_account_done(iid)):
                self.store.mark(iid, "failed", repr(exc))
            log.exception("处理 %s 出现未预期错误", iid)
        finally:
            if o.result:
                self._emit(o, result)

    def _safe_ctx(self, item: WorkItem, detail: dict, o: Outcome, dry_run: bool) -> HandlerContext:
        return HandlerContext(
            cfg=self.cfg, source=self.source, sink=self.sink, notifier=self.notifier,
            store=self.store, item=item, detail=detail, outcome=o,
            dry_run=dry_run, services=self.services, meta={"source": item.source},
        )

    def _merge_results(self, outcome: Outcome, hrs: list[HandlerResult], run: RunResult) -> None:
        if not hrs:
            return
        applied = [h for h in hrs if h.applied]
        primary = applied[0] if applied else hrs[0]
        outcome.action = "+".join(h.action for h in applied if h.action) or primary.action
        if any(h.result == "failed" for h in hrs):
            outcome.result = "failed"
        elif any(h.result == "waiting" for h in hrs):
            outcome.result = "waiting"
        elif any(h.result == "preview" for h in applied):
            outcome.result = "preview"
        else:
            outcome.result = "ok"
        outcome.message = "；".join(h.message for h in applied if h.message) or primary.message
        for h in hrs:
            for attr in ("username", "email", "group_name", "expire_date"):
                value = getattr(h, attr)
                if value and not getattr(outcome, attr):
                    setattr(outcome, attr, value)
            if h.detail:
                outcome.detail.update(h.detail)
            if h.approve_result:
                outcome.approve_result = h.approve_result
            run.actions.extend(h.actions)

    def _approve_after_action(
        self, item: WorkItem, o: Outcome, result: RunResult, remark: str, dry_run: bool
    ) -> None:
        iid = item.instance_id
        if not bool(self.cfg.auto_approve):
            o.approve_result = "skipped"
            log.info("auto_approve=false，保留审批 %s 待人工确认", iid)
            return
        if dry_run:
            o.approve_result = "preview"
            result.actions.append(f"[预览] 同意审批 {iid}")
            return
        try:
            task_ids = self.sink.approve(item, remark, self.cfg)
        except Exception as exc:  # noqa: BLE001 - 查 taskId 失败不能冒泡成整单 failed
            o.approve_result = "skipped"
            self.store.audit("approve", "error", iid, str(exc)[:500])
            log.warning("实例 %s 同意审批失败，保留 account_done 待下轮补审批: %s", iid, exc)
            return
        if not task_ids:
            o.approve_result = "skipped"
            self.store.audit("approve", "no_task_id", iid)
            log.warning("实例 %s 未找到可同意的审批节点，保留待下轮补审批", iid)
            return
        o.approve_result = "ok"
        result.approved += len(task_ids)
        self.store.mark(iid, "done", "动作与审批均完成")
        self.store.audit("approve", "ok", iid, ",".join(task_ids))

    def _retry_approval(self, item: WorkItem, result: RunResult, dry_run: bool) -> Outcome | None:
        iid = item.instance_id
        if not bool(self.cfg.auto_approve) or dry_run:
            return None
        try:
            remark = str(self.cfg.get("app.approve_remark", ""))
            task_ids = self.sink.approve(item, remark, self.cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("补审批 %s 失败: %s", iid, exc)
            return None
        if not task_ids:
            return None
        result.approved += len(task_ids)
        self.store.mark(iid, "done", "动作完成；审批补做完成")
        return Outcome(
            instance_id=iid, applicant=item.originator_name,
            action="approve_retry", result="ok", message="审批补做完成",
            approve_result="ok",
        )

    def _emit_tick(self, hr: HandlerResult, result: RunResult) -> None:
        o = Outcome(
            instance_id=hr.detail.get("task_id", "") or "",
            action=hr.action, result=hr.result, message=hr.message,
            username=hr.username, email=hr.email,
            approve_result=hr.approve_result or "skipped",
            detail=dict(hr.detail),
        )
        o.applicant = hr.detail.get("employee", "") or ""
        log.info("延迟队列推进 %s: %s %s", o.instance_id, hr.action, hr.result)
        self._emit(o, result)

    def _emit(self, o: Outcome, result: RunResult) -> None:
        detail = dict(o.detail or {})
        if o.approve_result:
            detail["approve_result"] = o.approve_result
        self.store.record_event(
            o.action, o.result, instance_id=o.instance_id, applicant=o.applicant,
            username=o.username, email=o.email, group_name=o.group_name,
            expire_date=o.expire_date, message=o.message, detail=detail or None,
        )
        if self.notifier.send(o, self.cfg):
            result.notified += 1

    def close(self) -> None:
        self.store.close()


class _NullSink:
    name = "none"

    def approve(self, item: WorkItem, remark: str, cfg: Any) -> list[str]:
        return []


class _NullNotifier:
    name = "none"

    def send(self, outcome: Outcome, cfg: Any) -> bool:
        return False
