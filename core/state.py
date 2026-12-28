"""SQLite 幂等账本、审计日志、事件与通用延迟队列。

表结构（全部业务无关）：
- processed    每条工单只处理一次：done / skipped / waiting / failed / account_done
               附带 retry_count / next_retry_at，failed 按失败次数退避后重试
- audit        简易审批审计
- events       结构化事件（Web 控制台数据源）
- settings     Web 运行期设置（不覆盖 config.yaml）
- delay_queue  通用延迟队列（入职等人进组织、离职等日期到期等，插件自行入队/推进）
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .timeutil import now_local

log = logging.getLogger(__name__)

# 失败重试退避档位（分钟）。越往后越慢，最后一档封顶。
#
# 为什么需要退避：failed 不是终态，Engine 每轮都会把整条链路重跑一遍
# （重新查通讯录、重新拉全员列表、重新查各系统、重新试审批、重新发通知）。
# 像「重名冲突」这种必须人工核实的失败，短期内不会自愈，却能每 2 分钟
# 把所有外部接口和通知渠道反复打一遍——实测一个离职单 41 分钟重跑 19 轮，
# 控制台刷出 19 条一模一样的失败事件。
# 退避既压住接口消耗，又保留「条件变化后自动恢复」的能力。
RETRY_BACKOFF_MINUTES = (2, 5, 15, 30, 60, 120, 240)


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
                updated_at  TEXT NOT NULL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT NOT NULL DEFAULT ''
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
        self._migrate_processed()
        self.conn.commit()

    def _migrate_processed(self) -> None:
        """老库兼容：processed 表补失败退避列（retry_count / next_retry_at）。"""
        cols = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(processed)").fetchall()
        }
        if "retry_count" not in cols:
            self.conn.execute(
                "ALTER TABLE processed ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
            )
        if "next_retry_at" not in cols:
            self.conn.execute(
                "ALTER TABLE processed ADD COLUMN next_retry_at TEXT NOT NULL DEFAULT ''"
            )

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
        """写幂等账本。

        - ``status="failed"`` 自动安排失败退避（等价于
          ``mark_failed(attempt=已失败次数+1)``），避免调用方直接
          ``mark(iid, "failed")`` 时退化成「每轮无脑重跑」。
        - 其余状态落终态时清零重试计数与退避时间。
        """
        if status == "failed":
            self.mark_failed(instance_id, detail, attempt=self.get_retry_count(instance_id) + 1)
            return
        now = self._now()
        self.conn.execute(
            """INSERT INTO processed(instance_id, status, detail, created_at, updated_at,
                                    retry_count, next_retry_at)
               VALUES(?, ?, ?, ?, ?, 0, '')
               ON CONFLICT(instance_id) DO UPDATE SET
                 status=excluded.status, detail=excluded.detail, updated_at=excluded.updated_at,
                 retry_count=0, next_retry_at=''""",
            (instance_id, status, _dumps(detail), now, now),
        )
        self.conn.commit()

    # ---------- 失败退避 ----------
    def get_retry_count(self, instance_id: str) -> int:
        """该实例已连续失败多少次（0=没失败过）。"""
        row = self.conn.execute(
            "SELECT retry_count FROM processed WHERE instance_id=?", (instance_id,)
        ).fetchone()
        return int(row["retry_count"]) if row else 0

    def retry_due(self, instance_id: str) -> bool:
        """失败退避是否已到期。

        没有退避记录（老数据 / 首次失败）视为到期，立即可重试。
        """
        row = self.conn.execute(
            "SELECT next_retry_at FROM processed WHERE instance_id=?", (instance_id,)
        ).fetchone()
        raw = str(row["next_retry_at"] or "") if row else ""
        if not raw:
            return True
        try:
            due = datetime.fromisoformat(raw)
        except ValueError:
            return True
        return now_local(self.cfg).replace(tzinfo=None) >= due

    def mark_failed(self, instance_id: str, detail: Any = None, attempt: int = 1) -> None:
        """记失败并安排退避重试。

        ``attempt`` 是本轮第几次尝试（1 起），决定退避档位：
        2 → 5 → 15 → 30 → 60 → 120 → 240 分钟封顶。
        落终态（done / skipped / waiting）会把计数清零。
        """
        now = now_local(self.cfg)
        idx = max(0, int(attempt) - 1)
        minutes = RETRY_BACKOFF_MINUTES[min(idx, len(RETRY_BACKOFF_MINUTES) - 1)]
        nxt = (now + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO processed(instance_id, status, detail, created_at, updated_at,
                                    retry_count, next_retry_at)
               VALUES(?, 'failed', ?, ?, ?, ?, ?)
               ON CONFLICT(instance_id) DO UPDATE SET
                 status='failed', detail=excluded.detail, updated_at=excluded.updated_at,
                 retry_count=excluded.retry_count, next_retry_at=excluded.next_retry_at""",
            (instance_id, _dumps(detail), now.strftime("%Y-%m-%d %H:%M:%S"),
             now.strftime("%Y-%m-%d %H:%M:%S"), max(1, int(attempt)), nxt),
        )
        self.conn.commit()
        log.info("失败退避 %s: 第 %s 次，%s 分钟后再试", instance_id, attempt, minutes)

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

    def has_event(
        self, instance_id: str, action: str, result: str, message: str = ""
    ) -> bool:
        """是否已记过完全相同的一条事件（同实例 + 同动作 + 同结果 + 同文案）。

        失败退避重试会产生一模一样的事件（同一句错误文案重复 N 遍），
        控制台时间线会被刷屏；用它做去重，只留首条，其余靠
        processed 的 retry_count 体现。
        """
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE instance_id=? AND action=? AND result=? "
            "AND message=? LIMIT 1",
            (instance_id, action, result, message),
        ).fetchone()
        return row is not None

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
