"""最小 JSON-over-HTTP 客户端（标准库）：超时、有限重试、错误分类。

只对 429 / 5xx / 网络错误重试；4xx 立即失败（参数或鉴权错误，重试无意义）。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any


class RemoteError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, retryable: bool):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code, self.message, self.retryable = status, code, message, retryable


def request_json(
    method: str,
    url: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
    max_attempts: int = 3,
    backoff: float = 1.0,
    sleep=time.sleep,
) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    # 无请求体时不带 Content-Type：OSS V1 预签名 URL 的签名串包含 Content-Type，多带一个会 403
    hdrs = {**({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})}
    last: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b"{}")
            except Exception:  # noqa: BLE001
                payload = {}
            retryable = e.code == 429 or e.code >= 500
            last = RemoteError(e.code, str(payload.get("code", "")), str(payload.get("message", ""))[:300], retryable)
            if not retryable:
                raise last from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = RemoteError(0, "NetworkError", type(e).__name__, True)
        if attempt < max_attempts:
            sleep(backoff * (2 ** (attempt - 1)))
    assert last is not None
    raise last
