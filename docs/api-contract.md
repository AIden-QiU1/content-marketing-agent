# AI 侧 HTTP 接口契约（草案）

> **本文档定位**：AI 侧（`brandvault/`）对外暴露的最小 HTTP 接口集，是 **12/12 前后端联调**与 **12/9 OpenAPI 冻结**的唯一依据。
>
> **状态**：草案。字段命名与枚举值在 **12/9 随 OpenAPI 一并冻结**；冻结后本文件必须与导出的 `openapi.json` 保持一致，改动需同步飞书 PRD §5.7。
>
> **口径分层**（与 `architecture-aliyun.md` 一致）：
> - `[F]` 已核实 —— 与当前 `brandvault/` 代码逐字段核对过
> - `[I]` 推断 / 建议（需团队确认）
> - `[T]` 待核实
>
> **版本**：v0.1 / 2026-12-05 · 负责人：邱生峰（AI 侧）

---

## 0. 三条不可协商的原则

1. **文件不走后端 `[F]`**：AI 侧只接收对象存储 key，视频文件由浏览器签名直传（PRD FR-002）。后端中转 100MB 素材会直接打满带宽与内存。
2. **任务不阻塞连接 `[F]`**：解析与生成是秒到分钟级，接口**只返回 `task_id`**，禁止让客户端 hold 住 HTTP 连接等结果。进度靠 `GET /ai/tasks/{task_id}` 轮询。
3. **时间坐标单位冻结为「秒（浮点）」`[I]`**：前端与 AI 侧各用一套单位是联调返工的头号来源。`start_ts` / `end_ts` / `duration_sec` 全部为秒，浮点，不用毫秒、不用帧号、不用 `HH:MM:SS`。

---

## 1. 服务形态与技术选型

| 层 | 选型 | 依赖 | 说明 |
|---|---|---|---|
| HTTP 层 | **FastAPI + pydantic v2 + uvicorn** | fastapi / pydantic / uvicorn | 12/6 新建，独立包 `brandvault_api/`，**不污染核心库** |
| 核心库 | `brandvault/` | **零第三方依赖（保持不变）** | 已被 20 项单元测试锁定，API 层只做包装 |
| Worker | 独立进程，消费队列 | 不依赖 FastAPI | 解析（CPU）/ 生成（GPU）/ 渲染（CPU）三类 |

**为什么是 FastAPI `[I]`**：核心库是纯 Python，API 层同语言可直接 `from brandvault import ...`，省掉跨语言序列化与两套部署；pydantic 模型即契约，PRD §5.7 的端点直接落成 schema，**OpenAPI 自动导出即 12/11 的交付物**；全栈侧也用 FastAPI，两侧技术栈一致。

**三条实现纪律 `[F]`**（违反其中任一条都会在联调期爆雷）：

1. **禁止在 `async def` 里跑同步重活**（ffmpeg / ASR / embedding / 场景检测）。会阻塞事件循环，一个慢任务拖垮整个进程的所有请求。HTTP 层只做「校验 → 入队 → 返回 `task_id`」，重活全在 Worker 进程。
2. **上传接口只签 URL**，不接收文件流。`POST /ai/assets/ingest` 的入参是对象存储 key。
3. **契约即 pydantic 模型**：请求/响应模型定义在 `brandvault_api/schemas.py`，**禁止用 `dict` 裸返回**。字段名与本文档第 3 节逐一对应。

---

## 2. 端点总览（与 PRD §5.7 一致）

| 方法 | 路径 | 用途 | 同步/异步 |
|---|---|---|---|
| POST | `/ai/brands` | 创建 / 更新品牌档案 | 同步 |
| POST | `/ai/assets/ingest` | 提交素材解析任务 | **异步，返回 `task_id`** |
| GET | `/ai/tasks/{task_id}` | 查询解析状态 | 同步 |
| POST | `/ai/search` | 混合检索（dense + BM25，RRF 融合） | 同步 |
| GET | `/ai/assets/{asset_uid}` | 素材详情（含解析产物、标签、合规结果） | 同步 |
| POST | `/ai/compliance/check` | 单次合规检查（生成前预检 / 审核链路） | 同步 |

**鉴权 `[I]`**：MVP 用内部 token 起步，但**接口形态按 RS256 本地验签设计**（`Authorization: Bearer <JWT>`，AI 侧只验签不查库），V1.0 上多席位（FR-074）时不重构。

---

## 3. 逐端点契约

