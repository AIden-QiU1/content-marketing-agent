"""百炼多模态向量：文本与画面在同一向量空间。文档：
https://help.aliyun.com/zh/model-studio/multimodal-embedding-api-reference

- 查询：embed_text(query) → {"text": ...}
- 素材片段：embed_chunk(...) → 文本 + 关键帧融合为 1 个向量（qwen3-vl-embedding 的 enable_fusion）
维度默认 1024：pgvector 只能给 ≤2000 维建索引（docs/research/02 §1.1）。
"""

from __future__ import annotations

import math
from typing import Any

from . import media
from ._http import RemoteError, request_json

FUSION_MODELS = {"qwen3-vl-embedding"}


class DashScopeMultimodalEmbedder:
    def __init__(self, api_key: str, model: str = "qwen3-vl-embedding", dimension: int = 1024,
                 base_url: str = "https://dashscope.aliyuncs.com/api/v1", timeout: float = 60.0,
                 http=request_json, frame_fn=media.frame_jpeg) -> None:
        if not api_key:
            raise ValueError("DashScopeMultimodalEmbedder 需要 DASHSCOPE_API_KEY")
        self.api_key, self.model, self.dim = api_key, model, int(dimension)
        self.url = base_url.rstrip("/") + "/services/embeddings/multimodal-embedding/multimodal-embedding"
        self.timeout = timeout
        self._http, self._frame = http, frame_fn
        self.name = f"dashscope:{model}:{self.dim}"

    def _call(self, contents: list[dict[str, str]], fusion: bool) -> list[float]:
        params: dict[str, Any] = {"dimension": self.dim}
        if fusion:
            params["enable_fusion"] = True
        resp = self._http("POST", self.url, {"model": self.model, "input": {"contents": contents},
                                             "parameters": params},
                          headers={"Authorization": f"Bearer {self.api_key}"}, timeout=self.timeout)
        embs = (resp.get("output") or {}).get("embeddings") or []
        if len(embs) != 1:
            raise RemoteError(200, "UnexpectedEmbeddings", f"期望 1 个向量，实际 {len(embs)} 个", False)
        vec = [float(x) for x in embs[0]["embedding"]]
        if len(vec) != self.dim:
            raise RemoteError(200, "DimensionMismatch", f"期望 {self.dim} 维，实际 {len(vec)} 维", False)
        n = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / n for x in vec]

    def embed_text(self, text: str) -> list[float]:
        return self._call([{"text": text[:4000] or " "}], fusion=False)

    def embed_chunk(self, text: str, media_path: str, kind: str,
                    start_ts: float | None = None, end_ts: float | None = None) -> list[float]:
        contents: list[dict[str, str]] = []
        if text:
            contents.append({"text": text[:4000]})
        image = None
        if kind == "shot":
            mid = None if start_ts is None or end_ts is None else (start_ts + end_ts) / 2.0
            image = self._frame(media_path, mid)
        elif kind == "image":
            image = self._frame(media_path, None)
        if image:
            contents.append({"image": media.data_uri(image)})
        if not contents:
            contents.append({"text": " "})
        fusion = len(contents) > 1 and self.model in FUSION_MODELS
        if len(contents) > 1 and not fusion:
            contents = contents[-1:]  # 非融合模型只取画面，保证一段素材一个向量
        return self._call(contents, fusion=fusion)
