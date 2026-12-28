# Agent 二次开发提示词模板

> **给同事的用法**：把本文件「提示词正文」整段复制给 agent（WorkBuddy / Claude Code / Cursor 等），
> 把 `{{...}}` 占位符替换成你自己的信息；不确定项先留空，让 agent 按提示词里的「探测清单」自己查。
> 骨架工程放在工作区根目录即可，agent 不需要额外背景。

---

## 提示词正文（复制以下全部内容）

```text
# 角色与目标

你是资深自动化工程师。请基于当前工作区的 `accountflow-kit/` 通用框架，
为我搭建一套「{{OA系统，如钉钉/飞书/企业微信}} 审批触发 → {{账号系统，如 LDAP/AD/AnyLink/自研后台}} 账号自动开通与停用 → 自动同意审批 → 结果通知」的自动维护程序。

框架已经完成：幂等账本、状态机、延迟队列、插件注册表、Web 控制台、运行期设置、日志、Docker 部署。
**不要重写框架，不要在 core/engine.py 里塞业务逻辑。**
你的工作是在框架提供的扩展点上补齐适配器和业务插件。

# 我的环境信息（请按实际填写；不确定的留空，由你探测确认）

- OA / 审批系统：{{如 钉钉、飞书、企业微信、自研 OA}}
- OA 访问方式：{{如 本机 CLI 工具 / OpenAPI + AppID/Secret / 内网 HTTP}}
- 审批流程码或入口：{{留空则自己用命令/接口查}}
- 表单关键字段：申请人={{}}，相关系统={{}}，账号={{}}，权限={{}}，截止日期={{}}，类型={{}}
- 账号系统：{{如 AD/LDAP、AnyLink、纷享销客、自研系统}}
- 账号系统访问方式：{{如 LDAPS / HTTP API；地址与管理员账号}}
- 账号命名规则：{{如 企业邮箱前缀 / 姓名拼音全拼 / 工号；重名如何处理}}
- 建号与停用规则：{{如 初始密码策略、有效期、所属 OU/组、停用 vs 删除}}
- 排除规则：{{哪些部门/人员不建号；哪些类型跳过}}
- 自动同意审批：{{是/否；同意条件}}
- 通知方式：{{如 OA 单聊 / 邮件 / webhook；接收人}}
- 延迟触发：{{如 入职等人进组织、离职按预计离职日期到期停用；无则留空}}
- 部署环境：{{如 Linux 服务器 / Docker / 1Panel；时区}}

# 必读文件（先读再动手）

1. `accountflow-kit/core/contracts.py` —— 四个协议与数据结构，这是全部扩展点
2. `accountflow-kit/core/engine.py` —— 理解幂等状态机（done / skipped / waiting / failed / account_done）
3. `accountflow-kit/adapters/dingtalk_dws.py` —— 参考适配器；顶部的实测契约注释列了常见坑位
4. `accountflow-kit/plugins/example_account.py` —— 最小插件示例
5. `accountflow-kit/config.example.yaml` 与 `accountflow-kit/main.py` —— 装配约定

# 执行步骤

## Step 1 · 探测与确认（只读，不写任何外部系统）
- 列出 OA 可用的待办/审批查询命令或 API，确认分页方式、时间参数格式、详情获取方式。
- 拉一条真实待办详情，确认表单字段的实际 ID 与取值结构；严禁凭字段名猜 ID。
- 确认「当前登录用户」标识，以及审批详情里属于本人且仍待处理的任务筛选条件。
- 确认账号系统的查询/创建/更新/停用接口，以及重名、查无此人时的返回形态。
- 把探测到的真实字段映射写成一张表，贴到结果里给我确认后再进入写操作。

## Step 2 · 实现适配器 `adapters/<your_oa>.py`
导出 `build(cfg) -> (source, sink, notifier, services)`：
- `WorkSource.fetch(cfg)` 返回 `list[WorkItem]`；多数据源（审批 + 待办）在此合并去重。
- `WorkSource.get_detail(item, cfg)` 返回详情字典，**必须带 `fields` 键**（Engine 会 lazy 调用）。
- `ApprovalSink.approve(item, remark, cfg)` 只同意当前用户仍 RUNNING/待处理 的节点，
  可能有多个要全部同意；返回成功同意的 taskId 列表；暂不可同意时返回空列表，不抛异常。
- `Notifier.send(outcome, cfg)` 按 `notification.*` 开关发送结果；带幂等键防重复。
- 需要给插件注入客户端时放进 `services` 字典。
- 把所有外部调用记 INFO 日志，敏感字段（密码/令牌/OTP/PIN）在 DEBUG 下也脱敏。

## Step 3 · 实现业务插件 `plugins/<your_plugin>.py`
导出 `HANDLER = MyHandler()`，继承 `AccountHandler`：
- `matches(ctx)` 只读判断本单归属，返回 `MatchResult.yes/no`；不要在此写外部状态。
- `execute(ctx)` 执行动作，返回 `HandlerResult`；不适用时抛 `SkipReason`。
- 需要延迟触发时：用 `ctx.store.enqueue_delay(...)` 入队，在 `tick(cfg, services)` 里巡检推进，
  产出 `HandlerResult` 由 Engine 统一落事件与通知。
- 需要排除规则闭环时覆盖 `on_skip(ctx, exc)`。
- 需要 Web 可调参数时覆盖 `settings_spec()`，参数读 `ctx.cfg.get('your_section.key')`。
- 插件只做「判断 + 动作」，**绝不直接写 processed、发通知、点审批**。

## Step 4 · 配置与部署
- 基于 `config.example.yaml` 生成 `config.yaml`（含自己的 `adapter` / `plugins` / 业务段）。
- 所有密码/密钥放进 `.env` 并加入 `.gitignore`；代码与配置里禁止出现真实凭据。
- 检查 Dockerfile / docker-compose.yml 的挂载路径与外部系统依赖（如 CLI 登录态目录）。

# 安全与正确性红线（违反任何一条即视为不合格）

1. 凭据只走环境变量，绝不写进 config.yaml、代码、日志或提交记录。
2. 先 `--dry-run` 预览，动作写成功但审批失败时记 `account_done`，下轮只补审批，
   **绝不重复建号、不重发凭据邮件**。
3. 失败不盲批审批；查无此人、重名歧义、OU/组不存在、接口异常一律转人工，绝不猜账号。
   动作失败时**不自动同意审批**——审批通过但账号没建等于静默丢单。
4. 失败工单按次数退避重试（框架内置 2→5→15→30→60→120→240 分钟），重试期内不重跑整条链路；
   失败告警第 1 次必发，之后每 6 次再发一次，重复失败事件自动去重。
5. 停用类操作只禁用，不删除、不迁移、不改无关属性；日期未到绝不提前停用。
6. 全程序固定配置时区（默认 +08:00），不依赖宿主机时区；时间戳单位与格式按探测结果来。
7. 不自动覆盖或清空用户已有的 config.yaml，只精确修改需要的字段。
8. 外部系统契约细节（分页上限、详情 lazy 加载、本人任务筛选、字段大小写兼容）以探测结果为准，
   踩过的坑写进适配器顶部注释，方便后续维护。

# 验收标准（逐条跑通再交付）

- [ ] `python3 -m pytest accountflow-kit/tests -q` 全绿；新增适配器和插件各补至少 2 个单测（假客户端，不碰真实系统）
- [ ] `python3 main.py --config config.yaml --dry-run --once` 能拉到待办、匹配到插件、输出预览且不写任何外部系统
- [ ] 灰度关闭 dry_run 后跑一条真实单：`processed` 落 `done`、`events` 有完整记录、通知发出
- [ ] 模拟审批同意失败：状态落 `account_done`，下一轮只补审批，无重复建号/重复通知
- [ ] 模拟动作失败：状态落 `failed` 且不自动同意审批；退避期内不重跑整条链路；控制台无重复失败事件
- [ ] Web 控制台 `/api/health` 与首页可访问，事件、统计、实时日志、设置抽屉正常
- [ ] 全仓扫描确认无真实凭据、无真实公司名/内网地址/人员姓名

# 输出要求

完成后给我一份简明交付说明：
1. 探测到的字段映射表与关键接口契约；
2. 新增/修改了哪些文件（路径 + 一句话说明）；
3. 验证结果（单测数、dry-run 输出要点、真实单结果）；
4. 仍需要我确认或手动操作的事项（如有）。
```

