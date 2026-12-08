"""语音识别适配器。输出统一为 [{"start": 秒, "end": 秒, "text": str}]。

- FasterWhisperTranscriber：本地推理（CPU/GPU），无需外部服务，适合开发、离线与小流量。
  中文效果弱于 Paraformer / Qwen3-ASR（见 docs/research/02 §1.4），生产以云端或自部署为主。
- ParaformerTranscriber：百炼录音文件识别（异步提交 + 轮询），句级时间戳为毫秒，这里换算成秒。
  只接受公网 URL，所以必须配合 OSS 对象存储使用（由 OssFetcher 签发 URL）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from ._http import RemoteError, request_json

_WHISPER_CACHE: dict[tuple, Any] = {}
_WHISPER_LOCK = threading.Lock()


class FasterWhisperTranscriber:
    def __init__(self, model_size: str = "small", device: str = "cpu", compute_type: str = "int8",
                 language: str | None = None, download_root: str | None = None) -> None:
        self.model_size, self.device, self.compute_type = model_size, device, compute_type
        self.language = language
        self.download_root = download_root
        self.name = f"faster-whisper:{model_size}:{language or 'auto'}:words"

    def _model(self):
        key = (self.model_size, self.device, self.compute_type, self.download_root)
        with _WHISPER_LOCK:  # 模型进程内只加载一次（几百 MB），多个任务共享
            if key not in _WHISPER_CACHE:
                try:
                    from faster_whisper import WhisperModel
                except ImportError as exc:  # pragma: no cover
                    raise RuntimeError("需要 pip install faster-whisper") from exc
                _WHISPER_CACHE[key] = (WhisperModel(self.model_size, device=self.device,
                                                    compute_type=self.compute_type,
                                                    download_root=self.download_root), threading.Lock())
            return _WHISPER_CACHE[key]

    def transcribe(self, path: str) -> list[dict[str, Any]]:
        model, lock = self._model()
        with lock:  # 同一模型实例串行推理，避免多线程争抢同一份计算资源
            segments, _info = model.transcribe(path, language=self.language, vad_filter=True,
                                               condition_on_previous_text=False, word_timestamps=True)
            out = []
            for s in segments:
                if not s.text.strip():
                    continue
                words = [{"start": round(w.start, 3), "end": round(w.end, 3), "text": w.word}
                         for w in (s.words or [])]
                out.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip(),
                            "words": words})
            return out


class ParaformerTranscriber:
    """百炼 Paraformer 录音文件识别（HTTP，异步任务）。文档：
    https://help.aliyun.com/zh/model-studio/paraformer-recorded-speech-recognition-restful-api
    """

    accepts_url = True

    def __init__(self, api_key: str, model: str = "paraformer-v2",
                 base_url: str = "https://dashscope.aliyuncs.com/api/v1",
                 language_hints: tuple[str, ...] = ("zh", "en"), poll_interval: float = 2.0,
                 timeout_sec: float = 900.0, http=request_json, sleep=time.sleep) -> None:
        if not api_key:
            raise ValueError("ParaformerTranscriber 需要 DASHSCOPE_API_KEY")
        self.api_key, self.model, self.base_url = api_key, model, base_url.rstrip("/")
        self.language_hints = list(language_hints)
        self.poll_interval, self.timeout_sec = poll_interval, timeout_sec
        self._http, self._sleep = http, sleep
        self.name = f"dashscope:{model}"

    def _headers(self, async_: bool = False) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.api_key}"}
        if async_:
            h["X-DashScope-Async"] = "enable"
        return h

    def transcribe(self, path: str, url: str | None = None) -> list[dict[str, Any]]:
        if not url:
            raise RuntimeError("Paraformer 只能识别公网 URL：请把对象存储切到 OSS（BRANDVAULT_OBJECT_STORE=oss）")
        params: dict[str, Any] = {"channel_id": [0]}
        if self.model == "paraformer-v2":
            params["language_hints"] = self.language_hints  # 文档：该参数仅适用于 paraformer-v2
        # 提交不是幂等的：网络错误后重试可能重复建任务、重复计费，所以只试一次，失败交给任务级重试
        sub = self._http("POST", f"{self.base_url}/services/audio/asr/transcription",
                         {"model": self.model, "input": {"file_urls": [url]}, "parameters": params},
                         headers=self._headers(async_=True), max_attempts=1)
        task_id = (sub.get("output") or {}).get("task_id")
        if not task_id:
            raise RemoteError(200, "NoTaskId", str(sub)[:200], True)
        deadline = time.monotonic() + self.timeout_sec
        while True:
            q = self._http("POST", f"{self.base_url}/tasks/{task_id}", None, headers=self._headers())
            out = q.get("output") or {}
            status = out.get("task_status")
            if status == "SUCCEEDED":
                return self._collect(out)
            if status not in ("PENDING", "RUNNING"):
                raise RemoteError(200, str(out.get("code") or status), str(out.get("message", ""))[:200], False)
            if time.monotonic() > deadline:
                raise RemoteError(0, "Timeout", f"Paraformer 任务 {task_id} 超过 {self.timeout_sec}s 未完成", True)
            self._sleep(self.poll_interval)

    def _collect(self, out: dict) -> list[dict[str, Any]]:
        results = out.get("results") or []
        ok = [r for r in results if r.get("subtask_status") == "SUCCEEDED" and r.get("transcription_url")]
        if not ok:
            # 文档：任一子任务成功整体即 SUCCEEDED，需看 subtask_status
            r0 = results[0] if results else {}
            raise RemoteError(200, str(r0.get("code") or "SubtaskFailed"), str(r0.get("message", ""))[:200], False)
        doc = self._http("GET", ok[0]["transcription_url"], None, headers={})
        segs: list[dict[str, Any]] = []
        for tr in doc.get("transcripts") or []:
            for s in tr.get("sentences") or []:
                text = (s.get("text") or "").strip()
                if text:
                    words = [{"start": round(w["begin_time"] / 1000.0, 3), "end": round(w["end_time"] / 1000.0, 3),
                              "text": w.get("text", ""), "punctuation": w.get("punctuation", "")}
                             for w in s.get("words") or [] if "begin_time" in w and "end_time" in w]
                    segs.append({"start": round(s["begin_time"] / 1000.0, 3),
                                 "end": round(s["end_time"] / 1000.0, 3), "text": text, "words": words})
        return segs
