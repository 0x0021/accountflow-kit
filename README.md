# AccountFlow · 账号自动维护通用框架

面向「审批 → 建号/停号 → 自动同意 → 通知」场景的业务无关骨架。
拿到后只需实现自己的**适配器**（对接 OA / 审批 / 通知）和**业务插件**（对接账号系统），
不必重写幂等账本、状态机、延迟队列、Web 控制台和部署脚本。

## 目录

```text
core/contracts.py       四个协议 + 数据结构（改动起点）
core/engine.py          通用编排器（不含业务知识）
core/state.py           SQLite 账本 / 事件 / 设置 / 通用延迟队列
core/registry.py        插件注册表
core/config.py          开放配置 + 运行期设置
core/webui*.py          通用 Web 控制台（事件/统计/日志/设置/导出）
adapters/dingtalk_dws.py 钉钉 dws 参考实现（已脱敏）
plugins/example_account.py 最小业务插件示例
main.py                 按配置动态装配，新增实现不改入口
tests/test_core.py      内核回归测试
PROMPT_TEMPLATE.md      ★ 给 agent 的二次开发提示词模板
```

## 快速开始

```bash
cp config.example.yaml config.yaml
cp .env.example .env            # 填 WEB_PASSWORD 等凭据
python3 -m pytest tests -q      # 验证内核
python3 main.py --config config.yaml --dry-run --once
python3 main.py --config config.yaml --web
```

Docker：`docker compose up -d --build`（`config.yaml` 与 `.env` 通过挂载传入，不进镜像）。

## 二次开发三步

1. 写 `adapters/<your_oa>.py`，导出 `build(cfg) -> (source, sink, notifier, services)`，
   分别实现 `WorkSource` / `ApprovalSink` / `Notifier`。可参考 `adapters/dingtalk_dws.py`
   顶部的实测契约注释（分页、详情 lazy 加载、本人审批节点筛选等坑位）。
2. 写 `plugins/<your_plugin>.py`，导出 `HANDLER` 实例，实现 `matches()` / `execute()`，
   可用 `prepare()` / `tick()` / `on_skip()` 和 `settings_spec()`。参考 `plugins/example_account.py`。
3. 在 `config.yaml` 里填 `adapter.kind`、`plugins.enabled` 及自己的业务配置段。

完整引导见 `PROMPT_TEMPLATE.md`——把里面的提示词填好占位符，直接交给 agent 即可。

Web 控制台的「需要关注」只显示仍未终结的失败/等待事件，已终结工单自动过滤；
人工处理完可点「闭环」，误点可在「已闭环」里恢复。闭环只写视图表，不改业务账本。

## 红线

- 所有密码/密钥只走 `.env` 环境变量，绝不写 `config.yaml` 或提交仓库；
- 先 `--dry-run` 预览，灰度通过再关预览；
- 失败不盲批审批；账号已写成功但审批失败时记 `account_done`，下轮只补审批不重做动作；
- 动作失败不自动同意审批——审批通过但账号没建等于静默丢单；
- 失败工单按次数退避重试（2→5→15→30→60→120→240 分钟），重试期内不重跑整条链路；
- 重名/查无此人一律转人工，绝不猜账号；
- 运行期设置写 SQLite `settings` 表，不自动覆盖 `config.yaml`；
- 全程序固定配置时区（默认 `+08:00`），不依赖宿主机时区。

## License

MIT + No Capture License (MITNC-1.1, `LicenseRef-MITNC-1.1`) — 见 `LICENSE`。

保留 MIT 的正常使用、修改、分发和商用自由；保留全部文本与数据挖掘权利，不授权给触发第 2 条排除条件的 AI 公司（用公开第三方作品训练通用/基础模型，同时对该模型限制公众正当研究或搞 VIP 定向开放），其爬虫、训练、微调、蒸馏、评估与再分发均不在授权范围内，整改满 30 天可自动恢复。属于 source-available 许可，非 OSI 开源协议；GitHub 会显示为自定义许可。
