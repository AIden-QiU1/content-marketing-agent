"""存储层：SQLite 元数据 + 内存向量索引。

MVP 刻意不引入 Qdrant/Milvus：先把**数据模型、幂等语义、检索融合**跑通，
向量库通过 `VectorIndex` 协议替换（见 docs/asset-library-design.md 的选型依据）。
"""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Iterable, Protocol

from .models import Asset, BrandProfile, Chunk

_SCHEMA = """
CREATE TABLE IF NOT EXISTS brands (
    brand_id TEXT PRIMARY KEY,
    payload  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assets (
    asset_uid TEXT PRIMARY KEY,
    brand_id  TEXT NOT NULL,
    payload   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_brand ON assets(brand_id);
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id  TEXT PRIMARY KEY,
    asset_uid TEXT NOT NULL,
    brand_id  TEXT NOT NULL,
    kind      TEXT NOT NULL,
    payload   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_asset ON chunks(asset_uid);
CREATE INDEX IF NOT EXISTS idx_chunks_brand ON chunks(brand_id);
CREATE TABLE IF NOT EXISTS stage_cache (
    cache_key TEXT PRIMARY KEY,
    asset_uid TEXT NOT NULL,
    stage     TEXT NOT NULL,
    payload   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_asset ON stage_cache(asset_uid);
"""


class VectorIndex(Protocol):
    def upsert(self, point_id: str, vector: list[float]) -> None: ...
    def delete(self, point_id: str) -> None: ...
    def search(
        self, vector: list[float], top_k: int, allowed_ids: set[str] | None = None
    ) -> list[tuple[str, float]]: ...


class FlatVectorIndex:
    """暴力余弦检索。素材量 < 10 万时完全够用；再往上换 Qdrant/Milvus。"""

    def __init__(self) -> None:
        self._v: dict[str, list[float]] = {}

    def upsert(self, point_id: str, vector: list[float]) -> None:
        self._v[point_id] = list(vector)

    def delete(self, point_id: str) -> None:
        self._v.pop(point_id, None)

    def __len__(self) -> int:
        return len(self._v)

    def search(
        self, vector: list[float], top_k: int, allowed_ids: set[str] | None = None
    ) -> list[tuple[str, float]]:
        q_norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        scored: list[tuple[str, float]] = []
        for pid, vec in self._v.items():
            if allowed_ids is not None and pid not in allowed_ids:
                continue
            if len(vec) != len(vector):
                continue
            dot = sum(a * b for a, b in zip(vec, vector))
            norm = math.sqrt(sum(x * x for x in vec)) or 1.0
            scored.append((pid, dot / (q_norm * norm)))
        scored.sort(key=lambda kv: kv[1], reverse=True)
        return scored[:top_k]


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    # ---- brands ----
    def save_brand(self, brand: BrandProfile) -> None:
        self.conn.execute(
            "INSERT INTO brands(brand_id,payload) VALUES(?,?) "
            "ON CONFLICT(brand_id) DO UPDATE SET payload=excluded.payload",
            (brand.brand_id, json.dumps(brand.to_dict(), ensure_ascii=False)),
        )
        self.conn.commit()

    def get_brand(self, brand_id: str) -> BrandProfile | None:
        row = self.conn.execute(
            "SELECT payload FROM brands WHERE brand_id=?", (brand_id,)
        ).fetchone()
        return BrandProfile.from_dict(json.loads(row["payload"])) if row else None

    # ---- assets ----
    def upsert_asset(self, asset: Asset) -> None:
        self.conn.execute(
            "INSERT INTO assets(asset_uid,brand_id,payload) VALUES(?,?,?) "
            "ON CONFLICT(asset_uid) DO UPDATE SET brand_id=excluded.brand_id, payload=excluded.payload",
            (asset.asset_uid, asset.brand_id, json.dumps(asset.to_dict(), ensure_ascii=False)),
        )
        self.conn.commit()

    def get_asset(self, asset_uid: str) -> Asset | None:
        row = self.conn.execute(
            "SELECT payload FROM assets WHERE asset_uid=?", (asset_uid,)
        ).fetchone()
        return Asset.from_dict(json.loads(row["payload"])) if row else None

    def list_assets(self, brand_id: str | None = None) -> list[Asset]:
        if brand_id:
            rows = self.conn.execute(
                "SELECT payload FROM assets WHERE brand_id=? ORDER BY asset_uid", (brand_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT payload FROM assets ORDER BY asset_uid").fetchall()
        return [Asset.from_dict(json.loads(r["payload"])) for r in rows]

    # ---- chunks ----
    def replace_chunks(self, asset_uid: str, chunks: Iterable[Chunk]) -> None:
        """整体替换某资产的检索单元。

        配合确定性 chunk_id，实现"先 upsert 新片段、再删孤儿"的零停机更新。
        """
        chunks = list(chunks)
        keep = {c.chunk_id for c in chunks}
        existing = {
            r["chunk_id"]
            for r in self.conn.execute(
                "SELECT chunk_id FROM chunks WHERE asset_uid=?", (asset_uid,)
            ).fetchall()
        }
        for c in chunks:
            self.conn.execute(
                "INSERT INTO chunks(chunk_id,asset_uid,brand_id,kind,payload) VALUES(?,?,?,?,?) "
                "ON CONFLICT(chunk_id) DO UPDATE SET payload=excluded.payload, kind=excluded.kind",
                (
                    c.chunk_id,
                    c.asset_uid,
                    c.brand_id,
                    c.kind,
                    json.dumps(c.to_dict(), ensure_ascii=False),
                ),
            )
        for orphan in existing - keep:
            self.conn.execute("DELETE FROM chunks WHERE chunk_id=?", (orphan,))
        self.conn.commit()

    def chunks(
        self, brand_id: str | None = None, asset_uid: str | None = None, kind: str | None = None
    ) -> list[Chunk]:
        sql = "SELECT payload FROM chunks WHERE 1=1"
        args: list[Any] = []
        if brand_id:
            sql += " AND brand_id=?"
            args.append(brand_id)
        if asset_uid:
            sql += " AND asset_uid=?"
            args.append(asset_uid)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY chunk_id"
        return [
            Chunk.from_dict(json.loads(r["payload"]))
            for r in self.conn.execute(sql, args).fetchall()
        ]

    def get_chunk(self, chunk_id: str) -> Chunk | None:
        row = self.conn.execute(
            "SELECT payload FROM chunks WHERE chunk_id=?", (chunk_id,)
        ).fetchone()
        return Chunk.from_dict(json.loads(row["payload"])) if row else None

    # ---- stage cache ----
    def get_stage_cache(self, cache_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT payload FROM stage_cache WHERE cache_key=?", (cache_key,)
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    def set_stage_cache(self, cache_key: str, asset_uid: str, stage: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO stage_cache(cache_key,asset_uid,stage,payload) VALUES(?,?,?,?) "
            "ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload",
            (cache_key, asset_uid, stage, json.dumps(payload, ensure_ascii=False)),
        )
        self.conn.commit()

    def clear_stage_cache(self, asset_uid: str, stage: str | None = None) -> None:
        if stage:
            self.conn.execute(
                "DELETE FROM stage_cache WHERE asset_uid=? AND stage=?", (asset_uid, stage)
            )
        else:
            self.conn.execute("DELETE FROM stage_cache WHERE asset_uid=?", (asset_uid,))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
