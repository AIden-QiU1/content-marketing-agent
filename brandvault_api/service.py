"""业务逻辑层：不依赖 FastAPI，可直接单测。

线程模型：HTTP 请求线程与执行器线程各自开 SQLite 连接（Store 与 TaskStore 都按调用建连），
数据库开启 WAL。向量索引是进程内缓存，按「代数」失效：每完成一个摄入任务代数 +1，
下次检索时重建。换成外部 Worker 后，代数要改为存库（见 ADR-001）。
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import logging
import os
import sqlite3
import threading
from typing import Any, Callable

from brandvault import (
    Asset,
    AssetType,
    BrandProfile,
    FFprobeProber,
    FixedWindowSceneDetector,
    HashEmbedder,
    HybridSearch,
    License,
    LogoRules,
    NullTranscriber,
    RuleTagger,
    Store,
    asset_uid_from_sha256,
    build_default_pipeline,
    build_default_stages,
    check_banned_words,
    check_color,
    check_license,
    check_logo_placement,
    compliance_score,
    sha256_file,
)
from brandvault.pipeline import Stage
from brandvault.store import FlatVectorIndex

from . import errors, schemas
from .objects import LocalDirFetcher, ObjectFetcher
from .tasks import STAGE_TO_STATUS, Executor, TaskStore, ThreadPoolTaskExecutor, init_db, now_iso

log = logging.getLogger("brandvault_api.service")

_NON_TERMINAL = ("queued", *STAGE_TO_STATUS.values())

_EXT_TYPE = {
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".webp": "image", ".gif": "image",
    ".mp4": "video", ".mov": "video", ".mkv": "video", ".webm": "video",
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".aac": "audio",
    ".svg": "logo", ".pdf": "doc", ".txt": "doc", ".md": "doc", ".docx": "doc",
}


@dataclasses.dataclass
class Adapters:
    """重模型适配器工厂。默认是降级实现；I2 替换为真实模型。

    embedder 必须在摄入与检索两端一致，所以这里存实例而不是工厂。
    """

    embedder: Any = dataclasses.field(default_factory=HashEmbedder)
    prober: Callable[[], Any] = FFprobeProber
    scene_detector: Callable[[], Any] = FixedWindowSceneDetector
    transcriber: Callable[[], Any] = NullTranscriber
    tagger: Callable[[], Any] = RuleTagger


@dataclasses.dataclass
class Settings:
    db_path: str = "var/brandvault.db"
    object_root: str = "var/objects"
    api_token: str | None = None
    auth_disabled: bool = False  # 未配置 token 时必须显式打开，防止联调环境漏配后静默不鉴权
    workers: int = 4  # 云端 ASR 轮询会占住线程（最长 15 分钟），太少会让图片入库也排队

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("BRANDVAULT_DB", cls.db_path),
            object_root=os.environ.get("BRANDVAULT_OBJECT_ROOT", cls.object_root),
            api_token=os.environ.get("BRANDVAULT_API_TOKEN") or None,
            auth_disabled=os.environ.get("BRANDVAULT_AUTH_DISABLED") == "1",
            workers=int(os.environ.get("BRANDVAULT_WORKERS", cls.workers)),
        )


def pipeline_version(stages: list[Stage]) -> str:
    """管道版本 = 各阶段名与版本的摘要。阶段升级 → 新版本 → 允许同一素材重新建任务。"""
    sig = "|".join(f"{s.name}:{s.version}" for s in stages)
    return "pv_" + hashlib.sha256(sig.encode()).hexdigest()[:12]


class ProcessLock:
    """单进程守卫：任务恢复与检索索引代数都在进程内，多进程共享一个库会重复执行任务。

    workers 只能是 1；横向扩展前先按 ADR-001 换执行器。
    """

    def __init__(self, db_path: str) -> None:
        self.path = os.path.abspath(db_path) + ".lock"
        self._fh = None

    def acquire(self) -> None:
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise RuntimeError(
                f"另一个 brandvault_api 进程正在使用 {self.path}；本服务只支持单进程（uvicorn --workers 1）"
            ) from exc
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class _IndexCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.generation = 0
        self._built = -1
        self._index = FlatVectorIndex()

    def bump(self) -> None:
        with self._lock:
            self.generation += 1

    def get(self, store: Store) -> FlatVectorIndex:
        with self._lock:
            if self._built != self.generation:
                gen = self.generation
                idx = FlatVectorIndex()
                for c in store.chunks():
                    if c.vector:
                        idx.upsert(c.chunk_id, c.vector)
                self._index, self._built = idx, gen
            return self._index


class BrandvaultService:
    def __init__(
        self,
        settings: Settings,
        adapters: Adapters | None = None,
        fetcher: ObjectFetcher | None = None,
        executor_factory: Callable[[Callable[[str], None]], Executor] | None = None,
        recover: bool = True,
    ) -> None:
        self.settings = settings
        self.adapters = adapters or Adapters()
        self.fetcher = fetcher or LocalDirFetcher(settings.object_root)
        self.adapter_summary = {
            "object_store": getattr(self.fetcher, "name", "?"),
            "scene": getattr(self.adapters.scene_detector(), "name", "?"),
            "asr": getattr(self.adapters.transcriber(), "name", "?"),
            "embedder": getattr(self.adapters.embedder, "name", "?"),
        }
        db_dir = os.path.dirname(os.path.abspath(settings.db_path))
        os.makedirs(db_dir, exist_ok=True)
        with Store(settings.db_path):  # 建核心库表
            pass
        init_db(settings.db_path)
        self.tasks = TaskStore(settings.db_path)
        self._stages = build_default_stages()
        self.pipeline_version = pipeline_version(self._stages)
        self._index = _IndexCache()
        factory = executor_factory or (lambda run: ThreadPoolTaskExecutor(run, settings.workers))
        self.executor = factory(self.run_ingest_task)
        if recover:
            self.recover_unfinished()

    # ------------------------------------------------------------ 通用
    def _store(self) -> Store:
        return Store(self.settings.db_path)

    def recover_unfinished(self) -> list[str]:
        """进程重启后把未终结的任务重新入队（阶段缓存保证不重复做已完成的阶段）。"""
        ids = self.tasks.unfinished()
        for tid in ids:
            log.info("recovering task %s", tid)
            self.tasks.requeue(tid, from_statuses=_NON_TERMINAL)
            self._dispatch(tid)
        return ids

    def _dispatch(self, task_id: str) -> None:
        """交给执行器。执行器不可用时把任务落成可重试的失败，而不是留在 queued 里没人管。"""
        try:
            self.executor.submit(task_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("dispatch %s failed", task_id)
            self.tasks.update(task_id, status="failed", error_code="E5006",
                              error_message="执行队列不可用", retryable=True)
            raise errors.unavailable("执行队列不可用，请稍后重试") from exc

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True)

    # ------------------------------------------------------------ 品牌
    def upsert_brand(self, req: schemas.BrandProfile) -> schemas.BrandProfile:
        d = req.model_dump()
        lr = d.pop("logo_rules")
        brand = BrandProfile(**d, logo_rules=LogoRules.from_dict(lr) if lr else None)
        with self._store() as s:
            s.save_brand(brand)
            saved = s.get_brand(req.brand_id)
        return schemas.BrandProfile.model_validate(saved.to_dict())  # type: ignore[union-attr]

    # ------------------------------------------------------------ 摄入
    def submit_ingest(self, req: schemas.IngestRequest) -> schemas.IngestAccepted:
        with self._store() as s:
            if s.get_brand(req.brand_id) is None:
                raise errors.not_found(f"品牌不存在：{req.brand_id}")
            asset_uid = asset_uid_from_sha256(req.sha256)
            existing = s.get_asset(asset_uid)
        if existing is not None and existing.brand_id != req.brand_id:
            # asset_uid 只由内容派生、不含品牌，跨品牌复用会改写归属；冻结前先拒绝（见策略文档 §2.3）
            raise errors.conflict("同一文件已归属其他品牌，当前不支持跨品牌复用同一素材")
        if not self.fetcher.exists(req.object_key):
            raise errors.object_unavailable(f"对象不存在或无读取权限：{req.object_key}")

        task = self.tasks.find(asset_uid, self.pipeline_version)
        if task is not None:
            if task["brand_id"] != req.brand_id:
                # 任务还在排队、素材行尚未写入时，上面的素材归属检查拦不住
                raise errors.conflict("同一文件已归属其他品牌，当前不支持跨品牌复用同一素材")
            degraded = task["status"] == "done" and any(s.get("status") == "failed" for s in task["stages"])
            if task["status"] == "failed" or degraded:
                # 失败，或完成但有可选阶段失败（如转写）：重提交即重跑，阶段缓存保证只补做失败的部分
                if self.tasks.requeue(task["task_id"], request=req.model_dump(mode="json"),
                                      from_statuses=(task["status"],)):
                    self._dispatch(task["task_id"])
            elif task["status"] != "done":
                self._dispatch(task["task_id"])  # 幂等：保证非终态任务一定在执行器里
            task = self.tasks.get(task["task_id"])
            return schemas.IngestAccepted(
                task_id=task["task_id"], asset_uid=asset_uid, deduplicated=True, status=task["status"]
            )
        try:
            task = self.tasks.create(
                asset_uid, req.brand_id, self.pipeline_version,
                [s.name for s in self._stages], req.model_dump(mode="json"),
            )
        except sqlite3.IntegrityError:  # 并发提交同一素材：返回先到的那个任务
            task = self.tasks.find(asset_uid, self.pipeline_version)
            return schemas.IngestAccepted(
                task_id=task["task_id"], asset_uid=asset_uid, deduplicated=True, status=task["status"]
            )
        self._dispatch(task["task_id"])
        task = self.tasks.get(task["task_id"])
        return schemas.IngestAccepted(
            task_id=task["task_id"], asset_uid=asset_uid,
            deduplicated=existing is not None, status=task["status"],
        )

    def get_task(self, task_id: str) -> schemas.TaskOut:
        t = self.tasks.get(task_id)
        if t is None:
            raise errors.not_found(f"任务不存在：{task_id}")
        return schemas.TaskOut(
            task_id=t["task_id"], asset_uid=t["asset_uid"], status=t["status"],
            stages=[schemas.StageInfo(**s) for s in t["stages"]],
            error_code=t["error_code"], retryable=t["retryable"], error_message=t["error_message"],
            warnings=[f"{s['name']}: {s.get('error_code') or 'failed'}" for s in t["stages"]
                      if s.get("status") == "failed" and t["status"] == "done"],
            created_at=t["created_at"], updated_at=t["updated_at"],
        )

    def _fail(self, task_id: str, stages: list[dict], code: str, msg: str, retryable: bool) -> None:
        self.tasks.update(task_id, status="failed", stages=stages, error_code=code,
                          error_message=msg[:500], retryable=retryable)

    def run_ingest_task(self, task_id: str) -> None:
        """执行器入口。所有异常都落到任务表，不向外抛。"""
        t = self.tasks.get(task_id)
        if t is None or t["status"] in ("done", "failed"):
            return  # 终态不重跑；重试必须经 requeue 改回 queued
        req = t["request"]
        stages = t["stages"]
        attempts = int(t.get("attempts") or 0) + 1
        self.tasks.update(task_id, attempts=attempts)
        path = None
        try:
            try:
                path = self.fetcher.fetch(req["object_key"])
            except errors.ApiError as e:  # 不存在 / 无权限（E5004，不可重试）或存储暂不可用（E5006，可重试）
                return self._fail(task_id, stages, e.error_code, e.message, e.retryable)
            actual = sha256_file(path)
            if actual != req["sha256"]:
                log.warning("task %s sha256 mismatch: claimed=%s actual=%s", task_id, req["sha256"], actual)
                return self._fail(task_id, stages, errors.TASK_OBJECT_MISMATCH,
                                  "对象内容哈希与提交的 sha256 不一致，请重新上传后重试", False)

            ext_type = _EXT_TYPE.get(os.path.splitext(path)[1].lower(), "other")
            lic = req.get("license")
            asset = Asset(
                asset_uid=t["asset_uid"], brand_id=t["brand_id"], path=path,
                asset_type=AssetType(req.get("asset_type") or ext_type), sha256=req["sha256"],
                size_bytes=req.get("size_bytes") or os.path.getsize(path), mime=req.get("mime") or "",
                tags_manual=list(req.get("tags_manual") or []), status="parsing",
                license=License.from_dict(lic) if lic else None,
                meta={"object_key": req["object_key"]},
            )
            with self._store() as s:
                prev = s.get_asset(asset.asset_uid)
                if prev is not None:
                    asset.version = prev.version  # 同一内容重跑不升版本；替换素材是新 sha256、新 uid
                s.upsert_asset(asset)
                brand = s.get_brand(t["brand_id"])
                pipe = build_default_pipeline(
                    s, embedder=self.adapters.embedder, prober=self.adapters.prober(),
                    scene_detector=self.adapters.scene_detector(), transcriber=self.adapters.transcriber(),
                    tagger=self.adapters.tagger(),
                )
                pipe.stages = [self._tracked(task_id, st, stages) for st in pipe.stages]
                results = pipe.run(asset, brand, source_url=self._source_url(req["object_key"], pipe))

            by_name = {r.stage: r for r in results}
            for st in stages:
                r = by_name.get(st["name"])
                if r is None:
                    continue  # 前序非可选阶段失败，本阶段未执行，保持 pending
                status = r.status.value
                if status == "done" and isinstance(r.output, dict) and r.output.get("skipped"):
                    status = "skipped"
                st["status"] = status
                st["finished_at"] = st["finished_at"] or now_iso()
                if status == "failed":
                    st["error_code"] = r.error_code or "StageFailed"  # 只给错误码，细节进日志（可能含路径）
                    log.warning("task %s stage %s failed: %s", task_id, r.stage, r.error)
            optional = {x.name for x in self._stages if x.optional}
            failed = [r for r in results if r.status.value == "failed" and r.stage not in optional]
            if failed:
                f0 = failed[0]
                retryable = True if f0.retryable is None else bool(f0.retryable)
                return self._fail(task_id, stages, errors.TASK_PIPELINE_FAILED,
                                  f"阶段 {f0.stage} 失败（{f0.error_code or 'StageFailed'}）", retryable)
            self.tasks.update(task_id, status="done", stages=stages)
            self._index.bump()
        except Exception as exc:  # noqa: BLE001
            log.exception("ingest task %s failed", task_id)
            self._fail(task_id, stages, errors.TASK_PIPELINE_FAILED, f"内部错误（{type(exc).__name__}）", True)
        finally:
            release = getattr(self.fetcher, "release", None)
            if path and release:
                release(path)  # OSS 模式下删除本地临时副本；重跑时重新拉取

    def _source_url(self, object_key: str, pipe) -> str | None:
        """只在 ASR 需要公网 URL 时签发；签发失败不拖垮整个任务（ASR 是可选阶段，会记失败）。"""
        url_for = getattr(self.fetcher, "url_for", None)
        if not url_for or not getattr(pipe._asr, "accepts_url", False):  # noqa: SLF001
            return None
        try:
            return url_for(object_key)
        except Exception:  # noqa: BLE001
            log.warning("presign failed for task object", exc_info=True)
            return None

    def _tracked(self, task_id: str, stage: Stage, stages: list[dict]) -> Stage:
        """包一层阶段函数：开始时把任务态推进到对应阶段。缓存命中的阶段不会调用 run。"""
        inner = stage.run

        def run(ctx):  # type: ignore[no-untyped-def]
            for st in stages:
                if st["name"] == stage.name:
                    st["started_at"] = now_iso()
            self.tasks.update(task_id, status=STAGE_TO_STATUS.get(stage.name, "queued"), stages=stages)
            out = inner(ctx)
            for st in stages:
                if st["name"] == stage.name:
                    st["finished_at"] = now_iso()
            return out

        return dataclasses.replace(stage, run=run)

    # ------------------------------------------------------------ 检索 / 详情 / 合规
    def search(self, req: schemas.SearchRequest) -> schemas.SearchResponse:
        with self._store() as s:
            hs = HybridSearch(s, self.adapters.embedder, index=self._index.get(s))
            hs._indexed = True  # noqa: SLF001 - 索引由 _IndexCache 统一维护
            hits = hs.search(
                req.query, top_k=req.top_k, brand_id=req.brand_id, kind=req.kind, channel=req.channel,
                day=req.day, require_commercial=req.require_commercial,
                dense_top_k=req.dense_top_k, bm25_top_k=req.bm25_top_k,
            )
        return schemas.SearchResponse(hits=[schemas.SearchHit(**h.to_dict()) for h in hits])

    def get_asset(self, asset_uid: str) -> schemas.AssetOut:
        with self._store() as s:
            a = s.get_asset(asset_uid)
            if a is None:
                raise errors.not_found(f"素材不存在：{asset_uid}")
            # 按时间先后返回，前端时间轴直接可用（store 默认按 chunk_id 排序）
            chunks = sorted(s.chunks(asset_uid=asset_uid), key=lambda c: (c.start_ts is None, c.start_ts or 0.0))
        comp = a.meta.get("compliance")
        return schemas.AssetOut(
            asset_uid=a.asset_uid, brand_id=a.brand_id, sha256=a.sha256, asset_type=a.asset_type.value,
            status=a.status, duration_sec=a.duration_sec, width=a.width, height=a.height,
            tags_manual=a.tags_manual, tags_ai=a.tags_ai,
            license=a.license.to_dict() if a.license else None, version=a.version,
            chunks=[schemas.ChunkOut(chunk_id=c.chunk_id, kind=c.kind, text=c.text, start_ts=c.start_ts,
                                     end_ts=c.end_ts, tags=c.tags) for c in chunks],
            compliance=comp,
        )

    def check_compliance(self, req: schemas.ComplianceCheckRequest) -> schemas.ComplianceCheckResponse:
        with self._store() as s:
            brand = s.get_brand(req.brand_id)
            if brand is None:
                raise errors.not_found(f"品牌不存在：{req.brand_id}")
            asset = s.get_asset(req.asset_uid) if req.asset_uid else None
        if req.asset_uid and (asset is None or asset.brand_id != req.brand_id):
            raise errors.not_found(f"素材不存在：{req.asset_uid}")  # 跨品牌按不存在处理，不泄露归属
        violations = []
        if req.text:
            violations += check_banned_words(req.text, brand)
        if req.color_hex:
            violations += check_color(req.color_hex, brand)
        if req.logo:
            _, v = check_logo_placement(tuple(req.logo.bbox), tuple(req.logo.image_size),
                                        brand.logo_rules or LogoRules())
            violations += v
        if asset is not None:
            violations += check_license(asset.license, datetime.date.today().isoformat())
        return schemas.ComplianceCheckResponse(
            compliance_score=compliance_score(violations),
            violations=[schemas.Violation(**v.to_dict()) for v in violations],
        )
