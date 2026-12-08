"""镜头切分：PySceneDetect AdaptiveDetector。

返回覆盖 [0, duration] 的连续区间（秒）。检测不到切点时整段作为一个镜头；
解码失败时退回固定窗口，保证时间坐标始终存在（与核心库 FixedWindowSceneDetector 同语义）。
"""

from __future__ import annotations

import logging

from brandvault.stages import FixedWindowSceneDetector

log = logging.getLogger("brandvault_adapters.scene")


class PySceneDetectDetector:
    def __init__(self, adaptive_threshold: float = 3.0, min_scene_len_sec: float = 0.6,
                 max_shot_sec: float = 15.0) -> None:
        self.adaptive_threshold = adaptive_threshold
        self.min_scene_len_sec = min_scene_len_sec
        self.max_shot_sec = max_shot_sec  # 过长镜头再按窗口细分，避免一条检索单元跨 1 分钟
        self.name = f"pyscenedetect-adaptive:{adaptive_threshold}:{min_scene_len_sec}:{max_shot_sec}"

    def detect(self, path: str, duration: float | None) -> list[tuple[float, float]]:
        try:
            from scenedetect import AdaptiveDetector, detect
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("需要 pip install -r requirements-adapters.txt（scenedetect）") from exc
        try:
            scenes = detect(path, AdaptiveDetector(adaptive_threshold=self.adaptive_threshold,
                                                   min_scene_len=self._min_frames(path)))
        except Exception:  # noqa: BLE001 - 解码失败不阻断入库
            log.warning("scene detection failed for %s, fallback to fixed window", path, exc_info=True)
            return FixedWindowSceneDetector().detect(path, duration)
        spans = [(round(s.get_seconds(), 3), round(e.get_seconds(), 3)) for s, e in scenes]
        if not spans:
            if not duration:
                return FixedWindowSceneDetector().detect(path, duration)
            spans = [(0.0, round(float(duration), 3))]
        return self._split_long(spans)

    def _min_frames(self, path: str) -> int:
        fps = 25.0
        try:
            import cv2

            cap = cv2.VideoCapture(path)
            fps = cap.get(cv2.CAP_PROP_FPS) or fps
            cap.release()
        except Exception:  # noqa: BLE001
            pass
        return max(1, int(round(fps * self.min_scene_len_sec)))

    def _split_long(self, spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for start, end in spans:
            t = start
            while end - t > self.max_shot_sec + 1e-6:
                out.append((round(t, 3), round(t + self.max_shot_sec, 3)))
                t += self.max_shot_sec
            out.append((round(t, 3), round(end, 3)))
        return out
