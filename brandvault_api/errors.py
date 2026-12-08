"""AI 侧 HTTP 错误码（契约 §6）。

HTTP 错误码与合规违规码是两套东西：违规是 200 + violations[]，不是错误。
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass
class ApiError(Exception):
    http_status: int
    error_code: str
    message: str
    retryable: bool = False

    def body(self) -> dict:
        return {"error_code": self.error_code, "message": self.message, "retryable": self.retryable}


def bad_request(msg: str) -> ApiError:
    return ApiError(400, "E5001", msg, False)


def not_found(msg: str) -> ApiError:
    return ApiError(404, "E5002", msg, False)


def conflict(msg: str) -> ApiError:
    return ApiError(409, "E5003", msg, False)


def object_unavailable(msg: str) -> ApiError:
    return ApiError(422, "E5004", msg, False)


def unavailable(msg: str) -> ApiError:
    return ApiError(503, "E5006", msg, True)


def unauthorized(msg: str = "缺少或错误的访问令牌") -> ApiError:
    # 契约草案未定义鉴权失败码，I1 补 E5008，冻结时确认
    return ApiError(401, "E5008", msg, False)


# 任务失败时写入任务表的错误码（不是 HTTP 响应）
TASK_PIPELINE_FAILED = "E5007"  # 管道内部失败，可重试
TASK_OBJECT_MISMATCH = "E5004"  # 对象不存在 / 内容哈希与提交不一致，不可重试
