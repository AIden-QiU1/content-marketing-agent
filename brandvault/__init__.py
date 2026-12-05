"""brandvault —— 品牌素材库（AI 侧核心资产层）的初步实现。

设计目标（对应 docs/asset-library-design.md）：
1. 内容寻址 + 幂等：同一份字节永远得到同一个 asset_uid / point_id，换模型只重跑对应阶段。
2. 检索单元是「带时间坐标的片段」而不是摘要：返回 (asset_uid, start_ts, end_ts) 可直接喂 ffmpeg 精剪。
3. 品牌上下文（metadata-as-context）：品牌档案、禁用词、色板、Logo 规则随资产一起被检索与校验。
4. 授权在检索前过滤，而不是生成后删答案。
5. 零第三方依赖即可运行与测试；重模型（VLM / Embedding / ASR / 场景检测）全部走适配器接口。
"""

from .models import (
    Asset,
    AssetType,
    BrandProfile,
    Chunk,
    License,
    LogoRules,
    StageStatus,
)
from .brand import (
    delta_e2000,
    hex_to_lab,
    hex_to_rgb,
    palette_delta,
    rgb_to_lab,
)
from .compliance import (
    Violation,
    check_banned_words,
    check_color,
    check_license,
    check_logo_placement,
    compliance_score,
)
from .content_address import (
    asset_uid_from_sha256,
    deterministic_point_id,
    sha256_bytes,
    sha256_file,
    stage_cache_key,
)
from .pipeline import (
    IngestPipeline,
    PipelineContext,
    Stage,
    StageResult,
    build_default_pipeline,
    build_default_stages,
)
from .retrieval import HybridSearch, SearchHit
from .stages import (
    FFprobeProber,
    FixedWindowSceneDetector,
    HashEmbedder,
    NullTranscriber,
    RuleTagger,
)
from .store import FlatVectorIndex, Store

__all__ = [
    "Asset",
    "AssetType",
    "BrandProfile",
    "Chunk",
    "License",
    "LogoRules",
    "StageStatus",
    "Violation",
    "IngestPipeline",
    "PipelineContext",
    "Stage",
    "StageResult",
    "HybridSearch",
    "SearchHit",
    "Store",
    "FlatVectorIndex",
    "HashEmbedder",
    "FFprobeProber",
    "FixedWindowSceneDetector",
    "NullTranscriber",
    "RuleTagger",
    "build_default_stages",
    "build_default_pipeline",
    "sha256_file",
    "sha256_bytes",
    "asset_uid_from_sha256",
    "deterministic_point_id",
    "stage_cache_key",
    "hex_to_rgb",
    "rgb_to_lab",
    "hex_to_lab",
    "delta_e2000",
    "palette_delta",
    "check_banned_words",
    "check_color",
    "check_license",
    "check_logo_placement",
    "compliance_score",
]
