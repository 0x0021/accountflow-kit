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
import re
import subprocess
import threading
import time
from typing import Any

from core.cards import Card, badge, card_from_markdown
from core.contracts import Notifier, Outcome, WorkItem, WorkSource
from core.reaper import ORPHAN_REAPER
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
        # 卡片通知本地去重账本（StateStore）；未注入时退化为进程内集合
        self.notify_store: Any = None
        self._notified_mem: set[str] = set()

    def run(self, args: list[str], *, dry_run: bool = False) -> Any:
        cmd = [self.binary, *args]
        if dry_run:
            cmd.append("--dry-run")
        cmd += ["-f", "json", "-y"]
        log.debug("执行 dws: %s", " ".join(args))
        started = time.monotonic()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
        except FileNotFoundError as exc:
            raise DwsError(f"找不到 dws 可执行文件: {self.binary}") from exc
        try:
            out, err = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            raise DwsError(f"dws 命令超时: {' '.join(args)}") from exc
        # 后台孤儿回收线程可能已抢先 waitpid 该子进程；补回退出码，避免误判命令失败。
        if proc.returncode is None:
            rc = ORPHAN_REAPER.take(proc.pid)
            if rc is not None:
                proc.returncode = rc
        out = (out or "").strip()
        log.debug("dws 完成 (%.0fms): %s", (time.monotonic() - started) * 1000, " ".join(args))
        if proc.returncode != 0:
            if out:
                try:
                    payload = json.loads(out)
                    if isinstance(payload, dict) and (payload.get("ok") is False or payload.get("error")):
                        return payload
                except json.JSONDecodeError:
                    pass
            raise DwsError(f"dws 失败(exit={proc.returncode}): {' '.join(args)}\n{(err or '')[:400]}")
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

    # ---------- 卡片通知发送（A2UI） ----------
    @staticmethod
    def _find_biz_id(payload: Any) -> str:
        """从 dws 返回 JSON 里递归找 bizId（+messages-send 结果嵌在 result.result）。"""
        if isinstance(payload, dict):
            value = payload.get("bizId")
            if isinstance(value, str) and value:
                return value
            for item in payload.values():
                found = DwsClient._find_biz_id(item)
                if found:
                    return found
        elif isinstance(payload, list):
            for item in payload:
                found = DwsClient._find_biz_id(item)
                if found:
                    return found
        return ""

    def _notification_sent(self, key: str) -> bool:
        store = self.notify_store
        if store is not None and hasattr(store, "notification_sent"):
            try:
                return bool(store.notification_sent(key))
            except Exception as exc:  # noqa: BLE001 - 账本异常不影响发送
                log.warning("通知去重账本查询失败 key=%s: %s", key, exc)
        return key in self._notified_mem

    def _mark_notification(self, key: str) -> None:
        store = self.notify_store
        if store is not None and hasattr(store, "mark_notification"):
            try:
                store.mark_notification(key)
                return
            except Exception as exc:  # noqa: BLE001 - 账本异常不影响发送
                log.warning("通知去重账本写入失败 key=%s: %s", key, exc)
        self._notified_mem.add(key)

    def _send_card_uid(self, uid: str, card: Card) -> bool:
        """向单个 userId 发送 A2UI 卡片：创建（PROCESSING）后立即 FINISH 完结。"""
        try:
            content = json.dumps(
                [json.dumps(m, ensure_ascii=False) for m in card.messages],
                ensure_ascii=False,
            )
            payload = self.run([
                "chat", "+messages-send",
                "--as", "user",
                "--user", uid,
                "--a2ui-messages", content,
                "--card-summary", card.summary or card.title or "通知",
            ])
            if not self.ok(payload):
                log.warning("卡片通知创建失败 uid=%s: %s", uid, str(payload)[:300])
                return False
            biz_id = self._find_biz_id(payload)
            if not biz_id:
                log.warning("卡片通知创建未返回 bizId uid=%s: %s", uid, str(payload)[:300])
                return False
            delta = json.dumps(
                [json.dumps(m, ensure_ascii=False) for m in card.delta],
                ensure_ascii=False,
            )
            annotations = json.dumps([{
                "surfaceId": card.surface_id,
                "componentId": card.artifact_id,
                "type": "artifact",
            }], ensure_ascii=False)
            upd = self.run([
                "chat", "message", "update-a2ui-card",
                "--biz-id", biz_id,
                "--flow-status", "FINISH",
                "--content", delta,
                "--a2ui-annotations", annotations,
            ])
            if not self.ok(upd):
                log.warning("卡片通知完结失败 uid=%s bizId=%s: %s",
                            uid, biz_id, str(upd)[:300])
                return False
            log.info("卡片通知已发送 uid=%s title=%s bizId=%s", uid, card.title, biz_id)
            return True
        except DwsError as exc:
            log.warning("卡片通知发送异常 uid=%s: %s", uid, exc)
            return False

    def send_dm(self, user_id: str, markdown: str, *, idempotency_key: str = "",
                card: Card | None = None) -> bool:
        if card is not None:
            dedupe_key = f"card:{idempotency_key}:{user_id}" if idempotency_key else ""
            if dedupe_key and self._notification_sent(dedupe_key):
                log.info("卡片通知已发送过，跳过 uid=%s key=%s", user_id, idempotency_key)
                return True
            if not self._send_card_uid(user_id, card):
                return False
            if dedupe_key:
                self._mark_notification(dedupe_key)
            return True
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
        status, theme = badge(res)
        card = card_from_markdown(
            f"{outcome.instance_id}|{outcome.action}|{res}", text,
            status=status, theme=theme,
            summary=f"{outcome.action or '账号维护'}：{status}",
        )
        ok = False
        for uid in [u.strip() for u in str(users).split(",") if u.strip()]:
            if self.dws.send_dm(
                uid, text,
                idempotency_key=f"notify-{outcome.instance_id}-{outcome.action}-{res}",
                card=card,
            ):
                ok = True
        return ok


