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
import shutil
import tempfile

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
                 credentials: tuple[str, str, str | None] | None = None,
                 public_endpoint: str | None = None, sign_client=None) -> None:
        if not bucket or not region:
            raise ValueError("OssFetcher 需要 OSS_BUCKET 与 OSS_REGION")
        self.bucket, self.prefix = bucket, prefix.strip("/")
        self.cache_dir = cache_dir or os.path.join(tempfile.gettempdir(), "brandvault-oss")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.url_ttl = datetime.timedelta(seconds=url_ttl_sec)
        self._client = client or self._make_client(region, endpoint, credentials)
        # 签给百炼等外部服务的 URL 必须是公网域名；下载可以走内网 endpoint（同地域 ECS 免流量费）
        if sign_client is not None:
            self._sign_client = sign_client
        elif client is None and (public_endpoint or (endpoint and "-internal" in endpoint)):
            self._sign_client = self._make_client(region, public_endpoint, credentials)
        else:
            self._sign_client = self._client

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
            if _status(exc) == 404:
                return False
            raise _map_error(exc, object_key) from None  # 鉴权 / 网络错误不能伪装成「对象不存在」

    def fetch(self, object_key: str) -> str:
        import alibabacloud_oss_v2 as oss

        full = self._full(object_key)
        # 每次拉取一个独立临时目录：同一 key 并发也互不干扰；保留原文件名（扩展名决定素材类型，
        # 规则打标用文件名分词），过长时截断主名保留扩展名
        d = tempfile.mkdtemp(prefix="obj-", dir=self.cache_dir)
        base = os.path.basename(full)
        stem, ext = os.path.splitext(base)
        if len(base.encode()) > 200:
            stem = stem.encode()[: 200 - len(ext.encode())].decode(errors="ignore")
        path = os.path.join(d, stem + ext)
        try:
            self._client.get_object_to_file(oss.GetObjectRequest(bucket=self.bucket, key=full), path)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(d, ignore_errors=True)
            raise _map_error(exc, object_key) from None
        if not os.path.exists(path):
            shutil.rmtree(d, ignore_errors=True)
            # alibabacloud-oss-v2 1.4.x：retry_max_attempts=1 时 get_object_to_file 不会发请求
            raise RuntimeError("OSS 下载未产生文件（检查 retry_max_attempts ≥ 2）")
        return path

    def release(self, path: str) -> None:
        root = os.path.abspath(self.cache_dir)
        d = os.path.dirname(os.path.abspath(path))
        if d.startswith(root + os.sep) and os.path.basename(d).startswith("obj-"):
            shutil.rmtree(d, ignore_errors=True)

    def url_for(self, object_key: str) -> str:
        import alibabacloud_oss_v2 as oss

        res = self._sign_client.presign(oss.GetObjectRequest(bucket=self.bucket, key=self._full(object_key)),
                                   expires=self.url_ttl)
        return res.url


def _status(exc: BaseException) -> int | None:
    """SDK 把 ServiceError 包在 OperationError 里；HEAD 的错误没有响应体，只能看状态码。"""
    seen = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, "code", None)
        if code in ("NoSuchKey", "NotFound"):
            return 404
        if code == "AccessDenied":
            return 403
        st = getattr(cur, "status_code", None)
        if isinstance(st, int):
            return st
        nxt = cur.unwrap() if hasattr(cur, "unwrap") else None
        cur = nxt if isinstance(nxt, BaseException) and nxt is not cur else (cur.__cause__ or cur.__context__)
    return None


def _map_error(exc: BaseException, object_key: str):
    """OSS 错误 → 契约错误码：不存在 / 无权限是调用方问题（E5004，不可重试）；其余当暂时不可用。"""
    from brandvault_api.errors import ApiError

    st = _status(exc)
    if st == 404:
        return object_unavailable(f"对象不存在：{object_key}")
    if st == 403:
        return object_unavailable(f"无权读取对象（检查 RAM 授权）：{object_key}")
    if st is not None and 400 <= st < 500:
        return object_unavailable(f"对象存储拒绝请求（HTTP {st}）：{object_key}")
    return ApiError(503, "E5006", "对象存储暂时不可用，请稍后重试", True)