字段全部对齐 `brandvault/models.py` 与 `brandvault/retrieval.py` 的实际实现 `[F]`。

### 3.1 POST /ai/brands —— 创建 / 更新品牌档案

品牌档案**由全栈侧维护读写，AI 侧只读消费**（PRD §5.2）。本端点用于联调期灌数据，生产应由全栈侧主库写入后同步。

请求体 = `BrandProfile`：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `brand_id` | string | 是 | 品牌唯一标识 |
| `name` | string | 是 | 品牌名 |
| `slogan` | string | 否 | 口号 |
| `tone_tags` | string[] | 否 | 语气标签 |
| `audience` | string | 否 | 目标人群 |
| `banned_words` | string[] | 否 | 禁用词；**中文按子串匹配、英文按词边界匹配**（避免 `top` 误伤 `laptop`） |
| `palette_hex` | string[] | 否 | 品牌色板，含 `#` |
| `fonts` | string[] | 否 | 字体 |
| `logo_rules` | object | 否 | 见下 |
| `extra` | object | 否 | 扩展字段，原样透传 |

`logo_rules`：`min_size_ratio`（默认 0.01）、`max_size_ratio`（0.25）、`aspect_ratio_min`（0.5）、`aspect_ratio_max`（2.0）、`min_edge_distance`（0.02）、`allowed_zones`（默认四角：`top-left` / `top-right` / `bottom-left` / `bottom-right`）。

响应：`200 OK` + 完整 `BrandProfile`（幂等：同 `brand_id` 重复提交为更新）。

### 3.2 POST /ai/assets/ingest —— 提交素材解析任务

请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `brand_id` | string | 是 | 归属品牌 |
| `object_key` | string | 是 | **对象存储 key，不是文件流** |
| `sha256` | string | 是 | 文件内容哈希，由前端上传时计算或由存储回调提供 |
| `asset_type` | enum | 否 | `image` / `video` / `audio` / `logo` / `doc` / `other`，默认按扩展名推断 |
| `tags_manual` | string[] | 否 | 手动标签 |
| `license` | object | 否 | 缺省视为**无授权记录**，检索时会被 `LICENSE_MISSING` 拦下 |
| `size_bytes` / `mime` | int / string | 否 | 已知则传，减少一次探测 |

`license`：`license_id`、`scope`（`commercial` / `internal` / `personal`，默认 `commercial`）、`channels`（string[]，**空数组 = 不限渠道**）、`valid_from` / `valid_until`（ISO 日期 `YYYY-MM-DD`）、`note`。

响应 `202 Accepted`：

```json
{
  "task_id": "tsk_7f3a...",
  "asset_uid": "ast_9c1e...",
  "deduplicated": false
}
```

**幂等与去重 `[F]`**：`asset_uid = "ast_" + sha256[:32]`（内容寻址）。同一 `sha256` 重复提交：

- `asset_uid` 必然相同，`deduplicated=true`；
- 若已有任务在 `queued` / 运行中，**返回原 `task_id`**，不重复入队；
- 若已 `done`，直接返回 `task_id` 且状态为 `done`，前端可跳过等待。

### 3.3 GET /ai/tasks/{task_id} —— 查询解析状态

响应：

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 任务 ID |
| `asset_uid` | string | 关联素材 |
| `status` | enum | 见 §4 |
| `stages` | object[] | 每阶段 `{name, status, started_at, finished_at}`，`status` 取 `pending` / `done` / `failed` / `skipped` / `cached` |
| `error_code` | string | 失败时必填 |
| `retryable` | bool | 失败时必填，前端据此决定是否显示「重试」按钮 |
| `created_at` / `updated_at` | string | ISO 8601 |

**阶段缓存命中时 `status` 为 `cached` `[F]`**：换模型只重跑下游阶段，前端**不应**假设每个阶段都会经历 `pending → done`。

### 3.4 POST /ai/search —— 混合检索

请求体（参数名与 `HybridSearch.search()` 一一对应 `[F]`）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `query` | string | 必填 | 查询文本 |
| `top_k` | int | 10 | 返回条数 |
| `brand_id` | string | null | 品牌过滤 |
| `kind` | enum | null | `shot` / `image` / `audio` / `text` |
| `channel` | string | null | 投放渠道，参与授权过滤 |
| `day` | string | 今天 | ISO 日期，授权有效性的判定基准日 |
| `require_commercial` | bool | true | 是否只保留可商用素材 |
| `dense_top_k` / `bm25_top_k` | int | 50 / 50 | 两路召回深度 |

