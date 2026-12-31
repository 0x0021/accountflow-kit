#!/usr/bin/env python3
"""AccountFlow 通用入口：按 config.yaml 动态装配适配器与插件。

用法:
    python main.py --config config.yaml --dry-run --once
    python main.py --config config.yaml --no-dry-run --loop
    python main.py --config config.yaml --web
"""
from __future__ import annotations

import argparse
import importlib
import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Any

from core.config import Config
from core.engine import Engine
from core.registry import HandlerRegistry
from core.timeutil import now_local, poll_interval_seconds
from core.wakeup import wait_or_wakeup


def setup_logging(cfg: Config) -> None:
    log_dir = cfg.log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = lambda *_args: now_local(cfg).timetuple()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(cfg.get("logging.level", "INFO")).upper(), logging.INFO))
    root.handlers.clear()
    root.addHandler(logging.StreamHandler(sys.stdout))
    root.handlers[0].setFormatter(fmt)
    fh = logging.handlers.TimedRotatingFileHandler(
        cfg.log_file(), when="midnight", backupCount=30, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)


def assembly(cfg: Config) -> tuple[Any, Any, Any, HandlerRegistry, dict[str, Any]]:
    """按配置动态装配适配器与插件，新增实现无需改本文件。

    适配器模块约定：导出 ``build(cfg) -> (source, sink, notifier)``；
    插件模块约定：导出 ``HANDLER``（实例）或 ``build(cfg) -> handler``。
    """
    kind = str(cfg.get("adapter.kind", "") or "")
    if not kind:
        raise ValueError("adapter.kind 未配置")
    mod = importlib.import_module(f"adapters.{kind}")
    built = mod.build(cfg)
    if len(built) == 4:
        source, sink, notifier, services = built
    else:
        source, sink, notifier = built
        services = dict(getattr(mod, "SERVICES", {}) or {})
    registry = HandlerRegistry()
    for name in cfg.plugins:
        try:
            pmod = importlib.import_module(f"plugins.{name}")
        except ImportError as exc:
            raise ImportError(f"找不到插件 plugins.{name}: {exc}") from exc
        handler = pmod.build(cfg) if hasattr(pmod, "build") else getattr(pmod, "HANDLER", None)
        if handler is None:
            raise ValueError(f"插件 plugins.{name} 必须导出 HANDLER 或 build(cfg)")
        registry.register(handler)
    return source, sink, notifier, registry, services


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AccountFlow 通用账号自动维护框架")
    p.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.yaml"))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-dry-run", action="store_true")
    p.add_argument("--once", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--web", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    cfg = Config.load(args.config)
    if args.dry_run:
        cfg.set("app.dry_run", True)
    if args.no_dry_run:
        cfg.set("app.dry_run", False)
    setup_logging(cfg)
    # 容器 PID 1 需回收外部 CLI 派生后过继的孤儿子进程，防止僵尸占满 pids 上限。
    from core.reaper import ORPHAN_REAPER
    ORPHAN_REAPER.start()
    log = logging.getLogger("accountflow")

    if args.web:
        from core.state import StateStore
        from core.webui import WebServer

        source, sink, notifier, registry, _services = assembly(cfg)
        store = StateStore(cfg.state_db(), cfg)
        try:
            spec = [s for h in registry.handlers(include_disabled=True) for s in h.settings_spec()]
            amod = importlib.import_module(f"adapters.{cfg.get('adapter.kind', '')}")
            probes = dict(getattr(amod, "DEPENDENCY_PROBES", {}) or {})
            WebServer(cfg, store, settings_spec=spec, probes=probes).serve_forever()
        finally:
            store.close()
        return 0

    log.info("=" * 60)
    log.info("AccountFlow 启动 | dry_run=%s auto_approve=%s", cfg.dry_run, cfg.auto_approve)
    source, sink, notifier, registry, services = assembly(cfg)
    engine = Engine(cfg, source=source, sink=sink, notifier=notifier,
                    registry=registry, services=services)
    try:
        while True:
            try:
                r = engine.run()
                log.info("本轮完成: %s", r.summary())
                for a in r.actions:
                    log.info("  - %s", a)
            except Exception:
                log.exception("本轮运行异常，等待下一轮重试")
            if not args.loop:
                break
            interval = poll_interval_seconds(cfg)
            log.info("休眠 %d 秒后继续", interval)
            if wait_or_wakeup(interval, cfg.state_db().parent):
                log.info("收到手动唤醒信号，立即执行下一轮")
    finally:
        engine.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
