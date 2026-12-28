"""插件注册表：按优先级匹配，命中多个则依次执行。"""
from __future__ import annotations

import logging
from typing import Iterable

from .contracts import AccountHandler, HandlerContext, MatchResult

log = logging.getLogger(__name__)


class HandlerRegistry:
    """启动时注册，运行期只读。单个插件 matches() 异常降级为未命中。"""

    def __init__(self) -> None:
        self._handlers: list[AccountHandler] = []

    def register(self, handler: AccountHandler) -> AccountHandler:
        name = (handler.name or "").strip()
        if not name:
            raise ValueError("插件必须设置非空 name")
        if any(h.name == name for h in self._handlers):
            raise ValueError(f"插件 name 重复: {name}")
        self._handlers.append(handler)
        self._handlers.sort(key=lambda h: h.priority)
        return handler

    def register_all(self, handlers: Iterable[AccountHandler]) -> None:
        for h in handlers:
            self.register(h)

    def handlers(self, *, include_disabled: bool = False) -> list[AccountHandler]:
        return list(self._handlers) if include_disabled else [h for h in self._handlers if h.enabled]

    def names(self, *, include_disabled: bool = False) -> list[str]:
        return [h.name for h in self.handlers(include_disabled=include_disabled)]

    def match(self, ctx: HandlerContext) -> list[tuple[AccountHandler, MatchResult]]:
        hits: list[tuple[AccountHandler, MatchResult]] = []
        for handler in self.handlers():
            try:
                mr = handler.matches(ctx)
            except Exception as exc:  # noqa: BLE001 - 插件判断失败不阻断其它插件
                log.warning("插件 %s 的 matches() 异常，视为未命中: %s", handler.name, exc)
                continue
            if not isinstance(mr, MatchResult):
                log.warning("插件 %s 的 matches() 未返回 MatchResult，视为未命中", handler.name)
                continue
            if mr.matched:
                hits.append((handler, mr))
        hits.sort(key=lambda pair: (
            pair[1].priority if pair[1].priority is not None else pair[0].priority,
            pair[0].priority,
        ))
        return hits

    def __len__(self) -> int:
        return len(self._handlers)