响应 `hits[]` = `SearchHit`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `chunk_id` | string | 检索单元 ID |
| `asset_uid` | string | 所属素材 |
| `score` | float | RRF 融合分（`RRF_K = 60`） |
| `dense_rank` | int \| null | 向量路名次 |
| `bm25_rank` | int \| null | 关键词路名次 |
| `text` | string | 片段文本（ASR / 打标产出） |
| `kind` | string | `shot` / `image` / `audio` / `text` |
| `start_ts` / `end_ts` | float \| null | **秒，浮点**；图片类为 null |
| `tags` | string[] | 标签 |
| `meta` | object | 扩展 |

**两条必须让前端知道的行为 `[F]`**：

1. **授权过滤发生在排序之前**，不是检索完再删。到期 / 非商用 / 渠道不符的素材**根本不进候选集**，所以 `hits` 可能少于 `top_k`，这是正确行为不是 bug。
2. `dense_rank` / `bm25_rank` **两路名次都保留**，用于排查「为什么这条排在前面」。前端可直接展示，不必隐藏。

### 3.5 GET /ai/assets/{asset_uid} —— 素材详情

响应 = `Asset` + 解析产物：

| 字段 | 类型 | 说明 |
|---|---|---|
| `asset_uid` / `brand_id` / `sha256` | string | 内容寻址三元组 |
| `asset_type` | enum | 6 值枚举 |
| `status` | enum | `pending` / `parsing` / `ready` / `failed` |
| `duration_sec` / `width` / `height` | float / int | 探测产出 |
| `tags_manual` / `tags_ai` | string[] | 手动标签与 AI 标签**分开展示**，不要合并 |
| `license` | object | 授权详情 |
| `version` | int | 版本号 |
| `chunks` | object[] | 检索单元列表（含时间坐标） |
| `compliance` | object | `{score, violations[]}` |

### 3.6 POST /ai/compliance/check —— 单次合规检查

用于生成前预检与审核链路（FR-021 / E2002）。请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `brand_id` | string | 是 | 取品牌档案（禁用词 / 色板 / Logo 规则） |
| `text` | string | 否 | 待检文案 |
| `color_hex` | string | 否 | 待检主色 |
| `logo` | object | 否 | `{bbox, image_size}` |
| `asset_uid` | string | 否 | 传入则连带检查该素材授权 |

响应：

```json
{
  "compliance_score": 0.4,
  "violations": [
    {
      "code": "BANNED_WORD",
      "severity": "blocker",
      "message": "文案命中禁用词：最",
      "detail": {"word": "最", "match": "最"},
      "fix_hint": "修改文案后重新生成；如该词不应禁用，去品牌档案调整 banned_words"
    }
  ]
}
```

`severity`：`blocker` / `major` / `minor` / `info`。`compliance_score` 满分 1.0，按严重度扣分（blocker 1.0 / major 0.6 / minor 0.25 / info 0），下限 0 `[F]`。

**已实现的违规码 `[F]`**（共 11 个）：

| 类别 | code | severity |
|---|---|---|
| 文案 | `BANNED_WORD` | blocker |
| 颜色 | `COLOR_OFF_BRAND` | major / minor（按 ΔE2000 是否超阈值 2 倍） |
| Logo | `LOGO_SIZE` / `LOGO_ASPECT` / `LOGO_EDGE` / `LOGO_ZONE` | 见实现 |
| Logo | `LOGO_BAD_INPUT` / `LOGO_BAD_BBOX` | info（检测器输出异常，非业务违规） |
| 授权 | `LICENSE_MISSING` | major |
| 授权 | `LICENSE_EXPIRED_OR_SCOPE` | blocker |
| 授权 | `LICENSE_NOT_COMMERCIAL` | major |

**边界声明 `[F]`**：AI 判定「像素相似」≠ 法律侵权；本接口只做初筛与风险预警，不替代法务结论。未覆盖广告法极限词全量词库、肖像权、音乐版权。

---

## 4. 状态机：三套状态不要混用

代码里有三套状态枚举，**语义层级完全不同**，混用会导致前端状态展示错乱 `[F]`：

