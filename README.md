# content-marketing-agent

自媒体开发的 **Agent 实现仓库**。

## 与 harness 的关系

| 仓库 | 职责 |
|---|---|
| [`content-marketing-harness`](https://github.com/AIden-QiU1/content-marketing-harness) | 指导框架：对接哪个飞书账号、可复用哪些 `.codex` 已连接资源、硬约束与 playbook。**只放事实与规则** |
| `content-marketing-agent`（本仓库） | Agent 代码与运行态产物：按 harness 的规则去执行具体任务 |

约定：**规则改动先落 harness，代码改动落这里**；本仓库不重复抄写账号对照表与硬约束，直接引用 harness。

## 当前状态

- 仓库已创建，**尚未确定 agent 的具体职责与运行形态**。
- 待定问题（需你确认后再写代码）：
  1. agent 要做哪几件事？（选题 / 采集 / 改写 / 排期 / 发布 / 数据回收）
  2. 运行形态：本地脚本、WorkBuddy 技能、还是常驻服务？
  3. 产出落到哪里：飞书文档 / 多维表格 / 本地文件？
  4. 是否需要凭据（飞书 App Secret 等）——**凭据一律不进仓库**，见下方约定。

## 硬约束（继承自 harness）

- 不提交任何密钥：`appSecret`、`access_token`、`user_access_token`、`.dpapi`、`.pem`、`.key` 一律不入库。
- 不复制 AI-Router 运行态（`hub.sqlite3`、凭据、任务库）到本仓库。
- 飞书操作通过 `lark-cli --profile <name>` 显式指定账号，**禁止隐式使用默认 profile**，避免串号。

详见 harness 的 `.workbuddy/harness/guardrails.md`。
