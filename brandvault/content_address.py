"""内容寻址与确定性 ID。

三条硬规矩（都来自真实踩坑）：
1. 同一份字节 → 同一个 asset_uid：重复上传不会产生重复资产。
2. 同一个 (asset_uid, stage, 版本) → 同一个 point_id：换 embedding 模型时可以
   "先 upsert 新向量、再删孤儿"，实现零停机重建索引。
3. 阶段缓存键包含输入指纹：只重跑真正变了的那一段，不重跑转码/ASR。
"""

from __future__ import annotations

import hashlib
import os
import uuid

NAMESPACE = uuid.UUID("6f1d2c1e-6a1e-5f0a-9a3d-2b7c4e8f0a11")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def asset_uid_from_sha256(sha256: str) -> str:
    """资产 UID 由内容哈希派生，不依赖文件名/路径/上传时间。"""
    return "ast_" + sha256[:32]


def deterministic_point_id(*parts: str) -> str:
    """确定性 point_id：同一逻辑对象永远映射到同一主键。"""
    return str(uuid.uuid5(NAMESPACE, "|".join(str(p) for p in parts)))


def stage_cache_key(asset_uid: str, stage: str, stage_version: str, input_fingerprint: str) -> str:
    return sha256_bytes(
        "|".join([asset_uid, stage, stage_version, input_fingerprint]).encode("utf-8")
    )[:40]


def file_fingerprint(path: str) -> str:
    """便宜的文件指纹：大小 + mtime + 头尾各 64KB 的哈希。

    用于"文件没变就跳过重算 sha256"的快速路径；最终 asset_uid 仍用全量 sha256。
    """
    st = os.stat(path)
    h = hashlib.sha256()
    h.update(f"{st.st_size}|{int(st.st_mtime)}".encode("utf-8"))
    with open(path, "rb") as fh:
        h.update(fh.read(65536))
        if st.st_size > 65536:
            fh.seek(max(0, st.st_size - 65536))
            h.update(fh.read(65536))
    return h.hexdigest()
