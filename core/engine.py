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
failed        动作失败，按失败次数退避后重试（默认 2→5→15→30→60→120→240 分钟）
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

# 失败重试期间的告警节奏：第 1 次失败必发，之后每 N 次再发一次。
# 首次必须让运维知道要转人工；重试期内的重复失败由退避节奏压住，不必每轮刷屏。
FAILURE_NOTIFY_EVERY = 6


def _should_notify_failure(o: Outcome, attempt: int = 1) -> bool:
    """这一轮要不要发失败提醒。

    - 非失败结果（成功 / 预览 / 等待）照常发；
    - 失败第 1 次必发（要人工介入）；
    - 之后每 ``FAILURE_NOTIFY_EVERY`` 次再发一次，避免退避重试把通知刷爆。
    """
    if getattr(o, "result", "") != "failed":
        return True
    n = max(1, int(attempt))
    return n == 1 or n % FAILURE_NOTIFY_EVERY == 0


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
        # 卡片通知去重账本：A2UI 创建接口不支持幂等键，改由本地 notifications 表兜底
        dws = self.services.get("dws")
        if dws is not None and hasattr(dws, "notify_store"):
            dws.notify_store = self.store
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
        # 失败退避：failed 不是终态，但也不能每轮无脑重跑。
        # 重名冲突这类「要人工核实」的失败短期内不会自愈，重跑只会把
        # 各外部系统与通知渠道反复打一遍（实测一个离职单 41 分钟重跑 19 轮）。
        # 按失败次数退避，同时保留「条件变化后自动恢复」的能力。
        attempt = 1
        if status == "failed":
            if not self.store.retry_due(iid):
                log.debug("失败退避中，本轮跳过 %s（下次重试前不重复处理）", iid)
                result.skipped += 1
                return
            attempt = self.store.get_retry_count(iid) + 1
            log.info("失败重试 %s：第 %s 次", iid, attempt)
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
                # 插件显式判失败（重名冲突 / 查无此人）：转人工，记 failed 待重试，
                # 不写 account_done（避免补审批逻辑误触发）；下次按退避节奏来
                result.failed += 1
                o.error = o.message
                if not dry_run:
                    self.store.mark_failed(iid, mark_detail, attempt)
            else:
                result.processed += 1
                no_approval = any(h.approve_result == "skipped" for h in hrs)
                if not dry_run:
                    self.store.mark(iid, "done" if no_approval else "account_done", mark_detail)

            # 动作成功后同意审批；失败不自动同意——审批通过但账号没建等于静默丢单，
            # 也会把 failed 状态覆盖成 done，让退避失效、失败被吞掉。
            if o.result != "failed" and not any(h.approve_result == "skipped" for h in hrs):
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
                self.store.mark_failed(iid, repr(exc), attempt)
            log.exception("处理 %s 出现未预期错误", iid)
        finally:
            if o.result:
                self._emit(o, result, attempt)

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
        # 保留每个插件的 action/result，不能只取 applied：
        # - 无实际写号动作时（如一个插件跳过 + 另一个等待条件），仍保留各插件 action，
        #   避免整单 waiting 覆盖掉单个插件自身的 skipped / failed 语义；
        # - 部分插件成功、部分失败时，失败原因不能被成功插件的文案覆盖。
        chosen = [h for h in hrs if h.action] or hrs
        outcome.action = "+".join(dict.fromkeys(
            h.action for h in chosen if h.action
        )) or primary.action
        if any(h.result == "failed" for h in hrs):
            outcome.result = "failed"
        elif any(h.result == "waiting" for h in hrs):
            outcome.result = "waiting"
        elif any(h.result == "preview" for h in applied):
            outcome.result = "preview"
        else:
            outcome.result = "ok"
        outcome.message = "；".join(
            h.message for h in chosen if h.message
        ) or primary.message
        for h in hrs:
            for attr in ("username", "email", "group_name", "expire_date"):
                value = getattr(h, attr)
                if value and not getattr(outcome, attr):
                    setattr(outcome, attr, value)
            if h.detail:
                outcome.detail.update(h.detail)
            if h.transient:
                outcome.transient.update(h.transient)
            if h.approve_result:
                outcome.approve_result = h.approve_result
            run.actions.extend(h.actions)
        # 多插件合并事件附带各插件自身的 result/message，供事件视图按插件还原状态；
        # 含 transient（如初始密码）时不落逐插件消息。
        if len(hrs) > 1 and "+" in outcome.action:
            outcome.detail["plugin_results"] = {
                h.action: h.result for h in hrs if h.action and h.result
            }
            if not outcome.transient:
                outcome.detail["plugin_messages"] = {
                    h.action: h.message for h in hrs if h.action and h.message
                }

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

    def _emit(self, o: Outcome, result: RunResult, attempt: int = 1) -> None:
        # 异常 / 跳过路径可能只写 o.error 不写 o.message，直接落事件会出现空白原因。
        if not o.message and o.error:
            o.message = o.error
        detail = dict(o.detail or {})
        if o.error:
            detail.setdefault("error", o.error)
        if o.approve_result:
            detail["approve_result"] = o.approve_result
        # 重试 / 重复巡检会产生逐字相同的事件（同一句文案重复 N 遍），
        # 控制台时间线会被刷屏；failed 与中间态 waiting 同实例同动作同文案
        # 只留首条，重试次数在 processed 的 retry_count 里看。
        if o.result not in ("failed", "waiting") or not self.store.has_event(
            o.instance_id, o.action, o.result, o.message
        ):
            self.store.record_event(
                o.action, o.result, instance_id=o.instance_id, applicant=o.applicant,
                username=o.username, email=o.email, group_name=o.group_name,
                expire_date=o.expire_date, message=o.message, detail=detail or None,
            )
        # 失败告警限流：第 1 次必发，之后每 FAILURE_NOTIFY_EVERY 次再发一次。
        if not _should_notify_failure(o, attempt):
            log.debug("失败告警限流，跳过第 %s 次通知 %s", attempt, o.instance_id)
            return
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
