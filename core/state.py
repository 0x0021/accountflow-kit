"""SQLite 幂等账本、审计日志、事件与通用延迟队列。

表结构（全部业务无关）：
- processed    每条工单只处理一次：done / skipped / waiting / failed / account_done
- audit        简易审批审计
- events       结构化事件（Web 控制台数据源）
- settings     Web 运行期设置（不覆盖 config.yaml）
- delay_queue  通用延迟队列（入职等人进组织、离职等日期到期等，插件自行入队/推进）
"""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from .timeutil import now_local


def _dumps(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False, default=str)


def _loads(raw: Any) -> Any:
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


class StateStore:
    def __init__(self, db_path: Path, cfg: Any = None):
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # Web 读 / worker 写并发：WAL + 忙等待
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=8000")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS processed (
                instance_id TEXT PRIMARY KEY,
                status      TEXT NOT NULL,
                detail      TEXT,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                instance_id TEXT,
                action      TEXT NOT NULL,
                result      TEXT NOT NULL,
                detail      TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           TEXT NOT NULL,
                instance_id  TEXT NOT NULL DEFAULT '',
                applicant    TEXT NOT NULL DEFAULT '',
                username     TEXT NOT NULL DEFAULT '',
                email        TEXT NOT NULL DEFAULT '',
                group_name   TEXT NOT NULL DEFAULT '',
                expire_date  TEXT NOT NULL DEFAULT '',
                action       TEXT NOT NULL,
                result       TEXT NOT NULL,
                message      TEXT NOT NULL DEFAULT '',
                detail       TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_events_ts      ON events(ts);
            CREATE INDEX IF NOT EXISTS idx_events_action  ON events(action);
            CREATE INDEX IF NOT EXISTS idx_events_result  ON events(result);
            CREATE INDEX IF NOT EXISTS idx_events_iid     ON events(instance_id);
            CREATE INDEX IF NOT EXISTS idx_events_applicant ON events(applicant);
            CREATE INDEX IF NOT EXISTS idx_events_username ON events(username);
            CREATE TABLE IF NOT EXISTS settings (
                key         TEXT PRIMARY KEY,
                value       TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS delay_queue (
                task_id     TEXT PRIMARY KEY,
                task_type   TEXT NOT NULL DEFAULT 'default',
                employee    TEXT NOT NULL DEFAULT '',
                status      TEXT NOT NULL DEFAULT 'waiting',
                due_date    TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                detail      TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_delay_status ON delay_queue(status, task_type);
            """
        )
        self.conn.commit()

    def _now(self) -> str:
        return now_local(self.cfg).strftime("%Y-%m-%d %H:%M:%S")

    # ---------- 幂等账本 ----------
    def get_status(self, instance_id: str) -> str:
        row = self.conn.execute(
            "SELECT status FROM processed WHERE instance_id=?", (instance_id,)
        ).fetchone()
        return row["status"] if row else ""

    def is_done(self, instance_id: str) -> bool:
        return self.get_status(instance_id) == "done"

    def is_account_done(self, instance_id: str) -> bool:
        return self.get_status(instance_id) == "account_done"

    def is_skipped(self, instance_id: str) -> bool:
        return self.get_status(instance_id) == "skipped"

    def mark(self, instance_id: str, status: str, detail: Any = None) -> None:
        now = self._now()
        self.conn.execute(
            """INSERT INTO processed(instance_id, status, detail, created_at, updated_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(instance_id) DO UPDATE SET
                 status=excluded.status, detail=excluded.detail, updated_at=excluded.updated_at""",
            (instance_id, status, _dumps(detail), now, now),
        )
        self.conn.commit()

    def processed_stats(self) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM processed GROUP BY status"
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ---------- 通用延迟队列 ----------
    def enqueue_delay(
        self, task_id: str, *, task_type: str = "default", employee: str = "",
        due_date: str = "", detail: Any = None,
    ) -> None:
        now = self._now()
        self.conn.execute(
            """INSERT INTO delay_queue(task_id, task_type, employee, status, due_date,
                                        created_at, updated_at, detail)
               VALUES(?, ?, ?, 'waiting', ?, ?, ?, ?)
               ON CONFLICT(task_id) DO UPDATE SET
                 due_date=excluded.due_date, updated_at=excluded.updated_at,
                 detail=excluded.detail""",
            (task_id, task_type, employee, due_date, now, now, _dumps(detail)),
        )
        self.conn.commit()

    def get_delay(self, task_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM delay_queue WHERE task_id=?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def waiting_delays(self, task_type: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM delay_queue WHERE status='waiting'"
        params: list[Any] = []
        if task_type:
            sql += " AND task_type=?"
            params.append(task_type)
        sql += " ORDER BY created_at ASC"
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def update_delay(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = self._now()
        if "detail" in fields:
            fields["detail"] = _dumps(fields["detail"])
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(
            f"UPDATE delay_queue SET {cols} WHERE task_id=?",
            (*fields.values(), task_id),
        )
        self.conn.commit()

    def delete_delay(self, task_id: str) -> None:
        self.conn.execute("DELETE FROM delay_queue WHERE task_id=?", (task_id,))
        self.conn.commit()

    def delay_stats(self) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT status, task_type, COUNT(*) AS n FROM delay_queue GROUP BY status, task_type"
        ).fetchall()
        return {f"{r['status']}:{r['task_type']}": r["n"] for r in rows}

    def delay_items(self, status: str = "waiting", limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM delay_queue WHERE status=? ORDER BY created_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 运行期设置 ----------
    def get_settings(self) -> dict[str, Any]:
        rows = self.conn.execute("SELECT key, value FROM settings").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except (ValueError, TypeError):
                out[r["key"]] = r["value"]
        return out

    def save_settings(self, values: dict[str, Any], *, merge: bool = True) -> None:
        if not merge:
            self.conn.execute("DELETE FROM settings")
        now = self._now()
        for key, value in (values or {}).items():
            self.conn.execute(
                """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                 updated_at=excluded.updated_at""",
                (key, json.dumps(value, ensure_ascii=False, default=str), now),
            )
        self.conn.commit()

    def reset_settings(self) -> None:
        self.conn.execute("DELETE FROM settings")
        self.conn.commit()

    # ---------- 审计与事件 ----------
    def audit(self, action: str, result: str, instance_id: str = "", detail: Any = None) -> None:
        self.conn.execute(
            "INSERT INTO audit(ts, instance_id, action, result, detail) VALUES(?, ?, ?, ?, ?)",
            (self._now(), instance_id, action, result, _dumps(detail)),
        )
        self.conn.commit()

    def record_event(
        self, action: str, result: str, *, instance_id: str = "", applicant: str = "",
        username: str = "", email: str = "", group_name: str = "", expire_date: str = "",
        message: str = "", detail: Any = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO events(ts, instance_id, applicant, username, email,
                                  group_name, expire_date, action, result, message, detail)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (self._now(), instance_id, applicant, username, email, group_name,
             expire_date, action, result, message, _dumps(detail)),
        )
        self.conn.commit()

    def query_events(
        self, *, start: str = "", end: str = "", result: str = "",
        action: str = "", q: str = "", limit: int = 200, offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if start:
            clauses.append("ts >= ?")
            params.append(start)
        if end:
            clauses.append("ts <= ?")
            params.append(end)
        if result:
            clauses.append("result = ?")
            params.append(result)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if q:
            clauses.append("(applicant LIKE ? OR username LIKE ? OR message LIKE ? OR instance_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(limit, 2000)), max(0, offset)])
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def event_stats(self, since: str = "") -> dict[str, Any]:
        where = "WHERE ts >= ?" if since else ""
        params = [since] if since else []
        rows = self.conn.execute(
            f"SELECT action, result, COUNT(*) AS n FROM events {where} GROUP BY action, result",
            params,
        ).fetchall()
        return {
            "total": sum(r["n"] for r in rows),
            "by_action": {r["action"]: r["n"] for r in rows},
            "by_result": {r["result"]: r["n"] for r in rows},
        }

    def event_trend(self, days: int = 7) -> list[dict[str, Any]]:
        start = (now_local(self.cfg).date() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        rows = self.conn.execute(
            "SELECT substr(ts, 1, 10) AS day, COUNT(*) AS n FROM events "
            "WHERE ts >= ? GROUP BY day ORDER BY day",
            (start,),
        ).fetchall()
        return [dict(r) for r in rows]

    def event_breakdown(self, days: int = 7) -> dict[str, Any]:
        start = (now_local(self.cfg).date() - timedelta(days=days - 1)).strftime("%Y-%m-%d")

        def top(col: str, limit: int = 8) -> list[dict[str, Any]]:
            rows = self.conn.execute(
                f"SELECT {col} AS name, COUNT(*) AS n FROM events WHERE ts >= ? "
                f"AND {col} != '' GROUP BY {col} ORDER BY n DESC LIMIT ?",
                (start, limit),
            ).fetchall()
            return [dict(r) for r in rows]

        return {
            "applicant": top("applicant"),
            "group_name": top("group_name"),
            "action": top("action"),
        }

    def close(self) -> None:
        self.conn.close()
