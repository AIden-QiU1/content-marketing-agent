"""数据模型：资产、授权、品牌档案、检索片段。

刻意保持"纯数据 + 可 JSON 序列化"，方便落 SQLite / 走 HTTP，不引入 ORM。
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Any


class AssetType(str, enum.Enum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    LOGO = "logo"
    DOC = "doc"
    OTHER = "other"


class StageStatus(str, enum.Enum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    CACHED = "cached"


@dataclasses.dataclass(frozen=True)
class License:
    """授权信息。必须在**检索前**参与过滤，而不是生成后删答案。"""

    license_id: str
    scope: str = "commercial"  # commercial | internal | personal
    channels: tuple[str, ...] = ()  # 空元组 = 不限渠道
    valid_from: str | None = None  # ISO 日期，如 2026-01-01
    valid_until: str | None = None
    note: str = ""

    def is_valid_on(self, day: str, channel: str | None = None) -> bool:
        if self.valid_from and day < self.valid_from:
            return False
        if self.valid_until and day > self.valid_until:
            return False
        if channel and self.channels and channel not in self.channels:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["channels"] = list(self.channels)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "License":
        d = dict(d)
        d["channels"] = tuple(d.get("channels") or ())
        return cls(**d)


@dataclasses.dataclass(frozen=True)
class LogoRules:
    """Logo 摆放规则（几何 + 区域），来自品牌 VI 规范。"""

    min_size_ratio: float = 0.01
    max_size_ratio: float = 0.25
    aspect_ratio_min: float = 0.5
    aspect_ratio_max: float = 2.0
    min_edge_distance: float = 0.02
    allowed_zones: tuple[str, ...] = (
        "top-left",
        "top-right",
        "bottom-left",
        "bottom-right",
    )

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["allowed_zones"] = list(self.allowed_zones)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LogoRules":
        d = dict(d)
        d["allowed_zones"] = tuple(d.get("allowed_zones") or ())
        return cls(**d)


@dataclasses.dataclass
class BrandProfile:
    """品牌档案 —— metadata-as-context：不是"用来被找到"，而是"让 AI 理解这个资产"。"""

    brand_id: str
    name: str
    slogan: str = ""
    tone_tags: list[str] = dataclasses.field(default_factory=list)
    audience: str = ""
    banned_words: list[str] = dataclasses.field(default_factory=list)
    palette_hex: list[str] = dataclasses.field(default_factory=list)
    fonts: list[str] = dataclasses.field(default_factory=list)
    logo_rules: LogoRules | None = None
    extra: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["logo_rules"] = self.logo_rules.to_dict() if self.logo_rules else None
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BrandProfile":
        d = dict(d)
        lr = d.get("logo_rules")
        d["logo_rules"] = LogoRules.from_dict(lr) if lr else None
        return cls(**d)


@dataclasses.dataclass
class Asset:
    asset_uid: str
    brand_id: str
    path: str
    asset_type: AssetType
    sha256: str
    size_bytes: int = 0
    mime: str = ""
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None
    tags_manual: list[str] = dataclasses.field(default_factory=list)
    tags_ai: list[str] = dataclasses.field(default_factory=list)
    status: str = "pending"  # pending | parsing | ready | failed
    license: License | None = None
    version: int = 1
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["asset_type"] = self.asset_type.value
        d["license"] = self.license.to_dict() if self.license else None
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Asset":
        d = dict(d)
        d["asset_type"] = AssetType(d.get("asset_type", "other"))
        lic = d.get("license")
        d["license"] = License.from_dict(lic) if lic else None
        return cls(**d)


@dataclasses.dataclass
class Chunk:
    """检索单元。视频/音频必须带时间坐标，检索结果要能直接喂 ffmpeg 精剪。"""

    chunk_id: str
    asset_uid: str
    brand_id: str
    kind: str  # shot | image | audio | text
    text: str = ""
    start_ts: float | None = None
    end_ts: float | None = None
    keyframe_path: str | None = None
    tags: list[str] = dataclasses.field(default_factory=list)
    vector: list[float] | None = None
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Chunk":
        return cls(**d)
