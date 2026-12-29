"""可复用契约层：Source / Sink / Notifier / Handler 四个协议。

二次开发时只需要实现这些协议，不需要修改 Engine / StateStore / Web 控制台。

分层约定
--------
WorkSource        从 OA / 待办 / 表单拉取待处理条目，并按需补详情
ApprovalSink      动作成功后同意审批（返回本次同意的 taskId 列表）
Notifier          把 Outcome 推送给管理员 / 申请人（钉钉 / 飞书 / 邮件 / webhook）
AccountHandler    判断「这条单归谁」+ 执行具体系统动作（VPN / AD / CRM / ...）
StateStore        幂等账本 + 事件 + 通用延迟队列（框架自带，无需实现）

所有外部系统凭据只走环境变量，不进 config.yaml。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass
class WorkItem:
    """统一工单条目：不同 OA 的差异在 WorkSource 里抹平。"""
    instance_id: str
    title: str = ""
    originator_id: str = ""
    originator_name: str = ""
    source: str = "oa"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Outcome:
    """一单的完整处理结果，供事件落库与通知共用。"""
    instance_id: str = ""
    applicant: str = ""
    username: str = ""
    email: str = ""
    group_name: str = ""
    expire_date: str = ""
    action: str = ""
    result: str = ""          # ok / failed / skipped / preview / waiting
    message: str = ""
    error: str = ""
    approve_result: str = ""  # ok / failed / partial / skipped / preview / ""
    detail: dict[str, Any] = field(default_factory=dict)
    transient: dict[str, Any] = field(default_factory=dict)  # 进程内传递，不落库


@dataclass
class MatchResult:
    """matches() 的返回值；priority 可覆盖 handler.priority 做动态路由。"""
    matched: bool
    reason: str = ""
    priority: int | None = None

    @classmethod
    def yes(cls, reason: str = "", priority: int | None = None) -> MatchResult:
        return cls(True, reason, priority)

    @classmethod
    def no(cls, reason: str = "") -> MatchResult:
        return cls(False, reason)


@dataclass
class HandlerResult:
    """一个插件执行动作后的产出，由 Engine 汇总成 Outcome。"""
    action: str = ""
    result: str = ""          # ok / preview / failed / skipped / waiting
    message: str = ""
    username: str = ""
    email: str = ""
    group_name: str = ""
    expire_date: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    actions: list[str] = field(default_factory=list)
    mark_detail: str = ""
    mark_status: str | None = None
    approve_result: str | None = None   # 设为 "skipped" 表示本单无需自动同意审批
    approve_remark: str | None = None
    transient: dict[str, Any] = field(default_factory=dict)  # 进程内传递（如初始密码），不落库

    @property
    def applied(self) -> bool:
        return bool(self.action and self.result in ("ok", "preview"))


class SkipReason(Exception):
    """判定本单不适用（终态 skipped），不再重复处理。

    ``excluded=True`` 可用于「命中排除规则但需要额外闭环」的场景，
    Engine 会把该标记透传给 ``Handler.on_skip(ctx, exc)`` 钩子。
    """
    def __init__(self, message: str, *, excluded: bool = False) -> None:
        super().__init__(message)
        self.excluded = excluded


@runtime_checkable
class WorkSource(Protocol):
    """待办来源。fetch 返回本轮候选条目；get_detail 可返回补充详情。"""

    name: str

    def fetch(self, cfg: Any) -> list[WorkItem]: ...

    def get_detail(self, item: WorkItem, cfg: Any) -> dict[str, Any]: ...


@runtime_checkable
class ApprovalSink(Protocol):
    """审批同意出口。返回本次成功同意的 taskId 列表（空列表表示暂不可同意）。"""

    name: str

    def approve(self, item: WorkItem, remark: str, cfg: Any) -> list[str]: ...


@runtime_checkable
class Notifier(Protocol):
    """结果通知出口。返回是否成功发出。"""

    name: str

    def send(self, outcome: Outcome, cfg: Any) -> bool: ...


@runtime_checkable
class DependencyProbe(Protocol):
    """外部依赖登录态探测与登录引导（如 OA CLI 认证）。

    status()     返回 {ok, state, message, expires_at, user, org, login_hint}
                 state 取值：ok / refreshing / expired / missing / error
    start_login() 发起设备流等授权，返回 {ok, user_code, verification_url, message}
    login_result() 查询授权进度，返回 {state: idle|pending|ok|failed, message}
    """

    name: str
    label: str = ""

    def status(self, cfg: Any) -> dict[str, Any]: ...

    def start_login(self, cfg: Any) -> dict[str, Any]: ...

    def login_result(self, cfg: Any) -> dict[str, Any]: ...


@dataclass
class HandlerContext:
    """插件共享上下文。外部系统客户端通过 services 注入，插件之间不互相依赖。"""
    cfg: Any
    source: Any
    sink: Any
    notifier: Any
    store: Any
    item: WorkItem
    detail: dict[str, Any]
    outcome: Outcome
    dry_run: bool = False
    services: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def instance_id(self) -> str:
        return self.item.instance_id

    def service(self, name: str) -> Any:
        return self.services.get(name)

    def require_service(self, name: str) -> Any:
        svc = self.services.get(name)
        if svc is None:
            raise RuntimeError(f"插件所需服务「{name}」未注入，请检查装配代码")
        return svc


class AccountHandler(ABC):
    """一个「条件判断 + 动作」单元。多个插件可同时命中同一张单。"""

    name: str = ""
    priority: int = 100
    enabled: bool = True

    def settings_spec(self) -> list[dict[str, Any]]:
        """向 Web 设置页贡献本插件的可调参数（可选覆盖）。"""
        return []

    def prepare(self, cfg: Any, services: dict[str, Any]) -> None:
        """每轮开始前的依赖预检；抛异常则中止本轮，不处理任何单。"""

    def tick(self, cfg: Any, services: dict[str, Any]) -> list[HandlerResult]:
        """每轮巡检插件内部的延迟队列，返回推进出的结果。"""
        return []

    @abstractmethod
    def matches(self, ctx: HandlerContext) -> MatchResult:
        """只读判断是否认领本单。"""

    @abstractmethod
    def execute(self, ctx: HandlerContext) -> HandlerResult:
        """执行动作；判定不适用时抛 SkipReason。"""

    def on_skip(self, ctx: HandlerContext, exc: SkipReason) -> None:
        """SkipReason 抛出后的可选闭环钩子（如同步完成外部任务）。"""

    def approve_remark(self, ctx: HandlerContext) -> str | None:
        return None

    def describe(self) -> str:
        return f"{self.name}(priority={self.priority})"
