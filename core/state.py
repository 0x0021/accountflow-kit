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

# 事件 detail 中不回显到控制台的敏感字段（DB 原样保留，仅供审计留痕）
_SECRET_DETAIL_KEYS = frozenset({"initial_password", "password", "otp_secret", "pin_code"})


def _mask_detail_secrets(raw: Any) -> Any:
    """把事件 detail JSON 里的凭据类字段脱敏成 ***（只影响查询视图，不改库）。"""
    if not raw:
        return raw
    try:
        obj = json.loads(str(raw))
    except (ValueError, TypeError):
        return raw
    if not isinstance(obj, (dict, list)):
        return raw
    changed = False

    def scrub(node: Any) -> None:
        nonlocal changed
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k in _SECRET_DETAIL_KEYS and v:
                    node[k] = "***"
                    changed = True
                elif isinstance(v, (dict, list)):
                    scrub(v)
        elif isinstance(node, list):
            for v in node:
                if isinstance(v, (dict, list)):
                    scrub(v)

    scrub(obj)
    return json.dumps(obj, ensure_ascii=False) if changed else raw


# 失败重试退避档位（分钟）。越往后越慢，最后一档封顶。
#
# 为什么需要退避：failed 不是终态，Engine 每轮都会把整条链路重跑一遍
# （重新查通讯录、重新拉全员列表、重新查各系统、重新试审批、重新发通知）。
# 像「重名冲突」这种必须人工核实的失败，短期内不会自愈，却能每 2 分钟
# 把所有外部接口和通知渠道反复打一遍——实测一个离职单 41 分钟重跑 19 轮，
# 控制台刷出 19 条一模一样的失败事件。
# 退避既压住接口消耗，又保留「条件变化后自动恢复」的能力。
RETRY_BACKOFF_MINUTES = (2, 5, 15, 30, 60, 120, 240)

# 「需要关注」通用视图：只列未终结的失败/等待事件，支持人工闭环与恢复。
# 与 processed 业务账本彻底隔离，闭环只影响视图，不改工单状态、不触发外部动作。
WATCH_RESULTS = ("failed", "waiting")
TERMINAL_RESULTS = frozenset({"ok", "skipped", "account_done"})
TERMINAL_PROCESSED = frozenset({"done", "skipped", "account_done"})

# 「待人工 failed」动态过期口径：退避结束后超过 24 小时仍无活动，或总龄超过 7 天，
# 说明工单已不再重试，不再计入待人工（只影响视图统计，不动 processed 账本）。
FAILED_STALE_AFTER_DUE_HOURS = 24
FAILED_MAX_AGE_DAYS = 7


def watch_key(ev: dict[str, Any]) -> str:
    """稳定视图键：同工单 + 同动作组共用，人工闭环后不再出现。"""
    thread = str(ev.get("instance_id") or "").strip()
    if not thread:
        thread = "n:" + str(ev.get("applicant") or ev.get("username") or ev.get("id") or "")
    group = str(ev.get("action") or "").split("+")[0].split("_")[0]
    return f"{thread}|{group}"