| 枚举 | 取值 | 层级 | 谁用 |
|---|---|---|---|
| `task.status`（对外） | `queued` / `probing` / `chunking` / `transcribing` / `tagging` / `embedding` / `compliance` / `indexing` / `done` / `failed` | 任务粒度 | 前端展示进度 |
| `Asset.status`（内部） | `pending` / `parsing` / `ready` / `failed` | 素材粒度 | 库内筛选、检索候选过滤 |
| `StageStatus`（内部） | `pending` / `done` / `failed` / `skipped` / `cached` | 单阶段结果 | 阶段缓存与重跑 |

**映射关系**：

```
queued ──▶ probing ──▶ chunking ──▶ transcribing ──▶ tagging ──▶ embedding ──▶ compliance ──▶ indexing ──▶ done
                                                                                                                │
                                                                                              failed ◀───────────┘
asset.status:  pending ──▶ parsing ──────────────────────────────▶ ready / failed
```

**两个前端必须知道的边界 `[F]`**：

1. **`transcribe` 是可选阶段**（`optional=True`）。未接 ASR 适配器时该阶段 `skipped`，任务态会从 `chunking` 直接跳到 `tagging`。前端**不要**写「必须等 transcribing 出现」的逻辑。
2. **阶段缓存命中时 `stages[].status = cached`**，不经历 `pending`。前端展示进度时应把 `cached` 当作「已完成」。

---

## 5. 幂等、缓存与重试

| 机制 | 实现 `[F]` | 说明 |
|---|---|---|
| 素材去重 | `asset_uid = ast_ + sha256[:32]` | 同一份字节永远同一个 uid |
| 向量 point_id | `uuid5` 确定性生成 | 换 embedding 模型可零停机重建索引 |
| 阶段缓存 | `stage_cache_key(asset_uid, stage, stage_version, input_fingerprint)` | 指纹**只纳入本阶段依赖的适配器**，换模型只重跑下游 |
| 任务幂等 | `(asset_uid, pipeline_version)` 唯一约束 `[I]` | 重复提交返回原 `task_id` |
| 重试 | 失败任务**自动重试 1 次**，仍失败进死信队列并告警 `[I]` | 队列四件事见 `architecture-aliyun.md` §3.2 |

**重试间隔用分钟级（如 30 分钟）而非秒级** —— 秒级重试会在下游故障时形成重试风暴 `[F]`。

---

## 6. 错误码：HTTP 错误码与合规违规码不能混

PRD §7.4 定义了 E1001–E7002 共 16 条业务错误码（原型与功能清单一致），但**未展开逐条映射**。AI 侧需要补的是两类，务必分开：

| 类别 | 形态 | 谁定义 | 用途 |
|---|---|---|---|
| **HTTP 错误码** | `4xx` / `5xx` + `{"error_code": "E5xxx", "message", "retryable"}` | PRD §7.4 体系 | 接口调用失败（参数错、找不到、任务不存在） |
| **合规违规码** | `200 OK` + `violations[].code`（`BANNED_WORD` 等 11 个） | 本文档 §3.6 | 业务检查结果，**不是错误** |

**AI 侧 HTTP 错误码草案 `[I]`**（待 12/9 冻结，不得与 PRD E 体系冲突）：

| error_code | HTTP | 场景 | retryable |
|---|---|---|---|
| `E5001` | 400 | 请求体校验失败（pydantic 报错） | false |
| `E5002` | 404 | `task_id` / `asset_uid` 不存在 | false |
| `E5003` | 409 | 同一素材已有任务在运行（返回原 `task_id`） | false |
| `E5004` | 422 | 对象存储 key 不存在或无读取权限 | false |
| `E5005` | 429 | 触发限流（上传与生成接口分开限流） | true |
| `E5006` | 503 | 队列不可用 / Worker 全忙 | true |
| `E5007` | 500 | 解析管道内部失败 | true |

---

## 7. 当前代码缺口（12/6 的真实工作量）

> **2026-12-08 更新**：下表前三项与 OpenAPI 已在 `brandvault_api/` 完成（I1，见 §9）；对象存储目前用本地目录模拟，OSS 拉取在 I2。

**这是本文档最重要的一节。** 契约看起来只有 6 个端点，但当前 `brandvault/` 的实际状态是：

| 契约需要 | 代码现状 `[F]` | 12/6 要补 |
|---|---|---|
| HTTP 服务 | **不存在**，只有 Python 库 + CLI | `brandvault_api/`（FastAPI + schemas + 6 个路由） |
| `task_id` 与任务表 | **不存在**，无任何 task 概念 | 任务表（task_id / asset_uid / status / error_code / retryable / 时间戳） |
| 异步执行 | **不存在**，`IngestPipeline.run()` 是同步跑完 7 阶段 | 入队（Redis Stream）+ Worker 消费 + 状态回写 |
| 对象存储读取 | **不存在**，`Asset.path` 是本地路径 | 按 object_key 拉取到任务级临时目录（只读挂载） |
| OpenAPI | **不存在** | FastAPI 自动导出，12/11 冻结 |

