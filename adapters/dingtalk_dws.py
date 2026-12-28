"""钉钉 / dws CLI 适配器（已脱敏参考实现）。

实现 WorkSource + ApprovalSink + Notifier 三个协议。dws 的 token 由 CLI 自续期，
本程序不碰 OAuth；容器内挂载 dws 二进制与登录态目录即可。

实测契约（接入其它 OA 时留意同类坑）
------------------------------------
1. ``oa +list-pending`` 用 epoch 毫秒；``oa approval list-pending`` 用 ISO 时间，
   两者语义不同，不要混用。
2. ``+list-pending`` 单页 --limit 最大 20（超过可能报参数错误），需分页累计。
3. 待办列表常只带 instance_id，表单字段必须 lazy 调用 ``approval detail`` 获取。
4. 同意审批要挑 ``detail.tasks[]`` 中 RUNNING + NONE + 当前 userId 的任务，
   可能有多个须全部同意；只取第一个会对他人已完成任务重复同意。
5. 发起人字段在部分版本返回 ``originatorUserid``（小写 d），需兼容两种拼写。
6. 钉钉 markdown 仅支持 **加粗**、`行内代码`、`- ` 列表、`[文字](url)`；
   动态值（账号/密码/邮箱/日期）用反引号包裹，防 @ 与 * 被误解析。
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
from typing import Any

from core.contracts import Notifier, Outcome, WorkItem, WorkSource
from core.timeutil import bounds_ms

log = logging.getLogger(__name__)


class DwsError(RuntimeError):
    pass


class DwsClient:
    """dws CLI 的薄封装：统一 JSON 解析、超时与错误。"""

    def __init__(self, binary: str = "dws", timeout: int = 60) -> None:
        self.binary = binary
        self.timeout = timeout
        self._me_id = ""

    def run(self, args: list[str], *, dry_run: bool = False) -> Any:
        cmd = [self.binary, *args]
        if dry_run:
            cmd.append("--dry-run")
        cmd += ["-f", "json", "-y"]
        log.info("执行 dws: %s", " ".join(args))
        started = time.monotonic()
        try:
            proc = subprocess.run(cmd, check=False, capture_output=True,
                                  text=True, timeout=self.timeout)
        except FileNotFoundError as exc:
            raise DwsError(f"找不到 dws 可执行文件: {self.binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise DwsError(f"dws 命令超时: {' '.join(args)}") from exc
        out = proc.stdout.strip()
        log.debug("dws 完成 (%.0fms): %s", (time.monotonic() - started) * 1000, " ".join(args))
        if proc.returncode != 0:
            if out:
                try:
                    payload = json.loads(out)
                    if isinstance(payload, dict) and (payload.get("ok") is False or payload.get("error")):
                        return payload
                except json.JSONDecodeError:
                    pass
            raise DwsError(f"dws 失败(exit={proc.returncode}): {' '.join(args)}\n{proc.stderr[:400]}")
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise DwsError(f"dws 返回非 JSON: {out[:300]}") from exc

    @staticmethod
    def ok(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        return payload.get("ok") is not False and payload.get("success") is not False

    def current_user_id(self) -> str:
        if not self._me_id:
            payload = self.run(["contact", "+me"])
            self._me_id = str((payload.get("data") or {}).get("userId") or "")
        return self._me_id

    def list_pending(self, process_code: str, start_ms: int, end_ms: int,
                     limit: int = 100) -> list[WorkItem]:
        items: list[WorkItem] = []
        page = 1
        while len(items) < limit:
            payload = self.run([
                "oa", "+list-pending", "--start", str(start_ms), "--end", str(end_ms),
                "--process-code", process_code, "--page", str(page), "--limit", "20",
            ])
            if not self.ok(payload):
                raise DwsError(f"list-pending 返回失败: {str(payload)[:300]}")
            batch = (payload.get("data") or {}).get("instances") or []
            for v in batch:
                if not isinstance(v, dict) or not v.get("processInstanceId"):
                    continue
                items.append(WorkItem(
                    instance_id=str(v["processInstanceId"]),
                    title=str(v.get("title") or ""),
                    originator_id=str(v.get("originatorId") or ""),
                    originator_name=str(v.get("originatorName") or ""),
                    source="oa",
                    raw={"create_time_ms": v.get("processCreateTime")},
                ))
            if len(batch) < 20:
                break
            page += 1
        return items[:limit]

    def get_detail(self, instance_id: str) -> dict[str, Any]:
        payload = self.run(["oa", "approval", "detail", "--instance-id", instance_id])
        if not self.ok(payload):
            raise DwsError(f"detail 返回失败: {str(payload)[:300]}")
        result = payload.get("result") or {}
        fields = {
            str(f["id"]): f
            for f in (result.get("formValueVOS") or [])
            if isinstance(f, dict) and f.get("id")
        }
        return {
            "fields": fields,
            "originator_id": str(result.get("originatorUserid")
                                 or result.get("originatorUserId") or ""),
            "raw": result,
        }

    def get_own_task_ids(self, instance_id: str) -> list[str]:
        """严格只取当前用户仍 RUNNING+NONE 的 taskId（不回退他人任务）。"""
        detail = self.get_detail(instance_id)
        tasks = (detail.get("raw") or {}).get("tasks") or []
        me = self.current_user_id()
        if not me:
            return []
        return [
            str(t["taskId"]) for t in tasks
            if isinstance(t, dict) and t.get("taskId")
            and str(t.get("taskStatus") or "").upper() in ("RUNNING", "PROCESSING", "TODO", "PENDING")
            and str(t.get("taskResult") or "").upper() in ("NONE", "")
            and str(t.get("userId") or "") == me
        ]

    def approve(self, instance_id: str, task_id: str, remark: str) -> bool:
        payload = self.run([
            "oa", "approval", "approve", "--instance-id", instance_id,
            "--task-id", task_id, "--remark", remark,
        ])
        return self.ok(payload)

    def send_dm(self, user_id: str, markdown: str, *, idempotency_key: str = "") -> bool:
        args = ["chat", "+messages-send", "--as", "user", "--user", user_id,
                "--markdown", "--message", markdown]
        if idempotency_key:
            args += ["--idempotency-key", idempotency_key]
        payload = self.run(args)
        return self.ok(payload)


class DingTalkWorkSource:
    """按 config.yaml 的 adapter.process_codes 拉取 OA 待办。"""

    name = "dingtalk_dws"

    def __init__(self, dws: DwsClient) -> None:
        self.dws = dws

    def fetch(self, cfg: Any) -> list[WorkItem]:
        codes = cfg.get("adapter.process_codes", []) or []
        if isinstance(codes, str):
            codes = [codes]
        if not codes:
            raise ValueError("adapter.process_codes 未配置")
        start_ms, end_ms = bounds_ms(cfg)
        seen: set[str] = set()
        out: list[WorkItem] = []
        for code in codes:
            for item in self.dws.list_pending(str(code), start_ms, end_ms):
                if item.instance_id not in seen:
                    seen.add(item.instance_id)
                    out.append(item)
        log.info("拉取 OA 待办 %d 条", len(out))
        return out

    def get_detail(self, item: WorkItem, cfg: Any) -> dict[str, Any]:
        return self.dws.get_detail(item.instance_id)


class DingTalkApprovalSink:
    """动作成功后同意当前用户的所有 RUNNING 审批节点。"""

    name = "dingtalk_dws"

    def __init__(self, dws: DwsClient) -> None:
        self.dws = dws

    def approve(self, item: WorkItem, remark: str, cfg: Any) -> list[str]:
        ids = self.dws.get_own_task_ids(item.instance_id)
        done: list[str] = []
        for tid in ids:
            if self.dws.approve(item.instance_id, tid, remark):
                done.append(tid)
        return done


class DingTalkNotifier:
    """把 Outcome 以钉钉单聊 Markdown 发给管理员（可选再发申请人）。"""

    name = "dingtalk_dws"

    def __init__(self, dws: DwsClient) -> None:
        self.dws = dws

    def send(self, outcome: Outcome, cfg: Any) -> bool:
        if not bool(cfg.get("notification.enabled", True)):
            return False
        res = outcome.result
        if res == "skipped" and not bool(cfg.get("notification.on_skip", False)):
            return False
        if res in ("ok", "preview") and not bool(cfg.get("notification.on_success", True)):
            return False
        if res == "failed" and not bool(cfg.get("notification.on_failure", True)):
            return False
        if bool(cfg.get("app.dry_run", True)) and res != "failed" \
                and not bool(cfg.get("notification.notify_dry_run", False)):
            return False
        users = cfg.get("notification.user_ids", "") or cfg.get("notification.user_id", "")
        if not users:
            return False
        text = (f"**【{outcome.action or '账号维护'}】{res}**\n\n"
                f"- 申请人：{outcome.applicant or '—'}\n"
                f"- 账号：`{outcome.username or '—'}`\n"
                f"- 说明：{outcome.message or '—'}\n"
                f"- 工单：`{outcome.instance_id}`")
        ok = False
        for uid in [u.strip() for u in str(users).split(",") if u.strip()]:
            if self.dws.send_dm(uid, text, idempotency_key=f"notify-{outcome.instance_id}-{outcome.action}-{res}"):
                ok = True
        return ok


def build(cfg: Any) -> tuple[Any, Any, Any, dict[str, Any]]:
    """main.py 装配入口；services 里可追加插件所需的业务客户端。"""
    dws = DwsClient(
        binary=str(cfg.get("adapter.dws_bin", "dws")),
        timeout=int(cfg.get("app.request_timeout", 20)) * 3,
    )
    return DingTalkWorkSource(dws), DingTalkApprovalSink(dws), DingTalkNotifier(dws), {"dws": dws}
