"""混合检索：dense 向量 + BM25 稀疏，用 RRF 融合。

三条设计约束（都对应真实故障模式）：
1. **授权过滤在排序之前**：先算出"可用候选集"，再检索。绝不能先检索出到期素材再删。
2. **RRF 而不是分数加权**：dense 余弦与 BM25 分数不同量纲，直接加权需要反复调参；
   RRF 只用名次，天然鲁棒（k=60 是业界默认）。
3. **返回时间坐标**：命中结果带 (asset_uid, start_ts, end_ts)，可直接喂 ffmpeg 精剪。
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Callable

from .compliance import check_license
from .models import Chunk
from .stages import Embedder
from .store import FlatVectorIndex, Store, VectorIndex
from .text import bm25_scores

RRF_K = 60
log = logging.getLogger("brandvault.retrieval")


@dataclasses.dataclass
class SearchHit:
    chunk_id: str
    asset_uid: str
    score: float
    dense_rank: int | None
    bm25_rank: int | None
    text: str
    kind: str
    start_ts: float | None
    end_ts: float | None
    tags: list[str]
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class HybridSearch:
    def __init__(
        self,
        store: Store,
        embedder: Embedder,
        index: VectorIndex | None = None,
        reranker: Callable[[str, list[SearchHit]], list[SearchHit]] | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.index = index or FlatVectorIndex()
        self.reranker = reranker
        self._indexed = False

    # ---- 索引同步 ----
    def rebuild_index(self) -> int:
        """从 store 全量重建向量索引。

        生产环境用确定性 point_id 做"先 upsert 新向量、再删孤儿"，实现零停机重建；
        这里内存索引直接重建，语义一致。
        """
        if isinstance(self.index, FlatVectorIndex):
            self.index = FlatVectorIndex()
        n = 0
        for c in self.store.chunks():
            if c.vector:
                self.index.upsert(c.chunk_id, c.vector)
                n += 1
        self._indexed = True
        return n

    def _ensure_index(self) -> None:
        if not self._indexed:
            self.rebuild_index()

    # ---- 候选集（授权/品牌/类型过滤都在这里）----
    def candidates(
        self,
        brand_id: str | None = None,
        kind: str | None = None,
        channel: str | None = None,
        day: str | None = None,
        require_commercial: bool = True,
    ) -> dict[str, Chunk]:
        chunks = self.store.chunks(brand_id=brand_id, kind=kind)
        if day is None:
            import datetime

            day = datetime.date.today().isoformat()
        out: dict[str, Chunk] = {}
        for c in chunks:
            asset = self.store.get_asset(c.asset_uid)
            if asset is None:
                continue
            if asset.status != "ready":
                continue
            if require_commercial or channel:
                violations = check_license(asset.license, day, channel)
                if any(v.severity == "blocker" for v in violations):
                    continue
                # 可商用检索时，「没有授权记录」与「非商用授权」同样不能进候选集（契约 §3.2）
                if require_commercial and any(
                    v.code in ("LICENSE_NOT_COMMERCIAL", "LICENSE_MISSING") for v in violations
                ):
                    continue
            out[c.chunk_id] = c
        return out

    # ---- 检索 ----
    def search(
        self,
        query: str,
        top_k: int = 10,
        brand_id: str | None = None,
        kind: str | None = None,
        channel: str | None = None,
        day: str | None = None,
        require_commercial: bool = True,
        dense_top_k: int = 50,
        bm25_top_k: int = 50,
    ) -> list[SearchHit]:
        self._ensure_index()
        allowed = self.candidates(
            brand_id=brand_id,
            kind=kind,
            channel=channel,
            day=day,
            require_commercial=require_commercial,
        )
        if not allowed:
            return []

        # dense：查询向量拿不到（外部向量服务故障）时退化为只用 BM25，检索不能整体失败
        embed_query = getattr(self.embedder, "embed_query", None) or self.embedder.embed_text
        try:
            qvec = embed_query(query)
        except Exception:  # noqa: BLE001
            log.warning("query embedding failed, falling back to BM25 only", exc_info=True)
            qvec = None
        dense = self.index.search(qvec, dense_top_k, set(allowed.keys())) if qvec else []
        dense_rank = {pid: i + 1 for i, (pid, _) in enumerate(dense)}

        # sparse
        docs = {cid: " ".join(x for x in [c.text, " ".join(c.tags)] if x) for cid, c in allowed.items()}
        sparse = bm25_scores(query, docs)
        sparse_sorted = sorted(sparse.items(), key=lambda kv: kv[1], reverse=True)[:bm25_top_k]
        bm25_rank = {cid: i + 1 for i, (cid, _) in enumerate(sparse_sorted)}

        # RRF 融合
        fused: dict[str, float] = {}
        for cid, r in dense_rank.items():
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + r)
        for cid, r in bm25_rank.items():
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + r)

        ranked = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
        hits: list[SearchHit] = []
        for cid, score in ranked:
            c = allowed[cid]
            hits.append(
                SearchHit(
                    chunk_id=cid,
                    asset_uid=c.asset_uid,
                    score=round(score, 6),
                    dense_rank=dense_rank.get(cid),
                    bm25_rank=bm25_rank.get(cid),
                    text=c.text,
                    kind=c.kind,
                    start_ts=c.start_ts,
                    end_ts=c.end_ts,
                    tags=list(c.tags),
                    meta=dict(c.meta),
                )
            )
        if self.reranker:
            hits = self.reranker(query, hits)
        return hits
