"""FastAPI 路由。

纪律（契约 §1）：路由全部是同步 def，由 FastAPI 线程池执行；重活（解析管道）只在执行器里跑，
HTTP 层只做「校验 → 入队 → 返回 task_id」。

启动：uvicorn brandvault_api.app:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import contextlib
import hmac

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, errors, schemas
from .service import BrandvaultService, Settings

_ERR = {
    400: {"model": schemas.ErrorBody, "description": "E5001 请求体校验失败"},
    401: {"model": schemas.ErrorBody, "description": "E5008 令牌缺失或错误"},
    404: {"model": schemas.ErrorBody, "description": "E5002 资源不存在"},
}


def create_app(service: BrandvaultService | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or (service.settings if service else Settings.from_env())
    holder: dict[str, BrandvaultService] = {}
    if service is not None:
        holder["svc"] = service

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        if "svc" not in holder:
            holder["svc"] = BrandvaultService(settings)
        yield
        holder["svc"].shutdown()

    app = FastAPI(
        title="brandvault AI API",
        version=__version__,
        description="AI 侧品牌素材库服务。契约见 docs/api-contract.md；时间坐标单位一律为秒（浮点）。",
        lifespan=lifespan,
    )

    def svc() -> BrandvaultService:
        if "svc" not in holder:  # 未走 lifespan（如直接构造 TestClient 不进上下文）
            holder["svc"] = BrandvaultService(settings)
        return holder["svc"]

    def auth(authorization: str | None = Header(default=None)) -> None:
        token = settings.api_token
        if not token:
            return
        expected = f"Bearer {token}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise errors.unauthorized()

    @app.exception_handler(errors.ApiError)
    async def _api_error(_req: Request, exc: errors.ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=exc.body())

    @app.exception_handler(RequestValidationError)
    async def _validation(_req: Request, exc: RequestValidationError) -> JSONResponse:
        parts = []
        for e in exc.errors()[:5]:
            loc = ".".join(str(x) for x in e.get("loc", []) if x != "body")
            parts.append(f"{loc}: {e.get('msg')}")
        return JSONResponse(status_code=400, content=errors.bad_request("；".join(parts)).body())

    deps = [Depends(auth)]

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    @app.post("/ai/brands", response_model=schemas.BrandProfile, dependencies=deps, responses=_ERR,
              summary="创建 / 更新品牌档案（同 brand_id 幂等更新）")
    def upsert_brand(body: schemas.BrandProfile) -> schemas.BrandProfile:
        return svc().upsert_brand(body)

    @app.post("/ai/assets/ingest", status_code=202, response_model=schemas.IngestAccepted, dependencies=deps,
              responses={**_ERR,
                         409: {"model": schemas.ErrorBody, "description": "E5003 同一文件已归属其他品牌"},
                         422: {"model": schemas.ErrorBody, "description": "E5004 对象不存在或无读取权限"}},
              summary="提交素材解析任务（异步，只返回 task_id）")
    def ingest(body: schemas.IngestRequest) -> schemas.IngestAccepted:
        return svc().submit_ingest(body)

    @app.get("/ai/tasks/{task_id}", response_model=schemas.TaskOut, dependencies=deps, responses=_ERR,
             summary="查询解析状态")
    def get_task(task_id: str) -> schemas.TaskOut:
        return svc().get_task(task_id)

    @app.post("/ai/search", response_model=schemas.SearchResponse, dependencies=deps, responses=_ERR,
              summary="混合检索（dense + BM25，RRF 融合；授权在排序前过滤）")
    def search(body: schemas.SearchRequest) -> schemas.SearchResponse:
        return svc().search(body)

    @app.get("/ai/assets/{asset_uid}", response_model=schemas.AssetOut, dependencies=deps, responses=_ERR,
             summary="素材详情（含检索单元、标签、合规结果）")
    def get_asset(asset_uid: str) -> schemas.AssetOut:
        return svc().get_asset(asset_uid)

    @app.post("/ai/compliance/check", response_model=schemas.ComplianceCheckResponse, dependencies=deps,
              responses=_ERR, summary="单次合规检查（违规是 200 + violations，不是错误）")
    def compliance_check(body: schemas.ComplianceCheckRequest) -> schemas.ComplianceCheckResponse:
        return svc().check_compliance(body)

    return app


def __getattr__(name: str):  # 惰性创建，避免 import 时就建库
    if name == "app":
        return create_app()
    raise AttributeError(name)
