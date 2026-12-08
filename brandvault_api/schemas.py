"""请求 / 响应模型 = 契约（docs/api-contract.md §3）。

字段名与 brandvault/models.py、retrieval.py 逐一对应。时间坐标单位冻结为秒（浮点）。
"""

from __future__ import annotations

import enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ISO_DATE = r"^\d{4}-\d{2}-\d{2}$"
HEX_COLOR = r"^#[0-9a-fA-F]{6}$"
SHA256 = r"^[0-9a-f]{64}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- 枚举
class AssetType(str, enum.Enum):
    image = "image"
    video = "video"
    audio = "audio"
    logo = "logo"
    doc = "doc"
    other = "other"


class TaskStatus(str, enum.Enum):
    queued = "queued"
    probing = "probing"
    chunking = "chunking"
    transcribing = "transcribing"
    tagging = "tagging"
    embedding = "embedding"
    compliance = "compliance"
    indexing = "indexing"
    done = "done"
    failed = "failed"


class StageStatus(str, enum.Enum):
    pending = "pending"
    done = "done"
    failed = "failed"
    skipped = "skipped"
    cached = "cached"


Severity = Literal["blocker", "major", "minor", "info"]
ChunkKind = Literal["shot", "image", "audio", "text"]


# ---------------------------------------------------------------- 品牌
class LogoRules(_Strict):
    min_size_ratio: float = Field(0.01, gt=0, le=1)
    max_size_ratio: float = Field(0.25, gt=0, le=1)
    aspect_ratio_min: float = Field(0.5, gt=0)
    aspect_ratio_max: float = Field(2.0, gt=0)
    min_edge_distance: float = Field(0.02, ge=0, le=0.5)
    allowed_zones: list[str] = Field(
        default_factory=lambda: ["top-left", "top-right", "bottom-left", "bottom-right"]
    )


class BrandProfile(_Strict):
    brand_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    slogan: str = ""
    tone_tags: list[str] = Field(default_factory=list)
    audience: str = ""
    banned_words: list[str] = Field(
        default_factory=list, description="中文按子串匹配、英文按词边界匹配"
    )
    palette_hex: list[str] = Field(default_factory=list)
    fonts: list[str] = Field(default_factory=list)
    logo_rules: Optional[LogoRules] = None
    extra: dict[str, Any] = Field(default_factory=dict)

    @field_validator("palette_hex")
    @classmethod
    def _check_palette(cls, v: list[str]) -> list[str]:
        import re

        bad = [c for c in v if not re.match(HEX_COLOR, c)]
        if bad:
            raise ValueError(f"palette_hex 必须是 #RRGGBB：{bad}")
        return v


# ---------------------------------------------------------------- 授权
class License(_Strict):
    license_id: str = Field(min_length=1)
    scope: Literal["commercial", "internal", "personal"] = "commercial"
    channels: list[str] = Field(default_factory=list, description="空数组 = 不限渠道")
    valid_from: Optional[str] = Field(None, pattern=ISO_DATE)
    valid_until: Optional[str] = Field(None, pattern=ISO_DATE)
    note: str = ""


# ---------------------------------------------------------------- 素材摄入
class IngestRequest(_Strict):
    brand_id: str = Field(min_length=1)
    object_key: str = Field(min_length=1, description="对象存储 key，不是文件流")
    sha256: str = Field(pattern=SHA256, description="文件内容 SHA-256，小写十六进制")
    asset_type: Optional[AssetType] = Field(None, description="缺省按探测/扩展名推断")
    tags_manual: list[str] = Field(default_factory=list)
    license: Optional[License] = Field(
        None, description="缺省 = 无授权记录，可商用检索时会被 LICENSE_MISSING 拦下"
    )
    size_bytes: Optional[int] = Field(None, ge=0)
    mime: Optional[str] = None


class IngestAccepted(BaseModel):
    task_id: str
    asset_uid: str
    deduplicated: bool
    status: TaskStatus = Field(description="I1 新增：已 done 时前端可直接跳过等待")


class StageInfo(BaseModel):
    name: str
    status: StageStatus
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    error_code: Optional[str] = Field(None, description="I2 新增：该阶段失败时的错误码（如 InvalidFile.DownloadFailed）")


class TaskOut(BaseModel):
    task_id: str
    asset_uid: str
    status: TaskStatus
    stages: list[StageInfo]
    error_code: Optional[str] = None
    retryable: Optional[bool] = None
    error_message: Optional[str] = Field(None, description="I1 新增：失败原因，便于排查")
    warnings: list[str] = Field(default_factory=list,
                                description="I2 新增：任务完成但可选阶段失败（如转写），重新提交同一文件会补做")
    created_at: str
    updated_at: str


# ---------------------------------------------------------------- 检索
class SearchRequest(_Strict):
    query: str = Field(min_length=1)
    top_k: int = Field(10, ge=1, le=100)
    brand_id: Optional[str] = None
    kind: Optional[ChunkKind] = None
    channel: Optional[str] = None
    day: Optional[str] = Field(None, pattern=ISO_DATE, description="授权判定基准日，默认今天")
    require_commercial: bool = True
    dense_top_k: int = Field(50, ge=1, le=1000)
    bm25_top_k: int = Field(50, ge=1, le=1000)


class SearchHit(BaseModel):
    chunk_id: str
    asset_uid: str
    score: float
    dense_rank: Optional[int]
    bm25_rank: Optional[int]
    text: str
    kind: str
    start_ts: Optional[float] = Field(description="秒，浮点；图片类为 null")
    end_ts: Optional[float]
    tags: list[str]
    meta: dict[str, Any] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    hits: list[SearchHit]


# ---------------------------------------------------------------- 合规
class Violation(BaseModel):
    code: str
    severity: Severity
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)
    fix_hint: str = ""


class LogoCheck(_Strict):
    bbox: list[float] = Field(min_length=4, max_length=4, description="[x1, y1, x2, y2] 像素")
    image_size: list[int] = Field(min_length=2, max_length=2, description="[width, height]")


class ComplianceCheckRequest(_Strict):
    brand_id: str = Field(min_length=1)
    text: Optional[str] = None
    color_hex: Optional[str] = Field(None, pattern=HEX_COLOR)
    logo: Optional[LogoCheck] = None
    asset_uid: Optional[str] = None


class ComplianceCheckResponse(BaseModel):
    compliance_score: float
    violations: list[Violation]


# ---------------------------------------------------------------- 素材详情
class ChunkOut(BaseModel):
    chunk_id: str
    kind: str
    text: str
    start_ts: Optional[float]
    end_ts: Optional[float]
    tags: list[str]


class AssetCompliance(BaseModel):
    score: float
    violations: list[Violation]


class AssetOut(BaseModel):
    asset_uid: str
    brand_id: str
    sha256: str
    asset_type: AssetType
    status: Literal["pending", "parsing", "ready", "failed"]
    duration_sec: Optional[float]
    width: Optional[int]
    height: Optional[int]
    tags_manual: list[str]
    tags_ai: list[str]
    license: Optional[License]
    version: int
    chunks: list[ChunkOut]
    compliance: Optional[AssetCompliance]


class ErrorBody(BaseModel):
    error_code: str
    message: str
    retryable: bool