def _parse_ts(raw: Any) -> datetime | None:
    """解析账本时间戳（兼容带/不带时区的 ISO 字符串）。"""
    try:
        dt = datetime.fromisoformat(str(raw or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=now_local().tzinfo)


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
            CREATE TABLE IF NOT EXISTS watch_dismissed (
                key          TEXT PRIMARY KEY,
                title        TEXT NOT NULL DEFAULT '',
                dismissed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                key          TEXT PRIMARY KEY,
                ts           TEXT NOT NULL
            );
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
        """工单状态分布；failed 只统计仍待人工的活跃条目。

        已在「需要关注」里人工闭环，或退避到期后超过 24 小时无活动、
        总龄超过 7 天的失败，均不计入待人工（视图过滤，不改账本）。
        """
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM processed GROUP BY status"
        ).fetchall()
        out = {r["status"]: r["n"] for r in rows}
        if not out.get("failed"):
            return out
        dismissed = {
            str(r[0] or "").split("|", 1)[0]
            for r in self.conn.execute("SELECT key FROM watch_dismissed")
        }
        now = now_local()
        active = 0
        for row in self.conn.execute(
            "SELECT instance_id, updated_at, next_retry_at FROM processed "
            "WHERE status='failed'"
        ):
            if str(row["instance_id"] or "") in dismissed:
                continue
            updated = _parse_ts(row["updated_at"])
            due = _parse_ts(row["next_retry_at"]) or updated
            if (updated and (now - updated) > timedelta(days=FAILED_MAX_AGE_DAYS)
                    or due and (now - due) > timedelta(hours=FAILED_STALE_AFTER_DUE_HOURS)):
                continue
            active += 1
        if active:
            out["failed"] = active
        else:
            out.pop("failed", None)
        return out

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

    # ---------- 卡片通知去重（A2UI 不支持幂等键，改由本地账本兜底） ----------
    def notification_sent(self, key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE key=? LIMIT 1", (key,)
        ).fetchone()
        return row is not None

    def mark_notification(self, key: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO notifications(key, ts) VALUES(?, ?)",
            (key, self._now()),
        )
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
        out = [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        if result == "waiting":
            # waiting 是中间态：后续已有终态事件 / 账本或延迟队列已终结的单，
            # 不能再出现在「结果=等待中」里（否则办完的单永远挂在等待里）。
            stale = self._stale_waiting_ids(out)
            out = [r for r in out if int(r.get("id") or 0) not in stale]
        for row in out:
            row["detail"] = _mask_detail_secrets(row.get("detail"))
        return out

    def _stale_waiting_ids(self, rows: list[dict[str, Any]]) -> set[int]:
        """已终结的 waiting 事件 id（同实例后续有非 waiting 事件 / 账本或队列已终结）。"""
        waiting = {
            int(r["id"]): r
            for r in rows if r.get("result") == "waiting" and r.get("id") is not None
        }
        by_iid: dict[str, list[int]] = {}
        for rid, row in waiting.items():
            iid = str(row.get("instance_id") or "")
            if iid:
                by_iid.setdefault(iid, []).append(rid)
        if not by_iid:
            return set()
        keys = tuple(sorted(by_iid))
        ph = ",".join("?" for _ in keys)
        stale: set[int] = set()
        for row in self.conn.execute(
            f"SELECT id, ts, instance_id FROM events WHERE instance_id IN ({ph}) "
            "AND result != 'waiting'",
            keys,
        ):
            # 只认「之后」的非 waiting 事件：旧失败事件不能被当作已取代新等待
            later = (str(row["ts"] or ""), int(row["id"] or 0))
            for rid in by_iid.get(str(row["instance_id"] or ""), []):
                w = waiting[rid]
                if later > (str(w.get("ts") or ""), rid):
                    stale.add(rid)
        term = sorted(TERMINAL_PROCESSED)
        for (iid,) in self.conn.execute(
            f"SELECT instance_id FROM processed WHERE instance_id IN ({ph}) "
            f"AND status IN ({','.join('?' for _ in term)})",
            (*keys, *term),
        ):
            stale.update(by_iid.get(str(iid or ""), []))
        for (tid,) in self.conn.execute(
            f"SELECT task_id FROM delay_queue WHERE task_id IN ({ph}) "
            "AND status != 'waiting'",
            keys,
        ):
            stale.update(by_iid.get(str(tid or ""), []))
        return stale

    def watch_items(self, limit: int = 6) -> list[dict[str, Any]]:
        """首页「需要关注」：仍未终结、也未被人工闭环的失败/等待事件。

        过滤三类过时噪声：
        1. 同工单在 processed 账本已终结（done / skipped / account_done）
        2. 同工单在 delay_queue 已终结
        3. 同视图键在此事件之后已有终态事件（如等待后已成功建号）
        4. 人工点过「闭环」的键（另存 watch_dismissed，可恢复）
        """
        settled = {
            str(r[0] or "") for r in self.conn.execute(
                "SELECT instance_id FROM processed WHERE status IN (?, ?, ?)",
                tuple(sorted(TERMINAL_PROCESSED)),
            )
        } | {
            str(r[0] or "") for r in self.conn.execute(
                "SELECT task_id FROM delay_queue WHERE status IN ('done', 'skipped')"
            )
        }
        settled.discard("")
        dismissed = {r[0] for r in self.conn.execute("SELECT key FROM watch_dismissed")}
        out: list[dict[str, Any]] = []
        terminal_by_key: dict[str, int] = {}
        # query_events 按 id DESC：先遇到的终态必然晚于后面的中间态
        for ev in self.query_events(limit=500):
            key = watch_key(ev)
            if ev.get("result") in TERMINAL_RESULTS:
                terminal_by_key.setdefault(key, int(ev.get("id") or 0))
                continue
            if ev.get("result") not in WATCH_RESULTS or key in dismissed:
                continue
            if str(ev.get("instance_id") or "") in settled:
                continue
            if terminal_by_key.get(key, -1) > int(ev.get("id") or 0):
                continue
            ev["watch_key"] = key
            ev["thread_key"] = str(ev.get("instance_id") or "") or key.split("|")[0]
            out.append(ev)
            if len(out) >= max(1, min(int(limit), 50)):
                break
        return out

    def dismiss_watch(self, key: str, title: str = "") -> bool:
        """人工闭环「需要关注」条目（只写视图表，不动 processed 账本）。"""
        key = str(key or "").strip()
        if not key or len(key) > 300:
            return False
        self.conn.execute(
            "INSERT OR REPLACE INTO watch_dismissed (key, title, dismissed_at) VALUES (?, ?, ?)",
            (key, str(title or "")[:300], now_local(self.cfg).strftime("%Y-%m-%d %H:%M:%S")),
        )
        self.conn.commit()
        return True

    def restore_watch(self, key: str) -> None:
        """恢复误闭环的条目。"""
        self.conn.execute(
            "DELETE FROM watch_dismissed WHERE key = ?", (str(key or "").strip(),)
        )
        self.conn.commit()

    def dismissed_watch(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT key, title, dismissed_at FROM watch_dismissed "
            "ORDER BY dismissed_at DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [dict(r) for r in rows]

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