**结论 `[I]`**：12/6 的第一优先级不是「把 CLI 包一层」，而是**补任务表 + 队列 + Worker**。只包 HTTP 会让 `POST /ai/assets/ingest` 变成一个同步阻塞 30 秒以上的接口，直接违反 §0 原则 2，也会在 12/12 联调当天把 Web 进程拖死。

**最小可联调路径（12/6–12/9）`[I]`**：先用**进程内线程池 + SQLite 任务表**跑通异步语义（`task_id` 立即返回、状态可查），W2 上云时再把执行器换成 Redis Stream + 独立 Worker。**接口形态不变**，前端无感。

---

## 8. 冻结前必须确认的项

| # | 待确认 | 影响 | 责任侧 | 截止 |
|---|---|---|---|---|
| 1 | 端点前缀用 `/ai/*` 还是独立子域 `ai.` | 前端 baseURL 与网关路由 | 全栈 | 12/9 |
| 2 | 时间单位确认为秒（浮点） | 前端播放器与 ffmpeg 精剪 | 全栈 + AI | 12/9 |
| 3 | `asset_type` 6 值枚举是否够用 | 素材表结构与筛选 | 全栈 | 12/9 |
| 4 | 错误码 E5xxx 段位是否与 PRD E1001–E7002 冲突 | 错误码映射表 | 全栈 + AI | 12/9 |
| 5 | `require_commercial` 默认 true 是否符合业务预期 | 检索召回量 | 产品 | 12/9 |
| 6 | 任务态 10 值枚举是否需要精简（前端通常只关心 5 态） | 前端状态机复杂度 | 全栈 | 12/9 |
| 7 | 鉴权：MVP 内部 token 的传递方式（Header 名） | 联调环境配置 | 全栈 | 12/12 |

---

## 9. I1 实现对照与冻结前新增项（2026-12-08）

实现：`brandvault_api/`（FastAPI，6 个端点），导出 `docs/openapi.json`。测试 55 项全绿（核心 22 + API 33，含独立审查后补的回归用例）；另用真实 uvicorn + ffmpeg 生成的 13 秒视频做过端到端冒烟（提交 12ms 返回 `queued`，ffprobe 测出 13.0 秒，切 3 个镜头，检索带秒级时间坐标）。

### 9.1 与本文前文不同、需要冻结时确认的点

| # | 内容 | 原文 | 实现 | 理由 |
|---|---|---|---|---|
| 1 | `POST /ai/assets/ingest` 响应多一个 `status` | 只有 3 个字段 | 加 `status` | §3.2 自己写了「已 done 直接返回且状态为 done」，前端需要这个字段才能跳过等待 |
| 2 | `E5003` 的语义 | §6：同一素材已有任务在运行 | **同一文件已归属其他品牌**（409） | §3.2 规定运行中重复提交返回原 `task_id`（202），与 §6 矛盾；而 `asset_uid` 不含品牌，跨品牌复用会改写素材归属，必须拒绝 |
| 3 | 鉴权失败码 | 未定义 | `E5008`，401；`Authorization: Bearer <token>`，未配置 token 时不鉴权 | §8 第 7 项待定，先按 Bearer 实现 |
| 4 | 品牌不存在 | 未定义 | `E5002`，404 | 与「资源不存在」同类 |
| 5 | 对象内容哈希与提交不一致 | 未定义 | 任务 `failed`，`error_code=E5004`，`retryable=false` | 提交时不读文件（不阻塞），在执行器里校验 |
| 6 | `GET /ai/tasks/{id}` 多 `error_message` | 无 | 失败原因前 500 字 | 联调排查用 |
| 7 | `GET /healthz` | 无 | 运维探活，不进 OpenAPI | 部署健康检查 |
| 8 | 素材详情 `chunks` 顺序 | 未规定 | 按 `start_ts` 升序 | 前端时间轴直接可用 |
| 9 | 执行队列不可用 | §6 有 `E5006` | 提交返回 503 `E5006`，任务落为可重试失败（不留无人处理的 `queued`） | 审查发现执行器故障会让任务永久卡住 |
| 10 | 失败任务重新提交 | 未规定 | 同一任务重新入队，**用新请求覆盖旧请求**（object_key / 授权 / 标签） | 前端换 key 重传后重试是常见路径 |
| 11 | 未处理异常 | 未规定 | 500 + `E5007` ErrorBody，消息不含内部细节 | 前端统一按 ErrorBody 解析 |
| 12 | `compliance/check` 传入其他品牌的 `asset_uid` | 未规定 | 404 `E5002` | 不泄露其他品牌素材的授权信息 |
| 13 | OpenAPI 校验错误 | FastAPI 默认 422 | 移除 422 `HTTPValidationError`，声明 `HTTPBearer` 安全方案与 500 | 生成的客户端与实际行为一致 |

