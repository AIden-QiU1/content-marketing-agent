"""阿里云 OSS 对象存储（alibabacloud-oss-v2，V4 签名）。

- fetch(key)：下载到本地临时目录，任务结束 release() 删除
- url_for(key)：签发短期 GET URL，交给只收 URL 的云端模型（Paraformer、视频向量）
凭据走环境变量 OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET（可选 OSS_SESSION_TOKEN），
生产建议用 ECS RAM 角色 + STS，不把长期 AK 写进镜像。
"""

from __future__ import annotations

import datetime
import hashlib
import os
import tempfile
import threading

from brandvault_api.errors import object_unavailable


def validate_key(object_key: str) -> str:
    key = (object_key or "").replace("\\", "/")
    parts = key.split("/")
    if not key or key.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\x00" in key:
        raise object_unavailable(f"非法 object_key：{object_key!r}")
    return key


class OssFetcher:
    name = "oss"

    def __init__(self, bucket: str, region: str, endpoint: str | None = None, prefix: str = "",
                 cache_dir: str | None = None, url_ttl_sec: int = 3600, client=None,
                 credentials: tuple[str, str, str | None] | None = None) -> None:
        if not bucket or not region:
            raise ValueError("OssFetcher 需要 OSS_BUCKET 与 OSS_REGION")
        self.bucket, self.prefix = bucket, prefix.strip("/")
        self.cache_dir = cache_dir or os.path.join(tempfile.gettempdir(), "brandvault-oss")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.url_ttl = datetime.timedelta(seconds=url_ttl_sec)
        self._client = client or self._make_client(region, endpoint, credentials)

    @staticmethod
    def _make_client(region: str, endpoint: str | None, credentials=None):
        import alibabacloud_oss_v2 as oss

        cfg = oss.config.load_default()
        if credentials:
            ak, sk, token = credentials
            cfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk, token)
        else:
            cfg.credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()
        cfg.region = region
        if endpoint:
            cfg.endpoint = endpoint
        return oss.Client(cfg)

    def _full(self, object_key: str) -> str:
        key = validate_key(object_key)
        return f"{self.prefix}/{key}" if self.prefix else key

    def exists(self, object_key: str) -> bool:
        import alibabacloud_oss_v2 as oss

        try:
            self._client.head_object(oss.HeadObjectRequest(bucket=self.bucket, key=self._full(object_key)))
            return True
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return False
            raise  # 鉴权 / 网络错误不能伪装成「对象不存在」

    def fetch(self, object_key: str) -> str:
        import alibabacloud_oss_v2 as oss

        full = self._full(object_key)
        # 保留原文件名：扩展名决定素材类型，规则打标也会用文件名分词
        d = os.path.join(self.cache_dir, hashlib.sha256(full.encode()).hexdigest()[:24])
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, os.path.basename(full))
        tmp = os.path.join(d, f".part{os.getpid()}-{threading.get_ident()}")
        try:
            self._client.get_object_to_file(oss.GetObjectRequest(bucket=self.bucket, key=full), tmp)
        except Exception as exc:  # noqa: BLE001
            if os.path.exists(tmp):
                os.unlink(tmp)
            if _is_not_found(exc):
                raise object_unavailable(f"对象不存在：{object_key}") from None
            raise
        if not os.path.exists(tmp):
            # alibabacloud-oss-v2 1.4.x：retry_max_attempts=1 时 get_object_to_file 不会发请求
            raise RuntimeError("OSS 下载未产生文件（检查 retry_max_attempts ≥ 2）")
        os.replace(tmp, path)
        return path

    def release(self, path: str) -> None:
        root = os.path.abspath(self.cache_dir)
        if os.path.abspath(path).startswith(root + os.sep) and os.path.exists(path):
            os.unlink(path)
            try:
                os.rmdir(os.path.dirname(path))
            except OSError:
                pass

    def url_for(self, object_key: str) -> str:
        import alibabacloud_oss_v2 as oss

        res = self._client.presign(oss.GetObjectRequest(bucket=self.bucket, key=self._full(object_key)),
                                   expires=self.url_ttl)
        return res.url


def _is_not_found(exc: BaseException) -> bool:
    """SDK 把 ServiceError 包在 OperationError 里；HEAD 的 404 没有响应体，只能看状态码。"""
    seen = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, "status_code", None) == 404 or getattr(cur, "code", None) in ("NoSuchKey", "NotFound"):
            return True
        nxt = cur.unwrap() if hasattr(cur, "unwrap") else None
        cur = nxt if isinstance(nxt, BaseException) and nxt is not cur else (cur.__cause__ or cur.__context__)
    return False