---

## 常见改造场景速查

| 场景 | 改哪里 | 不改哪里 |
|---|---|---|
| 换 OA（飞书 / 企微 / 自研） | 新增 `adapters/<oa>.py`，改 `adapter.kind` | `core/`、`plugins/` |
| 换账号系统（LDAP / AD / 自研） | 新增 `plugins/<system>.py`，改 `plugins.enabled` | `core/engine.py`、`adapters/` |
| 一张单联动多个系统 | 写多个插件，各自 `matches()`，按 `priority` 依次执行 | Engine 自动合并结果 |
| 新增延迟触发（等人/等日期） | 插件里用 `ctx.store.enqueue_delay()` + `tick()` | `core/state.py` 已通用 |
| 新增邮件留底 / 多通道通知 | 在 `Notifier.send()` 里组合多个通道 | `core/engine.py` |
| 增加 Web 可调参数 | 插件 `settings_spec()` + `ctx.cfg.get()` | `core/config.py`、`core/webui.py` |

## 隐私提醒（共享前）

分发或推公开仓库前，逐项确认本目录不含以下内容：

- 公司真实名称、域名、邮箱域名、内网 IP 与服务地址
- OA 流程码、表单字段 ID、权限组名、组织 OU、部门映射与排除清单
- 员工真实姓名、个人 userId、管理员账号名
- 任何密码、密钥、令牌、永久授权码；`.env` 与 `config.yaml` 不得入库
- 具体业务规则只写在自己的 `adapters/` 与 `plugins/`，不进入 `core/`