### 9.2 修掉的契约偏差

- **无授权素材被可商用检索放行**：§3.2 写「缺省视为无授权记录，检索时会被 `LICENSE_MISSING` 拦下」，原实现只拦 `blocker` 与 `LICENSE_NOT_COMMERCIAL`。已修（`brandvault/retrieval.py`），回归测试 `test_missing_license_excluded_by_default` 在旧代码上失败、新代码上通过。

### 9.3 独立审查后修掉的问题（2026-12-08）

联调前请独立代理审查了本次改动，找到 1 个阻断项和 7 个应修项，全部已修并各有回归用例；审查代理的复现脚本在新代码上重跑，问题均消失。

- **阻断**：重试或重启恢复时，命中阶段缓存的 probe / tag / compliance / index 不把结果写回素材，导致素材丢时长与标签、甚至永远停在 `parsing`。根因在核心库：`_hydrate` 只还原 chunk 与 embed。修法：所有阶段的产物都可重放；`compliance`（依赖当天日期与授权）和 `index`（负责置 `ready`）改为每次执行、不缓存。
- 排队窗口内跨品牌提交同一文件拿到对方的任务 → 409；失败重提交沿用旧请求 → 用新请求；执行器竞态与故障导致任务卡在 `queued` → 条件重置 + 「跑完再跑一次」标记 + 503；未处理异常返回纯文本 500 → ErrorBody；非 ASCII 令牌触发 500 → 401。
- 运行约束：未配置 `BRANDVAULT_API_TOKEN` 时拒绝启动（本地调试需显式 `BRANDVAULT_AUTH_DISABLED=1`）；只支持单进程，第二个进程用同一个库会被文件锁拒绝。

### 9.4 I2 增量（2026-12-08）

- `GET /healthz` 增加 `adapters` 字段（对象存储、镜头切分、ASR、向量模型名），不含密钥。
- 转写文本按**词级时间戳**落到镜头（无词级时间戳时句子需与镜头重叠 ≥0.5 秒或 ≥ 句长一半），`transcribe` 阶段版本升到 2，`pipeline_version` 随之变化：同一文件在升级后再次提交会新建任务重新解析。
- 对象存储 key 在 OSS 模式下额外拒绝空段、`.`、`..`（返回 `E5004`）。OSS 无读取权限也返回 `E5004`（不可重试）；OSS 暂不可用返回 503 `E5006`（可重试）。
- `GET /ai/tasks/{id}`：`stages[].error_code`（该阶段失败的错误码）、`warnings`（任务 `done` 但可选阶段失败，如转写下载失败）。对这类任务**重新提交同一文件会补做**失败的阶段，任务号不变。
- 任务失败的 `retryable` 跟随外部服务的错误性质：如百炼 `InvalidApiKey` 为 `false`，限流 / 5xx 为 `true`。
- 检索时查询向量服务故障，自动退化为只用 BM25：`dense_rank` 全为 `null`，接口不报错。
- 适配器组合与部署见 `docs/deploy-i2.md`。

### 9.5 仍未实现

- 换成**同维度**的另一个向量模型时，新旧向量会在召回里混用（索引只校验维度）；换模型后必须跑 `admin reprocess --all`。
- OSS 只支持静态 AK / STS，不支持 ECS RAM 角色自动轮换。

OSS 拉取（目前本地目录模拟）、多进程 / 多副本（见 ADR-001）、`pipeline_version` 升级后重新解析期间素材暂时不可检索、自动重试 1 次与死信、上传与生成分开限流、RS256 验签、更新已入库素材的授权（目前同一文件重复提交不会改授权，需要单独端点）。见 `docs/strategy-2026.md` §6 的 I2。

