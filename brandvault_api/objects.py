"""对象存储抽象。

契约原则 1：AI 侧只接收对象存储 key，文件由浏览器签名直传，后端不中转文件流。
MVP 用本地目录模拟 OSS；生产替换为 OSS 下载到任务级临时目录（只读）。
"""

from __future__ import annotations

import pathlib
from typing import Protocol

from .errors import object_unavailable


class ObjectFetcher(Protocol):
    name: str

    def exists(self, object_key: str) -> bool: ...

    def fetch(self, object_key: str) -> str:
        """返回本地可读路径。"""
        ...


class LocalDirFetcher:
    """把 object_key 解析为 root 下的相对路径；拒绝越界（../、绝对路径）。"""

    name = "local-dir"

    def __init__(self, root: str) -> None:
        self.root = pathlib.Path(root).resolve()

    def _resolve(self, object_key: str) -> pathlib.Path:
        key = (object_key or "").replace("\\", "/")
        if not key or key.startswith("/") or ":" in key.split("/")[0]:
            raise object_unavailable(f"非法 object_key：{object_key!r}")
        p = (self.root / key).resolve()
        if p != self.root and self.root not in p.parents:
            raise object_unavailable(f"object_key 越界：{object_key!r}")
        return p

    def exists(self, object_key: str) -> bool:
        try:
            return self._resolve(object_key).is_file()
        except Exception:  # noqa: BLE001 - 非法 key 一律视为不存在
            return False

    def fetch(self, object_key: str) -> str:
        p = self._resolve(object_key)
        if not p.is_file():
            raise object_unavailable(f"对象不存在：{object_key}")
        return str(p)
