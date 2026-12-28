"""轻量 .env 加载器：把项目根目录 .env 的 KEY=VALUE 注入环境变量。

- 不引入额外依赖；已存在的环境变量优先（容器 env_file / 系统 export 不被覆盖）；
- 只解析简单 KEY=VALUE 行，支持 # 注释、可选 export 前缀、引号包裹；
- 找不到 .env 静默跳过。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


def load_dotenv(path: str | Path, *, override: bool = False) -> int:
    p = Path(path).expanduser()
    if not p.is_file():
        return 0
    injected = 0
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("读取 .env 失败 %s: %s", p, exc)
        return 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if override or key not in os.environ:
            os.environ[key] = value
            injected += 1
    log.info("已从 .env 注入 %d 个环境变量: %s", injected, p)
    return injected
