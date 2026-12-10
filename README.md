# content-marketing-agent

自媒体开发的 **Agent 实现仓库**。

## 与 harness 的关系

| 仓库 | 职责 |
|---|---|
| [`content-marketing-harness`](https://github.com/creative-evo/content-marketing-harness) | 指导框架：对接哪个飞书账号、可复用哪些 `.codex` 已连接资源、硬约束与 playbook。**只放事实与规则** |
| `content-marketing-agent`（本仓库） | Agent 代码与运行态产物：按 harness 的规则去执行具体任务 |

约定：**规则改动先落 harness，代码改动落这里**；本仓库不重复抄写账号对照表与硬约束，直接引用 harness。

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/asset-library-design.md`](./docs/asset-library-design.md) | 素材库设计与决策依据（6 个关键决策、生产替换点、迭代清单） |
| [`docs/api-contract.md`](./docs/api-contract.md) | **AI 侧 HTTP 接口契约草案** —— 12/12 联调与 12/9 OpenAPI 冻结的唯一依据；含 6 个端点、字段级 schema、状态机映射、**当前代码缺口** |
| [`docs/architecture-aliyun.md`](./docs/architecture-aliyun.md) | 阿里云全栈部署体系（七层 + 容量成本 + 演进路线 + 接入层决策 + **隔离边界与沙箱决策**） |
| [`docs/strategy-2026.md`](./docs/strategy-2026.md) | **2026 定位、目标与分迭代开发计划**（I1–I5 + V1，含验收标准与进度表） |
| [`docs/research/`](./docs/research/) | 竞品机制拆解、技术框架与合规调研（2026-12-08，带一手来源与证据分档） |
| [`docs/decisions/`](./docs/decisions/) | 架构决策记录（ADR-001 长任务执行器） |
| [`docs/openapi.json`](./docs/openapi.json) | 由代码导出的 OpenAPI，`python -m brandvault_api.export_openapi` 重新生成 |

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

## 已落地：AI 侧 HTTP 服务（`brandvault_api/`，I1 · 2026-12-08）

```bash
pip install -r requirements-api.txt
BRANDVAULT_DB=var/brandvault.db BRANDVAULT_OBJECT_ROOT=var/objects BRANDVAULT_API_TOKEN=<内部token> \
  uvicorn brandvault_api.app:app --host 0.0.0.0 --port 8080 --workers 1   # 只支持单进程；不配 token 会拒绝启动
python -m unittest discover -s tests -v          # 96 项；缺可选依赖的用例自动跳过
python -m brandvault_api.export_openapi docs/openapi.json
```

6 个端点按 `docs/api-contract.md` 实现：提交只返回 `task_id`（SQLite 任务表 + 线程池执行器，重启自动恢复未完成任务），统一错误体 `{error_code, message, retryable}`。与契约草案的差异和冻结待确认项见契约 §9。

## I2：真实模型适配器（`brandvault_adapters/`）

镜头切分（PySceneDetect）、ASR（本地 faster-whisper / 百炼 Paraformer）、多模态向量（百炼 qwen3-vl-embedding，文本 + 关键帧融合）、阿里云 OSS。按环境变量启用，见 [`docs/deploy-i2.md`](./docs/deploy-i2.md)；为什么选这些技术见 [`docs/why-and-tech.md`](./docs/why-and-tech.md)。

```bash
pip install -r requirements-api.txt -r requirements-adapters.txt   # 可选 -r requirements-whisper.txt
BRANDVAULT_TEST_SPEECH=<英文语音> python -m unittest tests.test_adapters   # 带真实本地 ASR
```

## 当前状态与下一步

**已定事实**（不再是待定问题）：

- **服务形态**：AI 侧对外是 **HTTP 服务（FastAPI）**，不是本地脚本、不是 WorkBuddy 技能。核心库 `brandvault/` 保持零第三方依赖，API 层独立包 `brandvault_api/`，**依赖只加在 API 层**。
- **技术栈**：FastAPI + pydantic v2 + uvicorn；全栈侧后端同为 FastAPI。理由与三条实现纪律见 [`docs/api-contract.md`](./docs/api-contract.md) §1。
- **周期**：4 周（W1 12/6–12/12 端到端打通 → W4 2027-01-02 生产可用）。
- **12/12 联调范围**：最小纵向切片「前端上传 → AI 解析入库 → 检索命中带时间坐标」，不做生成/规划/导出/计费/审核/埋点。

**（12/8 已完成，见上节）12/6 的第一优先级不是把 CLI 包一层**，而是补齐异步执行能力 —— 当前 `brandvault/` 只有 Python 库 + CLI，**没有 HTTP 服务、没有 `task_id`、没有任务表、`IngestPipeline.run()` 是同步跑完 7 个阶段**。只包 HTTP 会让 `POST /ai/assets/ingest` 变成同步阻塞 30 秒以上的接口，违反「任务不阻塞连接」原则，并在联调当天把 Web 进程拖死。缺口清单与最小可联调路径见 [`docs/api-contract.md`](./docs/api-contract.md) §7。

**仍未确定**：agent 在素材库之外还要做哪几件事（选题 / 采集 / 改写 / 排期 / 发布 / 数据回收），以及产出落点（飞书文档 / 多维表格 / 本地文件）。

## 硬约束（继承自 harness）

- 不提交任何密钥：`appSecret`、`access_token`、`user_access_token`、`.dpapi`、`.pem`、`.key` 一律不入库。
- 不复制 AI-Router 运行态（`hub.sqlite3`、凭据、任务库）到本仓库。
- 飞书操作通过 `lark-cli --profile <name>` 显式指定账号，**禁止隐式使用默认 profile**，避免串号。

详见 harness 的 `.workbuddy/harness/guardrails.md`。