def build(cfg: Any) -> tuple[Any, Any, Any, dict[str, Any]]:
    """main.py 装配入口；services 里可追加插件所需的业务客户端。"""
    dws = DwsClient(
        binary=str(cfg.get("adapter.dws_bin", "dws")),
        timeout=int(cfg.get("app.request_timeout", 20)) * 3,
    )
    return DingTalkWorkSource(dws), DingTalkApprovalSink(dws), DingTalkNotifier(dws), {"dws": dws}


class DwsAuthProbe:
    """dws 登录态探测与设备流登录引导，供 Web 控制台展示。

    登录态文件由 dws CLI 维护（容器内挂载登录态目录）；这里只调用
    ``auth status`` 与 ``auth login --device``，不接触任何 token 或凭据。
    """

    name = "dws"
    label = "钉钉 CLI 登录态"
    LOGIN_TIMEOUT = 600

    def __init__(self, binary: str = "dws", timeout: int = 60) -> None:
        self.binary = binary
        self.timeout = timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._started = 0.0
        self._session: dict[str, Any] = {"state": "idle", "message": ""}

    def _client(self, cfg: Any) -> DwsClient:
        return DwsClient(
            binary=str(cfg.get("adapter.dws_bin", self.binary)),
            timeout=int(cfg.get("app.request_timeout", 20)) * 3,
        )

    def status(self, cfg: Any) -> dict[str, Any]:
        base = {
            "ok": False, "state": "expired", "message": "",
            "expires_at": "", "user": "", "org": "",
            "login_hint": "点击「在此登录」获取设备码，用钉钉打开验证页完成授权；登录态自动写回挂载目录。",
        }
        try:
            payload = self._client(cfg).run(["auth", "status"])
        except (DwsError, FileNotFoundError) as exc:
            msg = str(exc)
            base["state"] = "missing" if "找不到 dws" in msg else "error"
            base["message"] = "未检测到 dws 登录态，请在此登录" if base["state"] == "missing" else f"登录态检查失败: {msg[:200]}"
            return base
        data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        # 格式/结构异常 ≠ 登录态过期：报 error 才不会误导运维去白折腾一次重新登录
        known = {"token_valid", "authenticated", "success", "refresh_token_valid"}
        if not isinstance(data, dict) or not (known & set(data)):
            base["state"] = "error"
            base["message"] = "登录态返回格式异常，请在此重新登录"
            return base
        authed = bool(data.get("authenticated") or data.get("success"))
        token_valid = bool(data.get("token_valid"))
        refresh_valid = bool(data.get("refresh_token_valid", True))
        base["expires_at"] = str(data.get("expires_at") or "")
        base["user"] = str(data.get("user_name") or "")
        base["org"] = str(data.get("corp_name") or "")
        if token_valid:
            base.update(ok=True, state="ok", message="登录态正常")
        elif authed and refresh_valid:
            base.update(ok=True, state="refreshing", message="访问令牌待自动续期")
        else:
            base["message"] = "钉钉登录态已过期，请在此重新登录以恢复自动处理"
        return base

    def start_login(self, cfg: Any) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, **self._session}
            binary = str(cfg.get("adapter.dws_bin", self.binary))
            cmd = [binary, "auth", "login", "--device", "-f", "json", "-y"]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "state": "failed", "message": f"无法启动登录: {exc}"}
            self._proc = proc
            self._started = time.monotonic()
            self._session = {
                "state": "pending", "message": "正在申请设备码…",
                "user_code": "", "verification_url": "",
            }
            threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
            return {"ok": True, **self._session}

    def login_result(self, cfg: Any) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                if time.monotonic() - self._started > self.LOGIN_TIMEOUT:
                    proc.terminate()
                    self._session = {"state": "failed", "message": "登录超时，请重新发起"}
            return dict(self._session)

    def _watch(self, proc: subprocess.Popen[str]) -> None:
        self._pump(proc)
        try:
            rc = proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            rc = -1
        if rc is None:
            rc = ORPHAN_REAPER.take(proc.pid)
        with self._lock:
            if rc == 0:
                self._session = {"state": "ok", "message": "登录成功，登录态已更新，下一轮自动恢复"}
            elif self._session.get("state") == "pending":
                self._session = {"state": "failed", "message": "登录未完成，请重新发起"}
            self._proc = None

    def _pump(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in iter(proc.stdout.readline, ""):
            line = line.strip()
            if not line:
                continue
            code, url = "", ""
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    flat = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                    code = str(flat.get("user_code") or flat.get("userCode") or flat.get("code") or "")
                    url = str(flat.get("verification_url") or flat.get("verification_uri")
                              or flat.get("verificationUri") or flat.get("url") or "")
            except (ValueError, TypeError):
                pass
            if not url:
                m = re.search(r"https?://[^\s\"'<>)]+", line)
                if m:
                    url = m.group(0).rstrip(".,;")
            if not code:
                m = re.search(r"(?:user[_\s-]?code|设备码|验证码)[^\w]{0,8}([A-Za-z0-9-]{4,24})", line, re.I)
                if m:
                    code = m.group(1)
            if code or url:
                with self._lock:
                    self._session.update(
                        state="pending", message="请在钉钉打开验证页并确认授权",
                        user_code=code or self._session.get("user_code", ""),
                        verification_url=url or self._session.get("verification_url", ""),
                    )
            log.info("dws 登录引导输出: %s", line[:200])


DEPENDENCY_PROBES: dict[str, Any] = {"dws": DwsAuthProbe()}
