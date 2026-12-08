"""摄入管道：分阶段、幂等、可重入。

为什么要分阶段：
- 视频入库是分钟级长任务，一次失败全部重跑代价太高。
- 换 embedding 模型时只应重跑 `embed` + `index`，不该重跑转码/ASR。
- 每阶段的输出都带版本与输入指纹，缓存命中即可跳过（StageStatus.CACHED）。

阶段顺序：probe → chunk → transcribe → tag → embed → compliance → index
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import time
from typing import Any, Callable

from .compliance import Violation, check_banned_words, check_license, compliance_score
from .content_address import deterministic_point_id, stage_cache_key
from .models import Asset, AssetType, BrandProfile, Chunk, StageStatus
from .stages import (
    Embedder,
    FFprobeProber,
    FixedWindowSceneDetector,
    NullTranscriber,
    Prober,
    RuleTagger,
    SceneDetector,
    Tagger,
    Transcriber,
)
from .store import Store


@dataclasses.dataclass
class PipelineContext:
    asset: Asset
    brand: BrandProfile | None
    store: Store
    embedder: Embedder
    prober: Prober
    scene_detector: SceneDetector
    transcriber: Transcriber
    tagger: Tagger
    data: dict[str, Any] = dataclasses.field(default_factory=dict)
    # 对象存储签发的短期公网 URL：只给只收 URL 的云端模型用，不落库、不参与缓存指纹
    source_url: str | None = None

    @property
    def chunks(self) -> list[Chunk]:
        return self.data.setdefault("chunks", [])


@dataclasses.dataclass
class Stage:
    name: str
    version: str
    run: Callable[[PipelineContext], dict[str, Any]]
    optional: bool = False
    adapters: tuple[str, ...] = ()  # 本阶段真正依赖的适配器名，换其他适配器不应使本阶段失效
    # False = 每次都执行：产物依赖外部可变状态（当天日期、授权）或负责落库/置 ready 的阶段
    cacheable: bool = True


@dataclasses.dataclass
class StageResult:
    stage: str
    status: StageStatus
    cached: bool
    output: dict[str, Any] = dataclasses.field(default_factory=dict)
    error: str = ""
    seconds: float = 0.0
    # 来自外部服务的错误可声明自己是否可重试 / 错误码（如百炼 InvalidApiKey 不可重试）
    retryable: bool | None = None
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "status": self.status.value,
            "cached": self.cached,
            "output": self.output,
            "error": self.error,
            "seconds": round(self.seconds, 4),
        }


class IngestPipeline:
    def __init__(self, store: Store, stages: list[Stage]) -> None:
        self.store = store
        self.stages = stages

    def _fingerprint(self, ctx: PipelineContext, stage: Stage) -> str:
        """输入指纹 = 资产内容哈希 + 阶段版本 + 适配器版本 + 上游全部输出。

        上游变了才失效下游；上游没变则下游可继续命中缓存。
        """
        upstream = {
            k: v
            for k, v in ctx.data.items()
            if k not in ("chunks",)  # chunks 由 hydrate 重建，不参与指纹
        }
        all_adapters = {
            "embedder": getattr(ctx.embedder, "name", ""),
            "prober": getattr(ctx.prober, "name", ""),
            "scene": getattr(ctx.scene_detector, "name", ""),
            "asr": getattr(ctx.transcriber, "name", ""),
            "tagger": getattr(ctx.tagger, "name", ""),
        }
        adapters = {k: all_adapters[k] for k in stage.adapters if k in all_adapters}
        blob = json.dumps(
            {
                "sha256": ctx.asset.sha256,
                "stage": stage.name,
                "stage_version": stage.version,
                "adapters": adapters,
                "upstream": upstream,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _hydrate(self, ctx: PipelineContext, stage_name: str) -> None:
        """把阶段产物（新算的或缓存的）还原到内存对象上。

        缓存命中时阶段函数不执行，所以每个会改资产 / 片段的阶段都必须在这里能被重放，
        否则用一个新的 Asset 对象重跑（重试、进程重启恢复）会丢时长、标签、文本。
        """
        payload = ctx.data.get(stage_name) or {}
        if stage_name == "probe":
            _apply_probe(ctx.asset, payload)
        elif stage_name == "chunk":
            ctx.data["chunks"] = [Chunk.from_dict(c) for c in payload.get("chunks", [])]
        elif stage_name == "transcribe":
            _apply_segments(ctx.chunks, payload.get("segments") or [])
        elif stage_name == "tag":
            tags = list(payload.get("tags") or [])
            ctx.asset.tags_ai = tags
            for c in ctx.chunks:
                c.tags = list(tags)
        elif stage_name == "embed":
            vectors = payload.get("vectors", {})
            for c in ctx.chunks:
                if c.chunk_id in vectors:
                    c.vector = vectors[c.chunk_id]

    def run(self, asset: Asset, brand: BrandProfile | None = None,
            source_url: str | None = None) -> list[StageResult]:
        """用 build_default_pipeline 注入的适配器运行；未注入时回落到默认降级实现。"""
        from .stages import HashEmbedder

        return self.run_with(
            asset,
            brand,
            embedder=getattr(self, "_embedder", None) or HashEmbedder(),
            prober=getattr(self, "_prober", None) or FFprobeProber(),
            scene_detector=getattr(self, "_scene", None) or FixedWindowSceneDetector(),
            transcriber=getattr(self, "_asr", None) or NullTranscriber(),
            tagger=getattr(self, "_tagger", None) or RuleTagger(),
            source_url=source_url,
        )

    def run_with(
        self,
        asset: Asset,
        brand: BrandProfile | None,
        embedder: Embedder,
        prober: Prober,
        scene_detector: SceneDetector,
        transcriber: Transcriber,
        tagger: Tagger,
        source_url: str | None = None,
    ) -> list[StageResult]:
        ctx = PipelineContext(
            asset=asset,
            brand=brand,
            store=self.store,
            embedder=embedder,
            prober=prober,
            scene_detector=scene_detector,
            transcriber=transcriber,
            tagger=tagger,
            source_url=source_url,
        )
        return self._run_ctx(ctx)

    def _run_ctx(self, ctx: PipelineContext) -> list[StageResult]:
        results: list[StageResult] = []
        for stage in self.stages:
            fp = self._fingerprint(ctx, stage)
            key = stage_cache_key(ctx.asset.asset_uid, stage.name, stage.version, fp)
            cached = self.store.get_stage_cache(key) if stage.cacheable else None
            if cached is not None:
                ctx.data[stage.name] = cached
                self._hydrate(ctx, stage.name)
                results.append(StageResult(stage.name, StageStatus.CACHED, True, cached))
                continue

            t0 = time.perf_counter()
            try:
                output = stage.run(ctx)
            except Exception as exc:  # noqa: BLE001 - 阶段失败要落状态而不是崩整条管道
                dt = time.perf_counter() - t0
                results.append(
                    StageResult(stage.name, StageStatus.FAILED, False, {}, f"{type(exc).__name__}: {exc}", dt,
                                retryable=getattr(exc, "retryable", None),
                                error_code=str(getattr(exc, "code", "") or type(exc).__name__))
                )
                if not stage.optional:
                    ctx.asset.status = "failed"
                    ctx.asset.meta["failed_stage"] = stage.name
                    self.store.upsert_asset(ctx.asset)
                    break
                continue

            dt = time.perf_counter() - t0
            ctx.data[stage.name] = output
            self._hydrate(ctx, stage.name)
            if stage.cacheable:
                self.store.set_stage_cache(key, ctx.asset.asset_uid, stage.name, output)
            results.append(StageResult(stage.name, StageStatus.DONE, False, output, "", dt))
        return results


# --------------------------------------------------------------------------
# 默认阶段实现
# --------------------------------------------------------------------------


def _apply_probe(asset: Asset, info: dict[str, Any]) -> None:
    if info.get("asset_type"):
        asset.asset_type = AssetType(info["asset_type"])
    # 探测失败/降级时不要用 None 覆盖调用方已提供的元数据（否则会丢时长、丢时间坐标）
    if info.get("mime"):
        asset.mime = info["mime"]
    if info.get("duration_sec") is not None:
        asset.duration_sec = info["duration_sec"]
    if info.get("width") is not None:
        asset.width = info["width"]
    if info.get("height") is not None:
        asset.height = info["height"]


def _apply_segments(chunks: list[Chunk], segments: list[dict[str, Any]]) -> None:
    """把转写文本分配到镜头。

    有词级时间戳（"words"）时按每个词的中点落到所在镜头——口播常跨镜头，整句按重叠分配会把
    同一句话重复塞进相邻镜头，检索时命中错位的画面。没有词级时间戳时，句子只分配给与它重叠
    ≥0.5 秒或 ≥ 句长一半的镜头，避免擦边重叠造成的串句。
    """
    timed = [c for c in chunks if c.start_ts is not None and c.end_ts is not None]
    if not timed:
        return
    pieces: dict[str, list[str]] = {c.chunk_id: [] for c in timed}
    last = max(timed, key=lambda c: c.end_ts)

    def owner(t: float) -> Chunk | None:
        for c in timed:
            if c.start_ts <= t < c.end_ts:
                return c
        return last if t >= last.end_ts else None

    for seg in segments:
        words = seg.get("words") or []
        if words:
            for w in words:
                c = owner((float(w["start"]) + float(w["end"])) / 2.0)
                if c is not None:
                    pieces[c.chunk_id].append(str(w.get("text", "")) + str(w.get("punctuation", "") or ""))
            continue
        s0, s1 = float(seg.get("start", 0)), float(seg.get("end", 0))
        dur = max(s1 - s0, 1e-6)
        for c in timed:
            ov = min(s1, c.end_ts) - max(s0, c.start_ts)
            if ov >= 0.5 or ov >= dur / 2:
                pieces[c.chunk_id].append(" " + seg.get("text", "").strip())
    for c in timed:
        text = "".join(pieces[c.chunk_id]).strip()
        if text:
            c.text = " ".join(text.split())  # 合并多余空白；中文词之间本来就没有空格


def _stage_probe(ctx: PipelineContext) -> dict[str, Any]:
    info = ctx.prober.probe(ctx.asset.path)
    info = dict(info)
    info["asset_type"] = info.get("asset_type") or ctx.asset.asset_type.value
    return info  # 由 _hydrate 统一写回资产


def _stage_chunk(ctx: PipelineContext) -> dict[str, Any]:
    a = ctx.asset
    chunks: list[Chunk] = []
    if a.asset_type in (AssetType.VIDEO, AssetType.AUDIO):
        spans = ctx.scene_detector.detect(a.path, a.duration_sec)
        kind = "shot" if a.asset_type is AssetType.VIDEO else "audio"
        for i, (start, end) in enumerate(spans):
            chunks.append(
                Chunk(
                    chunk_id=deterministic_point_id(a.asset_uid, "chunk", kind, str(i), f"{start:.3f}", f"{end:.3f}"),
                    asset_uid=a.asset_uid,
                    brand_id=a.brand_id,
                    kind=kind,
                    start_ts=start,
                    end_ts=end,
                )
            )
    else:
        kind = "image" if a.asset_type in (AssetType.IMAGE, AssetType.LOGO) else "text"
        chunks.append(
            Chunk(
                chunk_id=deterministic_point_id(a.asset_uid, "chunk", kind, "0"),
                asset_uid=a.asset_uid,
                brand_id=a.brand_id,
                kind=kind,
            )
        )
    return {"chunks": [c.to_dict() for c in chunks], "count": len(chunks)}


def _stage_transcribe(ctx: PipelineContext) -> dict[str, Any]:
    a = ctx.asset
    if a.asset_type not in (AssetType.VIDEO, AssetType.AUDIO):
        return {"segments": [], "skipped": True}
    if getattr(ctx.transcriber, "accepts_url", False):
        # 云端 ASR（如百炼 Paraformer）只收公网 URL，由对象存储签发后经 ctx.source_url 传入
        segments = ctx.transcriber.transcribe(a.path, url=ctx.source_url)
    else:
        segments = ctx.transcriber.transcribe(a.path)
    return {"segments": segments, "skipped": not segments}  # 由 _hydrate 写回片段文本


def _stage_tag(ctx: PipelineContext) -> dict[str, Any]:
    joined = " ".join(c.text for c in ctx.chunks if c.text)
    tags = ctx.tagger.tag(ctx.asset.path, joined, ctx.asset.tags_manual)
    return {"tags": list(tags)}  # 由 _hydrate 写回资产与片段


def _stage_embed(ctx: PipelineContext) -> dict[str, Any]:
    vectors: dict[str, list[float]] = {}
    multimodal = hasattr(ctx.embedder, "embed_chunk")
    for c in ctx.chunks:
        text = " ".join(x for x in [c.text, " ".join(c.tags)] if x)
        if multimodal:
            if not text and c.kind in ("audio", "text"):
                # 没有画面也没有转写时，至少用文件名区分，避免所有空片段得到同一个向量
                text = os.path.splitext(os.path.basename(ctx.asset.path))[0]
            # 多模态适配器：文本 + 画面（视频取镜头中间帧，图片用原图）融合成一个向量
            vec = ctx.embedder.embed_chunk(
                text=text, media_path=ctx.asset.path, kind=c.kind, start_ts=c.start_ts, end_ts=c.end_ts
            )
        else:
            vec = ctx.embedder.embed_text(text or ctx.asset.path)
        c.vector = vec
        vectors[c.chunk_id] = vec
    return {
        "embedder": getattr(ctx.embedder, "name", "unknown"),
        "dim": getattr(ctx.embedder, "dim", 0),
        "count": len(vectors),
        "vectors": vectors,
    }


def _stage_compliance(ctx: PipelineContext) -> dict[str, Any]:
    violations: list[Violation] = []
    if ctx.brand is not None:
        for c in ctx.chunks:
            if c.text:
                violations.extend(check_banned_words(c.text, ctx.brand))
    violations.extend(check_license(ctx.asset.license, _today()))
    score = compliance_score(violations)
    ctx.asset.meta["compliance"] = {
        "score": score,
        "violations": [v.to_dict() for v in violations],
    }
    return {"score": score, "violations": [v.to_dict() for v in violations]}


def _stage_index(ctx: PipelineContext) -> dict[str, Any]:
    ctx.store.replace_chunks(ctx.asset.asset_uid, ctx.chunks)
    ctx.asset.status = "ready"
    ctx.store.upsert_asset(ctx.asset)
    return {"chunks": len(ctx.chunks), "status": ctx.asset.status}


def _today() -> str:
    import datetime

    return datetime.date.today().isoformat()


def build_default_stages() -> list[Stage]:
    return [
        Stage("probe", "1", _stage_probe, adapters=("prober",)),
        Stage("chunk", "1", _stage_chunk, adapters=("scene",)),
        Stage("transcribe", "2", _stage_transcribe, optional=True, adapters=("asr",)),  # v2：词级分配
        Stage("tag", "1", _stage_tag, adapters=("tagger",)),
        Stage("embed", "1", _stage_embed, adapters=("embedder",)),
        Stage("compliance", "1", _stage_compliance, cacheable=False),  # 依赖当天日期与授权
        Stage("index", "1", _stage_index, cacheable=False),  # 负责落库并置 ready
    ]


def build_default_pipeline(
    store: Store,
    embedder: Embedder | None = None,
    prober: Prober | None = None,
    scene_detector: SceneDetector | None = None,
    transcriber: Transcriber | None = None,
    tagger: Tagger | None = None,
) -> IngestPipeline:
    from .stages import HashEmbedder

    embedder = embedder or HashEmbedder()
    prober = prober or FFprobeProber()
    scene_detector = scene_detector or FixedWindowSceneDetector()
    transcriber = transcriber or NullTranscriber()
    tagger = tagger or RuleTagger()

    pipe = IngestPipeline(store, build_default_stages())
    pipe._embedder = embedder  # noqa: SLF001 - 显式注入，避免 run() 参数过长
    pipe._prober = prober
    pipe._scene = scene_detector
    pipe._asr = transcriber
    pipe._tagger = tagger
    return pipe
