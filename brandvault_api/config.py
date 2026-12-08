"""按环境变量组装适配器与对象存储（I2）。

启动时做**静态**校验（取值、必填项、依赖是否安装、向量维度），配错拒绝启动；
连通性（OSS 凭据与桶、百炼 Key）用 ``python -m brandvault_api.admin check`` 实测。

| 变量 | 取值 | 说明 |
|---|---|---|
| BRANDVAULT_OBJECT_STORE | local（默认）/ oss | oss 需 OSS_BUCKET、OSS_REGION，可选 OSS_ENDPOINT（下载用，可填内网）、OSS_PUBLIC_ENDPOINT（签给百炼的 URL 用，必须公网）、OSS_PREFIX；凭据 OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET（/ OSS_SESSION_TOKEN，静态，不自动刷新） |
| BRANDVAULT_SCENE | fixed（默认）/ pyscenedetect | 可选 BRANDVAULT_SCENE_THRESHOLD（默认 3.0） |
| BRANDVAULT_ASR | none（默认）/ faster-whisper / paraformer | faster-whisper 可选 BRANDVAULT_WHISPER_MODEL（默认 small）、BRANDVAULT_WHISPER_DIR（模型缓存目录）；paraformer 需 DASHSCOPE_API_KEY 且对象存储必须是 oss |
| BRANDVAULT_EMBEDDER | hash（默认）/ dashscope | dashscope 需 DASHSCOPE_API_KEY，可选 BRANDVAULT_EMBED_MODEL（qwen3-vl-embedding）、BRANDVAULT_EMBED_DIM（1024） |
| DASHSCOPE_BASE_URL | 默认 https://dashscope.aliyuncs.com/api/v1 | 可换成业务空间专属域名 |

**换 embedder 后**旧素材的向量维度不同，不会出现在向量召回里：停服后跑
``python -m brandvault_api.admin reprocess --all``（阶段缓存保证只重跑 embed 及其下游）。
"""

from __future__ import annotations

import os
from typing import Any, Callable

from brandvault import FixedWindowSceneDetector, HashEmbedder, NullTranscriber

from .objects import LocalDirFetcher

DEFAULT_DASHSCOPE = "https://dashscope.aliyuncs.com/api/v1"


def _need(env: dict, key: str, why: str) -> str:
    v = env.get(key, "").strip()
    if not v:
        raise RuntimeError(f"缺少环境变量 {key}（{why}）")
    return v


def _choice(env: dict, key: str, allowed: tuple[str, ...]) -> str:
    v = (env.get(key) or allowed[0]).strip().lower()
    if v not in allowed:
        raise RuntimeError(f"{key}={v!r} 不支持，可选：{', '.join(allowed)}")
    return v


def build_from_env(object_root: str, env: dict[str, str] | None = None):
    """返回 (Adapters, fetcher, summary)。summary 用于 /healthz，不含任何密钥。"""
    from .service import Adapters

    env = dict(os.environ if env is None else env)
    store = _choice(env, "BRANDVAULT_OBJECT_STORE", ("local", "oss"))
    scene = _choice(env, "BRANDVAULT_SCENE", ("fixed", "pyscenedetect"))
    asr = _choice(env, "BRANDVAULT_ASR", ("none", "faster-whisper", "paraformer"))
    emb = _choice(env, "BRANDVAULT_EMBEDDER", ("hash", "dashscope"))
    base = env.get("DASHSCOPE_BASE_URL") or DEFAULT_DASHSCOPE
    if not base.startswith("https://"):
        raise RuntimeError("DASHSCOPE_BASE_URL 必须是 https（请求头里带 API Key）")

    if store == "oss":
        from brandvault_adapters.oss_store import OssFetcher

        creds = (_need(env, "OSS_ACCESS_KEY_ID", "OSS 凭据；生产用 RAM 角色/STS 注入"),
                 _need(env, "OSS_ACCESS_KEY_SECRET", "OSS 凭据"), env.get("OSS_SESSION_TOKEN") or None)
        fetcher: Any = OssFetcher(
            bucket=_need(env, "OSS_BUCKET", "OSS 存储桶"), region=_need(env, "OSS_REGION", "如 cn-hangzhou"),
            endpoint=env.get("OSS_ENDPOINT") or None, prefix=env.get("OSS_PREFIX", ""), credentials=creds,
            public_endpoint=env.get("OSS_PUBLIC_ENDPOINT") or None,
        )
    else:
        fetcher = LocalDirFetcher(object_root)

    if scene == "pyscenedetect":
        from brandvault_adapters.scene import PySceneDetectDetector

        th = float(env.get("BRANDVAULT_SCENE_THRESHOLD") or 3.0)
        scene_factory: Callable[[], Any] = lambda: PySceneDetectDetector(adaptive_threshold=th)  # noqa: E731
    else:
        scene_factory = FixedWindowSceneDetector

    if asr == "faster-whisper":
        from brandvault_adapters.asr import FasterWhisperTranscriber

        try:
            import faster_whisper  # noqa: F401
        except ImportError:
            raise RuntimeError("BRANDVAULT_ASR=faster-whisper 但未安装 faster-whisper"
                               "（镜像需 --build-arg WITH_WHISPER=1）") from None
        download_root = env.get("BRANDVAULT_WHISPER_DIR") or None

        size = env.get("BRANDVAULT_WHISPER_MODEL") or "small"
        lang = env.get("BRANDVAULT_WHISPER_LANGUAGE") or None
        asr_factory: Callable[[], Any] = lambda: FasterWhisperTranscriber(  # noqa: E731
            model_size=size, language=lang, download_root=download_root)
    elif asr == "paraformer":
        if store != "oss":
            raise RuntimeError("BRANDVAULT_ASR=paraformer 只能识别公网 URL，需要 BRANDVAULT_OBJECT_STORE=oss")
        from brandvault_adapters.asr import ParaformerTranscriber

        key = _need(env, "DASHSCOPE_API_KEY", "百炼 API Key")
        asr_factory = lambda: ParaformerTranscriber(api_key=key, base_url=base)  # noqa: E731
    else:
        asr_factory = NullTranscriber

    if emb == "dashscope":
        from brandvault_adapters.embed import DashScopeMultimodalEmbedder

        try:
            embedder: Any = DashScopeMultimodalEmbedder(
                api_key=_need(env, "DASHSCOPE_API_KEY", "百炼 API Key"),
                model=env.get("BRANDVAULT_EMBED_MODEL") or "qwen3-vl-embedding",
                dimension=int(env.get("BRANDVAULT_EMBED_DIM") or 1024), base_url=base,
            )
        except ValueError as exc:
            raise RuntimeError(f"向量模型配置错误：{exc}") from None
    else:
        embedder = HashEmbedder()

    adapters = Adapters(embedder=embedder, scene_detector=scene_factory, transcriber=asr_factory)
    summary = {
        "object_store": getattr(fetcher, "name", store),
        "scene": scene_factory().name,
        "asr": getattr(asr_factory(), "name", asr),
        "embedder": embedder.name,
    }
    return adapters, fetcher, summary
