"""通用 Web 控制台：登录鉴权 + 审计查询 + 实时日志 + 设置抽屉（零前端依赖）。

接口：
  GET  /login /                  登录页 / 控制台
  POST /api/login /api/logout    会话
  GET  /api/health               健康检查（免登录）
  GET  /api/events /api/stats /api/trend /api/breakdown /api/watch
  GET  /api/processed /api/queue /api/status
  GET  /api/dependencies         外部依赖登录态（由适配器注入 probe）
  GET/POST /api/dependencies/<name>/login  查询/发起登录引导
  GET  /api/logs                 按字节 offset + inode 增量读日志
  GET  /api/export.csv           按筛选导出 CSV（带 BOM）
  GET/POST /api/settings         运行期设置（存 SQLite，不改 config.yaml）
  POST /api/settings/reset       恢复默认
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config, build_settings_spec, coerce_settings
from .state import StateStore
from .webui_assets import APP_HTML, LOGIN_HTML

log = logging.getLogger(__name__)

COOKIE = "accountflow_auth"
SESSION_DAYS = 7
LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d{3})?)\s+"
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+"
    r"\[([^\]]+)\]\s*(.*)$"
)
LOG_WINDOW = 4000


def parse_log_line(raw: str) -> dict[str, str]:
    m = LOG_LINE_RE.match(raw)
    if m:
        return {"ts": m.group(1), "level": m.group(2), "logger": m.group(3),
                "msg": m.group(4), "raw": raw}
    return {"ts": "", "level": "INFO", "logger": "", "msg": raw, "raw": raw}


def read_logs(
    path: Path, offset: int = 0, limit: int = 300,
    levels: set[str] | None = None, q: str = "", inode: int = 0, tail: bool = False,
) -> dict[str, Any]:
    """按字节偏移增量读日志，UTF-8 多字节与日志轮转均安全。"""
    limit = max(1, min(limit, 2000))
    result: dict[str, Any] = {"ok": True, "lines": [], "next_offset": 0,
                              "size": 0, "inode": 0, "rotated": False, "file": path.name}
    if not path.is_file():
        return result
    try:
        st = path.stat()
        size, cur_ino = st.st_size, st.st_ino
    except OSError:
        return result
    rotated = bool(inode and inode != cur_ino) or size < offset
    start = 0 if rotated else offset
    with path.open("rb") as f:
        mid_line = False
        if start > 0:
            f.seek(start - 1)
            mid_line = f.read(1) != b"\n"
        f.seek(start)
        data = f.read()
    consumed = start
    if mid_line and data:
        nl = data.find(b"\n")
        if nl < 0:
            return {**result, "next_offset": start, "size": size,
                    "inode": cur_ino, "rotated": rotated}
        data = data[nl + 1:]
        consumed = start + nl + 1
    parts = data.split(b"\n")
    if parts and (parts[-1] == b"" or not data.endswith(b"\n")):
        parts.pop()
    chunks = [(c.rstrip(b"\r"), c) for c in parts if c]
    if tail:
        window = chunks[-LOG_WINDOW:]
        next_offset = consumed + sum(len(raw) + 1 for _, raw in chunks)
    else:
        window = chunks[:limit]
        next_offset = consumed + sum(len(raw) + 1 for _, raw in window)
    q_norm = q.strip().lower()
    lines: list[dict[str, str]] = []
    for body, raw in window:
        text = body.decode("utf-8", "replace")
        if levels and parse_log_line(text)["level"] not in levels:
            continue
        if q_norm and q_norm not in text.lower():
            continue
        lines.append(parse_log_line(text))
    if tail and len(lines) > limit:
        lines = lines[-limit:]
    return {"ok": True, "lines": lines, "next_offset": next_offset,
            "size": size, "inode": cur_ino, "rotated": rotated, "file": path.name}


class Auth:
    """单用户 HMAC 签名会话；密码不进 token。"""

    def __init__(self, username: str, password: str, secret: str = ""):
        self.username = username
        self.password = password
        self.secret = secret or hashlib.sha256(
            ("accountflow|" + password).encode("utf-8")
        ).hexdigest()

    def make_token(self) -> str:
        exp = str(int(time.time()) + SESSION_DAYS * 86400)
        sig = hmac.new(self.secret.encode(), exp.encode(), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify(self, token: str) -> bool:
        try:
            exp, sig = token.split(".", 1)
            want = hmac.new(self.secret.encode(), exp.encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, want) and int(exp) > int(time.time())
        except (ValueError, TypeError):
            return False

    def check_credentials(self, user: str, pwd: str) -> bool:
        return hmac.compare_digest(str(user), self.username) and hmac.compare_digest(str(pwd), self.password)


class WebServer:
    def __init__(
        self, cfg: Config, store: StateStore, *,
        settings_spec: list[dict[str, Any]] | None = None,
        log_file: Path | None = None,
        probes: dict[str, Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.probes = dict(probes or {})
        self.auth = Auth(
            str(cfg.get("web.username", "admin")),
            str(cfg.get("web.password", "") or ""),
            str(cfg.get("web.secret", "") or ""),
        )
        self.settings_spec = settings_spec or build_settings_spec()
        self.log_file = Path(log_file) if log_file else cfg.log_file()
        self.title = str(cfg.get("app.name", "AccountFlow"))

    def handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("HTTP %s - %s", self.address_string(), fmt % args)

            def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
                      extra_headers: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, data: Any, code: int = 200, headers: dict[str, str] | None = None) -> None:
                self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                           extra_headers=headers)

            def _query(self) -> dict[str, str]:
                qs = parse_qs(urlparse(self.path).query)
                return {k: v[0] for k, v in qs.items() if v}

            def _cookie(self) -> str:
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == COOKIE:
                        return v
                return ""

            def _authorized(self) -> bool:
                if not bool(server.cfg.get("web.auth_enabled", True)):
                    return True
                return server.auth.verify(self._cookie())

            def _deny(self, path: str) -> None:
                if path.startswith("/api/"):
                    self._json({"ok": False, "error": "未登录"}, 401)
                else:
                    self._send(302, b"", "text/plain", {"Location": "/login"})

            def _body(self) -> dict[str, Any]:
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    return json.loads(self.rfile.read(n) or b"{}")
                except (ValueError, TypeError):
                    return {}

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path == "/api/login":
                    body = self._body()
                    if server.auth.check_credentials(body.get("username", ""), body.get("password", "")):
                        self._json({"ok": True}, headers={
                            "Set-Cookie": f"{COOKIE}={server.auth.make_token()}; Path=/; HttpOnly; SameSite=Lax"
                        })
                    else:
                        self._json({"ok": False, "error": "账号或密码错误"}, 401)
                    return
                if not self._authorized():
                    self._deny(path)
                    return
                if path == "/api/logout":
                    self._json({"ok": True}, headers={
                        "Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                    })
                elif path == "/api/watch/dismiss":
                    body = self._body()
                    ok = server.store.dismiss_watch(
                        str(body.get("key") or ""), str(body.get("title") or "")
                    )
                    self._json({"ok": ok, "error": "" if ok else "无效的闭环条目"},
                               200 if ok else 400)
                elif path == "/api/watch/restore":
                    body = self._body()
                    server.store.restore_watch(str(body.get("key") or ""))
                    self._json({"ok": True})
                elif path == "/api/settings/reset":
                    server.store.reset_settings()
                    self._json({"ok": True})
                elif path.startswith("/api/dependencies/") and path.endswith("/login"):
                    name = path.strip("/").split("/")[2]
                    probe = server.probes.get(name)
                    if probe is None:
                        self._json({"ok": False, "error": "unknown dependency"}, 404)
                    else:
                        try:
                            self._json(probe.start_login(server.cfg))
                        except Exception as exc:  # noqa: BLE001
                            self._json({"ok": False, "message": str(exc)}, 500)
                elif path == "/api/settings":
                    clean, err = coerce_settings(self._body(), server.settings_spec)
                    if err:
                        self._json({"ok": False, "error": err}, 400)
                    else:
                        server.store.save_settings(clean)
                        self._json({"ok": True, "updated": len(clean)})
                else:
                    self._json({"ok": False, "error": "not found"}, 404)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path, q = parsed.path, self._query()
                if path == "/api/health":
                    self._json({"ok": True, "app": server.title})
                    return
                if path == "/login":
                    self._send(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if not self._authorized():
                    self._deny(path)
                    return
                if path in ("/", "/index.html"):
                    self._send(200, APP_HTML.replace("__APP_TITLE__", server.title).encode("utf-8"),
                               "text/html; charset=utf-8")
                elif path == "/api/events":
                    self._json(server.store.query_events(
                        start=q.get("start", ""), end=q.get("end", ""),
                        result=q.get("result", ""), action=q.get("action", ""),
                        q=q.get("q", ""), limit=int(q.get("limit", 100)),
                        offset=int(q.get("offset", 0)),
                    ))
                elif path == "/api/watch":
                    limit = max(1, min(int(q.get("limit", 6)), 50))
                    self._json({"ok": True,
                                "items": server.store.watch_items(limit),
                                "dismissed": server.store.dismissed_watch()})
                elif path == "/api/stats":
                    self._json({"events": server.store.event_stats(q.get("start", "")),
                                "processed": server.store.processed_stats()})
                elif path == "/api/trend":
                    self._json(server.store.event_trend(int(q.get("days", 7))))
                elif path == "/api/breakdown":
                    self._json(server.store.event_breakdown(int(q.get("days", 7))))
                elif path == "/api/processed":
                    self._json(server.store.processed_stats())
                elif path == "/api/queue":
                    self._json({"stats": server.store.delay_stats(),
                                "items": server.store.delay_items(q.get("status", "waiting"))})
                elif path == "/api/status":
                    self._json({"ok": True, "app": server.title,
                                "dry_run": bool(server.cfg.dry_run),
                                "plugins": server.cfg.plugins,
                                "settings_count": len(server.store.get_settings())})
                elif path == "/api/dependencies":
                    items: dict[str, Any] = {}
                    for name, probe in server.probes.items():
                        try:
                            items[name] = probe.status(server.cfg)
                        except Exception as exc:  # noqa: BLE001
                            items[name] = {"ok": False, "state": "error",
                                           "message": f"状态检查失败: {exc}"}
                    self._json({"ok": True, "items": items})
                elif path.startswith("/api/dependencies/") and path.endswith("/login"):
                    name = path.strip("/").split("/")[2]
                    probe = server.probes.get(name)
                    if probe is None:
                        self._json({"ok": False, "error": "unknown dependency"}, 404)
                    else:
                        try:
                            self._json(probe.login_result(server.cfg))
                        except Exception as exc:  # noqa: BLE001
                            self._json({"ok": False, "state": "error", "message": str(exc)})
                elif path == "/api/logs":
                    levels = set(x.upper() for x in q.get("levels", "").split(",") if x)
                    self._json(read_logs(
                        server.log_file, offset=int(q.get("offset", 0)),
                        limit=int(q.get("limit", 300)), levels=levels,
                        q=q.get("q", ""), inode=int(q.get("inode", 0)),
                        tail=q.get("tail") == "1",
                    ))
                elif path == "/api/settings":
                    self._json({"spec": server.settings_spec,
                                "values": {s["key"]: server.cfg.get(s["key"], "")
                                           for s in server.settings_spec},
                                "saved": server.store.get_settings()})
                elif path == "/api/export.csv":
                    rows = server.store.query_events(
                        start=q.get("start", ""), end=q.get("end", ""),
                        result=q.get("result", ""), action=q.get("action", ""),
                        q=q.get("q", ""), limit=2000,
                    )
                    buf = io.StringIO()
                    w = csv.writer(buf)
                    cols = ["ts", "instance_id", "applicant", "username", "email",
                            "group_name", "expire_date", "action", "result", "message"]
                    w.writerow(cols)
                    for r in rows:
                        w.writerow([r.get(c, "") for c in cols])
                    self._send(200, ("\ufeff" + buf.getvalue()).encode("utf-8"),
                               "text/csv; charset=utf-8")
                else:
                    self._json({"ok": False, "error": "not found"}, 404)

        return Handler

    def serve_forever(self) -> None:
        host = str(self.cfg.get("web.host", "0.0.0.0"))
        port = int(self.cfg.get("web.port", 8801))
        srv = ThreadingHTTPServer((host, port), self.handler_class())
        log.info("Web 控制台已启动: http://%s:%d", host, port)
        try:
            srv.serve_forever()
        finally:
            srv.server_close()
