# 品牌素材库（AI 侧核心资产层）设计说明

> 对应功能清单 **模块 1 品牌素材背景库**：FR-001 品牌档案、FR-002 批量上传、FR-004 AI 解析打标、
> FR-005 RAG 向量库写入、FR-006 素材检索（含以图搜图）、FR-007 手动打标、FR-009 解析状态、
> FR-012 禁用词、FR-021 禁用词校验拦截。
> 代码：`brandvault/`；测试：`tests/test_brandvault.py`（20 项，零第三方依赖）。

## 1. 为什么 AI 侧的核心问题是素材库

功能清单 78 个 FR 里，**AI 能力只有 13 项、AI+后端混合 6 项（AI 占比 24.4%）**，
但其中价值最高、最不可替代的几项全部压在素材库上：

| FR | 功能 | 为什么它是"核心问题" |
|---|---|---|
| FR-005 | RAG 品牌向量库写入 | **被 4 个下游模块依赖**：FR-014 内容日历、FR-024 实拍混剪、FR-068 品牌适配仿写、FR-057 分析 |
| FR-004 | AI 解析自动打标 | 没有结构化标签，检索与混剪都无从谈起 |
| FR-006 | 素材检索（含视觉相似） | 混剪质量上限由"能不能找到对的片段"决定 |

MVP 依赖链第 1 环节就是「品牌档案 + AI 解析 + RAG 向量库」，且 **FR-068 品牌适配仿写被明确标注为"差异化亮点是绑定自有品牌 RAG 素材库"**。
换句话说：素材库不是模块之一，而是**其余 6 个模块的共同底座**。它做不好，后面全是空中楼阁。

## 2. 架构与关键决策

```
上传/替换 ──▶ 内容寻址(sha256) ──▶ 分阶段幂等管道 ──▶ 检索单元(带时间坐标) ──▶ 混合检索
                                        │                      │
                                        ├─ probe   探测        ├─ dense 向量
                                        ├─ chunk   切分        ├─ BM25 稀疏
                                        ├─ transcribe ASR      └─ RRF 融合
                                        ├─ tag     打标              │
                                        ├─ embed   向量化            ▼
                                        ├─ compliance 合规      授权/品牌/类型过滤（排序前）
                                        └─ index   写库
```

### 决策 1：内容寻址 + 确定性 point_id（`content_address.py`）
- `asset_uid = "ast_" + sha256[:32]`：**同一份字节永远同一个资产**，重复上传不会产生重复数据。
- `point_id = uuid5(NS, asset_uid|stage|...)`：换 embedding 模型时"先 upsert 新向量、再删孤儿"，**零停机重建索引**。
- 阶段缓存键 = `sha256(asset_uid|stage|stage_version|输入指纹)`：换模型只重跑 `embed`+`index`，不重跑转码/ASR。
  → 已被测试 `test_changing_embedder_only_reruns_downstream` 锁死。

### 决策 2：检索单元必须带时间坐标（`models.Chunk`）
视频不切成一个"整段向量"，而是切成 `shot`，每个片段存 `(start_ts, end_ts)`。
检索结果**直接可以喂 ffmpeg 精剪**，而不是"找到这个视频，但不知道截哪 3 秒"。
→ 测试 `test_video_hits_carry_time_coordinates`。

### 决策 3：授权过滤在排序之前（`retrieval.candidates`）
先算出"可用候选集"（品牌 / 类型 / 渠道 / 有效期 / 是否可商用），再检索。
**绝不能先检索出到期素材、再从答案里删掉** —— 那会让"换个问法就漏出来"。
→ 测试 `test_expired_license_filtered_before_ranking` / `test_channel_scope_filter` / `test_non_commercial_excluded_by_default`。

### 决策 4：RRF 融合，不做分数加权
dense 余弦与 BM25 分数不同量纲，直接加权要反复调参；RRF 只用名次（k=60），天然鲁棒。
命中结果同时保留 `dense_rank` / `bm25_rank`，便于排查"为什么这条排第一"。

### 决策 5：品牌档案是 metadata-as-context，不是过滤标签
`BrandProfile`（调性 / 人群 / 禁用词 / 色板 / 字体 / Logo 规则）随资产一起进入检索与校验。
它的作用不是"被找到"，而是**让 AI 理解这个资产、并在生成时保持品牌一致**。

### 决策 6：合规是可执行的结构化输出，不是打分
- 禁用词：中文按子串、英文按词边界（避免 `top` 误伤 `laptop`）。
- 色差：**CIELAB ΔE2000**，不用 RGB 差值（RGB 不符合人眼感知）。阈值默认 5。
- Logo：面积占比 / 长宽比 / 四边距 / 3×3 网格区域，四项全部命中才合规。
- 授权：有效期 + 渠道 + 商用范围。
每条违规带 `code / severity / fix_hint`，可直接转工单。
⚠️ **AI 判定"像素相似"≠ 法律侵权**：这里只做初筛与风险预警，不能替代法务结论。

## 3. 当前实现 vs 生产替换点

MVP 刻意做到"零第三方依赖可运行可测试"，重模型全部走协议：

| 能力 | MVP 实现 | 生产替换 | 备注 |
|---|---|---|---|
| Embedding | `HashEmbedder`（确定性哈希向量） | Qwen3-VL-Embedding / BGE-M3（多模态） | **哈希向量不是语义向量，仅用于打通链路与测试** |
| 探测 | `FFprobeProber`（无 ffprobe 时按扩展名降级） | ffprobe | 降级时不覆盖调用方已有元数据 |
| 镜头切分 | `FixedWindowSceneDetector` | PySceneDetect / TransNetV2 | 固定窗口是兜底，保证时间坐标始终存在 |
| ASR | `NullTranscriber` | faster-whisper（词级时间戳） | 字幕与口播是"卖点表达"分析的前提 |
| 打标 | `RuleTagger`（文件名 + 手动标签） | VLM（主体/场景/人物/卖点） | 对应 FR-004 |
| 向量库 | `FlatVectorIndex`（暴力余弦） | Qdrant / Milvus（走 `VectorIndex` 协议） | < 10 万素材时暴力检索完全够用 |
| 元数据 | SQLite | PostgreSQL + OpenSearch | 全文与权限体系上量后需要 |

## 4. 已知边界与不做的事

- **不做**素材的在线转码/预览流化（属全栈侧，FR-008 预览与版本记录）。
- **不做**多租户/多席位（FR-073/FR-074 是 V1.0）。
- **不做**以图搜图的图像侧向量（`Embedder` 已留 `embed_text`；图像向量待接多模态模型后补 `embed_image`）。
- 合规分数只覆盖文本/颜色/Logo/授权四类；**未覆盖**广告法极限词全量词库、肖像权、音乐版权。

## 5. 后续迭代清单（按优先级）

1. 接多模态 embedding，打通以图搜图（FR-006 的 AI 部分）。
2. 接 PySceneDetect + faster-whisper，让 shot 片段自带口播文本。
3. 接 VLM 打标，产出「主体/场景/人物/卖点」四类结构化标签（FR-004 验收是"定量门槛"，需先建基线）。
4. 向量库换 Qdrant，启用确定性 point_id 的零停机重建。
5. 把 `compliance` 的输出接成生成链路的拦截器（FR-021 / E2002）。
6. 解析成功率基线：先跑 200 条真实素材建基线，再谈门槛（功能清单明确"初始建议 90%，不作承诺"）。
