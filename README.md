# content-marketing-agent

自媒体开发的 **Agent 实现仓库**。

## 与 harness 的关系

| 仓库 | 职责 |
|---|---|
| [`content-marketing-harness`](https://github.com/AIden-QiU1/content-marketing-harness) | 指导框架：对接哪个飞书账号、可复用哪些 `.codex` 已连接资源、硬约束与 playbook。**只放事实与规则** |
| `content-marketing-agent`（本仓库） | Agent 代码与运行态产物：按 harness 的规则去执行具体任务 |

约定：**规则改动先落 harness，代码改动落这里**；本仓库不重复抄写账号对照表与硬约束，直接引用 harness。

## 已落地：品牌素材库 MVP（`brandvault/`）

AI 侧的核心问题是**素材库**——功能清单 78 个 FR 里 AI 能力只有 13 项，但价值最高的 FR-005（RAG 品牌向量库）
被内容日历、实拍混剪、品牌适配仿写、分析 4 个下游模块共同依赖，是其余 6 个模块的共同底座。

- 设计说明与决策依据：[`docs/asset-library-design.md`](./docs/asset-library-design.md)
- 代码：`brandvault/`（零第三方依赖，可直接跑）
- 测试：`tests/test_brandvault.py`，20 项全绿

```bash
python -m unittest discover -s tests -v        # 跑测试
python -m brandvault.cli brand add --db vault.db --brand-id b1 --name 拾光咖啡 \
    --banned-words 最,第一 --palette "#6c4cf6,#ffb34d"
python -m brandvault.cli ingest --db vault.db --brand-id b1 --path ./assets --tags 通勤,实拍
python -m brandvault.cli search --db vault.db --brand-id b1 --query "通勤 咖啡" --top-k 5
python -m brandvault.cli inspect --db vault.db
```

已实现的关键性质（都有测试锁定）：

1. **内容寻址 + 确定性 point_id**：同一份字节永远同一个 `asset_uid`；换 embedding 模型可零停机重建索引。
2. **分阶段幂等管道**：probe → chunk → transcribe → tag → embed → compliance → index；换模型只重跑下游。
3. **检索单元带时间坐标**：视频切成 shot，返回 `(asset_uid, start_ts, end_ts)`，可直接喂 ffmpeg 精剪。
4. **授权在排序前过滤**：到期 / 非商用 / 渠道不符的素材不进候选集，而不是检索完再删。
5. **混合检索**：dense + BM25 用 RRF 融合，同时保留两路名次便于排查排序原因。
6. **品牌合规**：禁用词（中英不同匹配策略）、CIELAB ΔE2000 色差、Logo 几何与版面区域、授权有效性。

重模型（多模态 embedding / 场景检测 / ASR / VLM 打标 / 向量库）全部走适配器协议，
MVP 提供可运行的降级实现，生产替换点见设计文档第 3 节。

## 当前状态

- 素材库 MVP 已完成并通过测试。
- **尚未确定** agent 的其余职责与运行形态。待定问题：
  1. agent 还要做哪几件事？（选题 / 采集 / 改写 / 排期 / 发布 / 数据回收）
  2. 运行形态：本地脚本、WorkBuddy 技能、还是常驻服务？
  3. 产出落到哪里：飞书文档 / 多维表格 / 本地文件？
  4. 是否需要凭据——**凭据一律不进仓库**，见下方约定。

## 硬约束（继承自 harness）

- 不提交任何密钥：`appSecret`、`access_token`、`user_access_token`、`.dpapi`、`.pem`、`.key` 一律不入库。
- 不复制 AI-Router 运行态（`hub.sqlite3`、凭据、任务库）到本仓库。
- 飞书操作通过 `lark-cli --profile <name>` 显式指定账号，**禁止隐式使用默认 profile**，避免串号。

详见 harness 的 `.workbuddy/harness/guardrails.md`。
