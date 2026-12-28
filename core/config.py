"""通用配置：YAML + 环境变量 + 运行期设置（SQLite settings 表）。

关键抽象：框架不预置任何业务字段。config.yaml 的全部内容保存在 ``Config.raw``，
通过 ``cfg.get('a.b.c', default)`` 读取；插件各自读自己的配置段，无需改本文件。
Web 设置页表单由 ``SETTINGS_SPEC + 各插件 settings_spec()`` 动态生成。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from .envloader import load_dotenv

log = logging.getLogger(__name__)

# 基础可调参数清单；插件通过 AccountHandler.settings_spec() 追加自己的条目。
BASE_SETTINGS_SPEC: list[dict[str, Any]] = [
    {"key": "app.dry_run", "label": "预览模式", "type": "bool", "group": "行为",
     "help": "开=只预览不写号不审批；关=正式执行"},
    {"key": "app.auto_approve", "label": "自动同意审批", "type": "bool", "group": "行为",
     "help": "动作成功后自动同意审批"},
    {"key": "app.max_items_per_run", "label": "每轮最多处理单数", "type": "int",
     "group": "行为", "min": 1, "max": 500},
    {"key": "app.request_timeout", "label": "HTTP 超时(秒)", "type": "int",
     "group": "行为", "min": 1, "max": 120},
    {"key": "app.lookback_days", "label": "待办回看天数", "type": "int",
     "group": "行为", "min": 1, "max": 90},
    {"key": "app.approve_remark", "label": "审批通过备注", "type": "str", "group": "行为"},
    {"key": "logging.level", "label": "运行日志级别", "type": "select",
     "options": ["DEBUG", "INFO", "WARNING", "ERROR"], "group": "行为",
     "help": "保存后 worker 下一轮生效，不改 config.yaml"},
    {"key": "web.refresh_seconds", "label": "页面自动刷新(秒)", "type": "int",
     "group": "行为", "min": 5, "max": 600},
    {"key": "notification.enabled", "label": "启用结果通知", "type": "bool", "group": "通知"},
    {"key": "notification.on_success", "label": "成功时通知", "type": "bool", "group": "通知"},
    {"key": "notification.on_failure", "label": "失败时通知", "type": "bool", "group": "通知"},
    {"key": "notification.on_skip", "label": "跳过时通知", "type": "bool", "group": "通知"},
    {"key": "notification.notify_dry_run", "label": "预览时通知", "type": "bool",
     "group": "通知", "help": "失败单在预览模式下仍会通知"},
]


class Config:
    """点路径可变的配置容器，业务字段完全开放。"""

    def __init__(self, raw: dict[str, Any], path: Path) -> None:
        self.raw: dict[str, Any] = raw or {}
        self.path: Path = Path(path).expanduser().resolve()
        self.root: Path = self.path.parent

    @classmethod
    def load(cls, config_path: str | Path) -> Config:
        path = Path(config_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(
                f"配置文件不存在: {path}\n请先复制 config.example.yaml 为 config.yaml"
            )
        load_dotenv(path.parent / ".env")
        with path.open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError("config.yaml 顶层必须是映射（key: value）")
        return cls(raw, path)

    # ---- 点路径访问 ----
    @staticmethod
    def _split(key: str) -> list[str]:
        return [p for p in str(key).split(".") if p]

    def get(self, key: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in self._split(key):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, key: str, value: Any) -> None:
        parts = self._split(key)
        if not parts:
            return
        node = self.raw
        for part in parts[:-1]:
            sub = node.get(part)
            if not isinstance(sub, dict):
                sub = {}
                node[part] = sub
            node = sub
        node[parts[-1]] = value

    def section(self, key: str) -> dict[str, Any]:
        val = self.get(key)
        return dict(val) if isinstance(val, dict) else {}

    # ---- 常用快捷属性 ----
    @property
    def dry_run(self) -> bool:
        return bool(self.get("app.dry_run", True))

    @property
    def auto_approve(self) -> bool:
        return bool(self.get("app.auto_approve", True))

    @property
    def plugins(self) -> list[str]:
        val = self.get("plugins.enabled", [])
        return [str(x) for x in val if str(x).strip()] if isinstance(val, list) else []

    def state_db(self) -> Path:
        p = Path(self.get("state.db_path", "data/state.sqlite3"))
        return p if p.is_absolute() else self.root / p

    def log_dir(self) -> Path:
        p = Path(self.get("logging.dir", "data/logs"))
        return p if p.is_absolute() else self.root / p

    def log_file(self) -> Path:
        return self.log_dir() / self.get("logging.file", "accountflow.log")


def build_settings_spec(extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """合并基础清单与插件清单，后注册的插件可覆盖同名 key。"""
    merged: dict[str, dict[str, Any]] = {}
    for spec in BASE_SETTINGS_SPEC + list(extra or []):
        key = spec.get("key")
        if key:
            merged[key] = dict(spec)
    return list(merged.values())


def default_settings(cfg: Config, specs: list[dict[str, Any]]) -> dict[str, Any]:
    """从 config.yaml 当前值生成默认设置快照（只收实际存在的键，不注入空值）。"""
    out: dict[str, Any] = {}
    for s in specs:
        key = s["key"]
        node: Any = cfg.raw
        for part in Config._split(key):
            if not isinstance(node, dict) or part not in node:
                node = None
                break
            node = node[part]
        if node is not None:
            out[key] = node
    return out


def coerce_settings(raw: dict[str, Any], specs: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """校验并规范化 Web 提交的设置；拒绝清单外的键（防越权改凭据）。"""
    by_key = {s["key"]: s for s in specs}
    clean: dict[str, Any] = {}
    for key, value in raw.items():
        spec = by_key.get(key)
        if spec is None:
            continue
        t = spec.get("type", "str")
        if t == "bool":
            clean[key] = value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
        elif t == "int":
            try:
                v = int(value)
            except (TypeError, ValueError):
                return {}, f"{spec.get('label', key)} 必须是整数"
            lo, hi = spec.get("min", 0), spec.get("max", 2**31 - 1)
            if not lo <= v <= hi:
                return {}, f"{spec.get('label', key)} 需在 {lo}–{hi} 之间"
            clean[key] = v
        elif t == "select":
            v = str(value).strip().upper()
            if v not in [str(o).upper() for o in spec.get("options", [])]:
                return {}, f"{spec.get('label', key)} 取值非法"
            clean[key] = v
        elif t == "json":
            import json
            try:
                parsed = json.loads(str(value))
            except (ValueError, TypeError):
                return {}, f"{spec.get('label', key)} 必须是合法 JSON"
            clean[key] = parsed
        else:
            clean[key] = str(value)
    return clean, ""


def apply_settings(cfg: Config, settings: dict[str, Any]) -> None:
    """把运行期设置覆盖到内存配置（绝不写回 config.yaml）。"""
    for key, value in (settings or {}).items():
        cfg.set(key, value)
