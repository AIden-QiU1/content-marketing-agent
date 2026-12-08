"""阶段适配器：把重模型/外部工具挡在协议后面。

MVP 全部提供**可运行的降级实现**，保证无 GPU / 无 ffmpeg / 无网络也能跑通全链路并测试：
- Embedder  → `HashEmbedder`（确定性哈希向量，**仅用于打通流程与测试，不是语义向量**）
- Prober    → `FFprobeProber`（有 ffprobe 用 ffprobe，没有按扩展名推断）
- SceneDetector → `FixedWindowSceneDetector`（默认按固定窗口切，PySceneDetect 可替换）
- Transcriber → `NullTranscriber`（faster-whisper 可替换）
- Tagger    → `RuleTagger`（文件名 + 手动标签；VLM 打标可替换）

生产替换点见 docs/asset-library-design.md。
"""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import subprocess
from typing import Any, Protocol

from .models import AssetType
from .text import tokenize

_EXT_TYPE = {
    ".jpg": AssetType.IMAGE,
    ".jpeg": AssetType.IMAGE,
    ".png": AssetType.IMAGE,
    ".webp": AssetType.IMAGE,
    ".mp4": AssetType.VIDEO,
    ".mov": AssetType.VIDEO,
    ".mkv": AssetType.VIDEO,
    ".mp3": AssetType.AUDIO,
    ".wav": AssetType.AUDIO,
    ".m4a": AssetType.AUDIO,
    ".pdf": AssetType.DOC,
    ".docx": AssetType.DOC,
    ".md": AssetType.DOC,
}


class Embedder(Protocol):
    """文本向量化。检索时的查询向量也由它生成，所以摄入与检索必须用同一个实例 / 配置。

    可选能力：实现 ``embed_chunk(text, media_path, kind, start_ts, end_ts)`` 即被视为多模态，
    embed 阶段会把画面和文本一起交给它；查询仍走 ``embed_text``，两者须在同一向量空间。
    """

    dim: int
    name: str

    def embed_text(self, text: str) -> list[float]: ...


class Prober(Protocol):
    name: str

    def probe(self, path: str) -> dict[str, Any]: ...


class SceneDetector(Protocol):
    name: str

    def detect(self, path: str, duration: float | None) -> list[tuple[float, float]]: ...


class Transcriber(Protocol):
    """返回 [{"start": 秒, "end": 秒, "text": str}, ...]。

    可选：类属性 ``accepts_url = True`` 时，调用方会额外传 ``url=``（对象存储签发的公网地址）。
    """

    name: str

    def transcribe(self, path: str) -> list[dict[str, Any]]: ...


class Tagger(Protocol):
    name: str

    def tag(self, asset_path: str, text: str, manual_tags: list[str]) -> list[str]: ...


class HashEmbedder:
    """确定性哈希向量（bag-of-token 投影 + L2 归一化）。

    用途：让检索链路、RRF 融合、幂等重建都能在无模型环境下被真实测试。
    **不可用于生产语义检索** —— 生产替换为 Qwen3-VL-Embedding / BGE-M3 之类。
    """

    def __init__(self, dim: int = 256, name: str = "hash-v1") -> None:
        self.dim = dim
        self.name = name

    def embed_text(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for tok in tokenize(text):
            h = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "big") % self.dim
            sign = 1.0 if h[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]


class FFprobeProber:
    """有 ffprobe 就用真实探测，没有就按扩展名推断（并标记 degraded）。"""

    name = "ffprobe-or-ext"

    def probe(self, path: str) -> dict[str, Any]:
        ext = os.path.splitext(path)[1].lower()
        out: dict[str, Any] = {
            "asset_type": (_EXT_TYPE.get(ext) or AssetType.OTHER).value,
            "mime": "",
            "duration_sec": None,
            "width": None,
            "height": None,
            "degraded": True,
        }
        if not shutil.which("ffprobe"):
            return out
        try:
            proc = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    path,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return out
            import json

            info = json.loads(proc.stdout)
            fmt = info.get("format", {})
            dur = fmt.get("duration")
            out["duration_sec"] = float(dur) if dur else None
            out["mime"] = fmt.get("format_name", "")
            for st in info.get("streams", []):
                if st.get("codec_type") == "video":
                    out["width"] = st.get("width")
                    out["height"] = st.get("height")
                    break
            out["degraded"] = False
        except Exception:  # noqa: BLE001 - 探测失败不应阻断入库
            return out
        return out


class FixedWindowSceneDetector:
    """固定窗口切分。PySceneDetect 不可用时的兜底，保证时间坐标始终存在。"""

    def __init__(self, window_sec: float = 5.0, name: str = "fixed-window") -> None:
        self.window_sec = window_sec
        self.name = name

    def detect(self, path: str, duration: float | None) -> list[tuple[float, float]]:
        if not duration or duration <= 0:
            return [(0.0, 0.0)]
        spans: list[tuple[float, float]] = []
        t = 0.0
        while t < duration:
            spans.append((round(t, 3), round(min(duration, t + self.window_sec), 3)))
            t += self.window_sec
        return spans


class NullTranscriber:
    """不转写。生产替换为 faster-whisper（词级时间戳）。"""

    name = "null"

    def transcribe(self, path: str) -> list[dict[str, Any]]:
        return []


class RuleTagger:
    """规则打标：文件名分词 + 手动标签。生产替换为 VLM 打标（主体/场景/人物/卖点）。"""

    name = "rule-v1"

    def tag(self, asset_path: str, text: str, manual_tags: list[str]) -> list[str]:
        base = os.path.splitext(os.path.basename(asset_path))[0]
        raw = [t for t in re_split(base) if len(t) >= 2]
        tags = []
        for t in raw + list(manual_tags):
            t = t.strip()
            if t and t not in tags:
                tags.append(t)
        return tags


def re_split(name: str) -> list[str]:
    for sep in ("_", "-", ".", " "):
        name = name.replace(sep, " ")
    return [p for p in name.split(" ") if p]
