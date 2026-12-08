"""ffmpeg 小工具：取镜头中间帧、把图片压成适合上传的 JPEG。"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile

MAX_EDGE = 768  # 向量模型不需要原图分辨率；压小能显著降低图片 token 费用


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("需要 ffmpeg（取帧 / 压缩图片）")
    return exe


def frame_jpeg(path: str, at_sec: float | None, max_edge: int = MAX_EDGE) -> bytes:
    """取视频 at_sec 处的一帧（或整张图片），缩放到长边 ≤ max_edge，返回 JPEG 字节。"""
    fd, out = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        cmd = [_ffmpeg(), "-loglevel", "error", "-y"]
        if at_sec is not None:
            cmd += ["-ss", f"{max(0.0, at_sec):.3f}"]
        cmd += ["-i", path, "-frames:v", "1",
                "-vf", f"scale='min({max_edge},iw)':'min({max_edge},ih)':force_original_aspect_ratio=decrease",
                "-q:v", "4", out]
        proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
        if proc.returncode != 0 or os.path.getsize(out) == 0:
            raise RuntimeError(f"取帧失败：{proc.stderr.decode(errors='replace')[-200:]}")
        with open(out, "rb") as fh:
            return fh.read()
    finally:
        os.unlink(out)


def data_uri(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
