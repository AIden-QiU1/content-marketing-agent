"""I2 真实适配器测试。

- 镜头切分：用 ffmpeg 现场生成带硬切的视频，跑真实 PySceneDetect（缺依赖则跳过）
- 百炼向量 / Paraformer：注入假 HTTP，校验请求体与官方文档一致、响应解析、错误分类
- OSS：本地假 OSS 服务 + 真实 alibabacloud-oss-v2 SDK
- 本地 ASR：设置 BRANDVAULT_TEST_SPEECH=<含英文语音的音频> 才跑真实 faster-whisper（下载模型较慢）
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

HAVE_FFMPEG = bool(shutil.which("ffmpeg"))
try:
    import scenedetect  # noqa: F401

    HAVE_SCENEDETECT = True
except ImportError:
    HAVE_SCENEDETECT = False
try:
    import alibabacloud_oss_v2  # noqa: F401

    HAVE_OSS = True
except ImportError:
    HAVE_OSS = False
try:
    import fastapi  # noqa: F401

    HAVE_API = True
except ImportError:
    HAVE_API = False


def make_three_shot_video(path: str) -> None:
    """红 3.0s → 测试图 2.0s → 蓝 4.0s，两处硬切在 3.0s 与 5.0s。"""
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=red:s=320x240:d=3:r=25",
         "-f", "lavfi", "-i", "testsrc=s=320x240:d=2:r=25",
         "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=4:r=25",
         "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", path],
        check=True, timeout=120)


@unittest.skipUnless(HAVE_FFMPEG and HAVE_SCENEDETECT, "需要 ffmpeg 与 scenedetect")
class TestSceneDetect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.video = os.path.join(cls.tmp, "三镜头.mp4")
        make_three_shot_video(cls.video)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_hard_cuts_found_within_two_frames(self):
        from brandvault_adapters.scene import PySceneDetectDetector

        spans = PySceneDetectDetector().detect(self.video, 9.0)
        self.assertEqual(len(spans), 3, spans)
        self.assertEqual(spans[0][0], 0.0)
        self.assertAlmostEqual(spans[0][1], 3.0, delta=0.08)
        self.assertAlmostEqual(spans[1][1], 5.0, delta=0.08)
        self.assertAlmostEqual(spans[-1][1], 9.0, delta=0.08)
        for (_, e), (s, _) in zip(spans, spans[1:]):
            self.assertEqual(e, s, "镜头区间必须首尾相接")

    def test_long_shot_is_split(self):
        from brandvault_adapters.scene import PySceneDetectDetector

        spans = PySceneDetectDetector(max_shot_sec=2.0).detect(self.video, 9.0)
        self.assertTrue(all(e - s <= 2.0 + 1e-6 for s, e in spans), spans)
        self.assertGreaterEqual(len(spans), 5)  # 3s、2s、4s 三段按 2 秒细分至少 5 段
        self.assertAlmostEqual(spans[-1][1], 9.0, delta=0.08)

    def test_undecodable_file_falls_back_to_fixed_window(self):
        from brandvault_adapters.scene import PySceneDetectDetector

        bad = os.path.join(self.tmp, "bad.mp4")
        with open(bad, "wb") as fh:
            fh.write(b"not a video")
        self.assertEqual(PySceneDetectDetector().detect(bad, 12.0), [(0.0, 5.0), (5.0, 10.0), (10.0, 12.0)])

    def test_frame_extraction(self):
        from brandvault_adapters import media

        jpg = media.frame_jpeg(self.video, 4.0, max_edge=128)
        self.assertTrue(jpg.startswith(b"\xff\xd8"))
        self.assertTrue(media.data_uri(jpg).startswith("data:image/jpeg;base64,"))


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, body=None, headers=None, **kw):
        self.calls.append({"method": method, "url": url, "body": body, "headers": headers or {}})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


V1 = [1.0] + [0.0] * 255


def emb_resp(vec, n=1):
    return {"output": {"embeddings": [{"index": i, "embedding": vec, "type": "fusion"} for i in range(n)]}}


class TestDashScopeEmbedder(unittest.TestCase):
    def make(self, responses, frames=None, model="qwen3-vl-embedding"):
        from brandvault_adapters.embed import DashScopeMultimodalEmbedder

        self.frames = frames if frames is not None else []
        http = FakeHttp(responses)

        def frame_fn(path, at):
            self.frames.append((path, at))
            return b"\xff\xd8jpeg"

        return DashScopeMultimodalEmbedder("sk-test", model=model, dimension=256, http=http, frame_fn=frame_fn), http

    def test_text_query_request_matches_docs(self):
        e, http = self.make([emb_resp([3.0, 0.0, 4.0] + [0.0] * 253)])
        vec = e.embed_text("通勤 拿铁")
        self.assertEqual(vec[:4], [0.6, 0.0, 0.8, 0.0], "必须 L2 归一化")
        c = http.calls[0]
        self.assertTrue(c["url"].endswith("/services/embeddings/multimodal-embedding/multimodal-embedding"))
        self.assertEqual(c["headers"]["Authorization"], "Bearer sk-test")
        self.assertEqual(c["body"], {"model": "qwen3-vl-embedding", "input": {"contents": [{"text": "通勤 拿铁"}]},
                                     "parameters": {"dimension": 256}})

    def test_shot_fuses_text_and_mid_frame(self):
        e, http = self.make([emb_resp(V1)])
        e.embed_chunk(text="开箱", media_path="/v.mp4", kind="shot", start_ts=2.0, end_ts=6.0)
        self.assertEqual(self.frames, [("/v.mp4", 4.0)], "取镜头中间帧")
        body = http.calls[0]["body"]
        self.assertEqual(body["parameters"], {"dimension": 256, "enable_fusion": True})
        self.assertEqual(body["input"]["contents"][0], {"text": "开箱"})
        self.assertTrue(body["input"]["contents"][1]["image"].startswith("data:image/jpeg;base64,"))

    def test_non_fusion_model_uses_image_only(self):
        e, http = self.make([emb_resp(V1)], model="tongyi-embedding-vision-plus")
        e.embed_chunk(text="开箱", media_path="/a.png", kind="image")
        body = http.calls[0]["body"]
        self.assertNotIn("enable_fusion", body["parameters"])
        self.assertEqual(list(body["input"]["contents"][0]), ["image"])

    def test_audio_chunk_is_text_only(self):
        e, http = self.make([emb_resp(V1)])
        e.embed_chunk(text="口播", media_path="/a.mp3", kind="audio", start_ts=0, end_ts=5)
        self.assertEqual(self.frames, [])
        self.assertEqual(http.calls[0]["body"]["input"]["contents"], [{"text": "口播"}])

    def test_dimension_mismatch_is_error(self):
        from brandvault_adapters._http import RemoteError

        e, _ = self.make([emb_resp([1.0, 0.0])])
        with self.assertRaises(RemoteError) as cm:
            e.embed_text("x")
        self.assertEqual(cm.exception.code, "DimensionMismatch")

    def test_dimension_whitelist_and_fixed_dim_model(self):
        from brandvault_adapters.embed import DashScopeMultimodalEmbedder

        with self.assertRaises(ValueError):
            DashScopeMultimodalEmbedder("sk", model="qwen3-vl-embedding", dimension=1000)
        with self.assertRaises(ValueError):
            DashScopeMultimodalEmbedder("sk", model="no-such-model")
        http = FakeHttp([emb_resp([1.0] + [0.0] * 1023)])
        e = DashScopeMultimodalEmbedder("sk", model="multimodal-embedding-v1", dimension=256, http=http)
        e.embed_text("x")
        self.assertEqual((e.dim, http.calls[0]["body"]["parameters"]), (1024, {}), "v1 不接受 dimension 参数")

    def test_frame_failure_degrades_to_text(self):
        from brandvault_adapters.embed import DashScopeMultimodalEmbedder

        http = FakeHttp([emb_resp(V1)])

        def broken(path, at):
            raise RuntimeError("no video stream")

        e = DashScopeMultimodalEmbedder("sk", dimension=256, http=http, frame_fn=broken)
        e.embed_chunk(text="口播", media_path="/audio-only.mp4", kind="shot", start_ts=0, end_ts=4)
        self.assertEqual(http.calls[0]["body"]["input"]["contents"], [{"text": "口播"}])

    def test_query_uses_short_timeout_single_attempt(self):
        e, http = self.make([emb_resp(V1)])
        calls = []
        orig = e._http

        def spy(*a, **kw):
            calls.append(kw)
            return orig(*a, **kw)

        e._http = spy
        e.embed_query("拿铁")
        self.assertEqual((calls[0]["max_attempts"], calls[0]["timeout"]), (1, 8.0))

    def test_name_changes_with_model_and_dim(self):
        e, _ = self.make([])
        self.assertEqual(e.name, "dashscope:qwen3-vl-embedding:256")


class TestParaformer(unittest.TestCase):
    def make(self, responses, model="paraformer-v2"):
        from brandvault_adapters.asr import ParaformerTranscriber

        http = FakeHttp(responses)
        return ParaformerTranscriber("sk-test", model=model, http=http, sleep=lambda s: None), http

    def test_submit_poll_and_ms_to_seconds(self):
        doc = {"transcripts": [{"channel_id": 0, "sentences": [
            {"begin_time": 100, "end_time": 3820, "text": "Hello world, 这里是阿里巴巴语音实验室。", "words": [
                {"begin_time": 100, "end_time": 596, "text": "Hello ", "punctuation": ""},
                {"begin_time": 596, "end_time": 844, "text": "world", "punctuation": ", "}]},
            {"begin_time": 4000, "end_time": 5200, "text": "  "},
            {"begin_time": 5200, "end_time": 7000, "text": "第二句"}]}]}
        t, http = self.make([
            {"output": {"task_status": "PENDING", "task_id": "t1"}},
            {"output": {"task_status": "RUNNING"}},
            {"output": {"task_status": "SUCCEEDED", "results": [
                {"file_url": "u", "transcription_url": "https://result/x.json", "subtask_status": "SUCCEEDED"}]}},
            doc,
        ])
        segs = t.transcribe("/local.mp4", url="https://oss/signed.mp4")
        self.assertEqual([(s["start"], s["end"], s["text"]) for s in segs],
                         [(0.1, 3.82, "Hello world, 这里是阿里巴巴语音实验室。"), (5.2, 7.0, "第二句")])
        self.assertEqual(segs[0]["words"][1], {"start": 0.596, "end": 0.844, "text": "world", "punctuation": ", "})
        sub = http.calls[0]
        self.assertTrue(sub["url"].endswith("/services/audio/asr/transcription"))
        self.assertEqual(sub["headers"]["X-DashScope-Async"], "enable")
        self.assertEqual(sub["body"]["input"], {"file_urls": ["https://oss/signed.mp4"]})
        self.assertEqual(sub["body"]["parameters"]["language_hints"], ["zh", "en"])
        self.assertTrue(http.calls[1]["url"].endswith("/tasks/t1"))
        self.assertNotIn("X-DashScope-Async", http.calls[1]["headers"])
        self.assertEqual(http.calls[3]["headers"], {}, "结果文件是预签名 URL，不能带 API Key")

    def test_language_hints_only_for_v2(self):
        t, http = self.make([{"output": {"task_status": "PENDING", "task_id": "t"}},
                             {"output": {"task_status": "FAILED", "code": "X", "message": "m"}}], model="paraformer-8k-v2")
        with self.assertRaises(Exception):
            t.transcribe("/a", url="https://u")
        self.assertNotIn("language_hints", http.calls[0]["body"]["parameters"])

    def test_subtask_failure_surfaces_code(self):
        from brandvault_adapters._http import RemoteError

        t, _ = self.make([
            {"output": {"task_status": "PENDING", "task_id": "t1"}},
            {"output": {"task_status": "SUCCEEDED", "results": [
                {"file_url": "u", "code": "InvalidFile.DownloadFailed", "message": "cannot download",
                 "subtask_status": "FAILED"}]}},
        ])
        with self.assertRaises(RemoteError) as cm:
            t.transcribe("/a", url="https://u")
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("InvalidFile.DownloadFailed", False))

    def test_requires_url(self):
        t, _ = self.make([])
        with self.assertRaises(RuntimeError):
            t.transcribe("/a")


class _Handler(http.server.BaseHTTPRequestHandler):
    script: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        status, body = self.script.pop(0)
        self.server.seen.append(self.headers.get("Authorization"))
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _DashScopeServer(http.server.BaseHTTPRequestHandler):
    """按官方文档模拟百炼 Paraformer：提交 → 轮询 → 预签名结果文件（GET，带 Content-Type 即 403）。"""

    log = []

    def log_message(self, *a):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"null")
        _DashScopeServer.log.append(("POST", self.path, dict(self.headers), body))
        if self.path.endswith("/services/audio/asr/transcription"):
            return self._send(200, {"output": {"task_status": "PENDING", "task_id": "t1"}})
        if self.path.endswith("/tasks/t1"):
            port = self.server.server_port
            return self._send(200, {"output": {"task_status": "SUCCEEDED", "results": [
                {"file_url": "u", "subtask_status": "SUCCEEDED",
                 "transcription_url": f"http://127.0.0.1:{port}/result.json?Expires=1&OSSAccessKeyId=a&Signature=s"}]}})
        self._send(404, {})

    def do_GET(self):
        _DashScopeServer.log.append(("GET", self.path, dict(self.headers), None))
        if self.headers.get("Content-Type"):
            return self._send(403, {"code": "SignatureDoesNotMatch"})
        self._send(200, {"transcripts": [{"sentences": [
            {"begin_time": 0, "end_time": 1500, "text": "拿铁", "words": [
                {"begin_time": 0, "end_time": 1500, "text": "拿铁", "punctuation": "。"}]}]}]})


class TestParaformerOverRealHttp(unittest.TestCase):
    def test_result_download_sends_no_content_type(self):
        from brandvault_adapters.asr import ParaformerTranscriber

        _DashScopeServer.log = []
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DashScopeServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        t = ParaformerTranscriber("sk-test", base_url=f"http://127.0.0.1:{srv.server_port}/api/v1",
                                  sleep=lambda s: None)
        segs = t.transcribe("/x.mp4", url="https://oss/x.mp4")
        self.assertEqual(segs[0]["text"], "拿铁")
        get = [e for e in _DashScopeServer.log if e[0] == "GET"][0]
        self.assertNotIn("Content-Type", get[2])
        self.assertNotIn("Authorization", get[2], "结果文件是预签名 URL，不能带 API Key")
        submit = _DashScopeServer.log[0]
        self.assertEqual(submit[2].get("X-Dashscope-Async") or submit[2].get("X-DashScope-Async"), "enable")


class TestHttpClient(unittest.TestCase):
    def serve(self, script):
        _Handler.script = list(script)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.seen = []
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv, f"http://127.0.0.1:{srv.server_port}/x"

    def test_retries_429_then_succeeds(self):
        from brandvault_adapters._http import request_json

        srv, url = self.serve([(429, {"code": "Throttling"}), (200, {"ok": 1})])
        self.assertEqual(request_json("POST", url, {"a": 1}, sleep=lambda s: None), {"ok": 1})
        self.assertEqual(len(srv.seen), 2)

    def test_401_not_retried(self):
        from brandvault_adapters._http import RemoteError, request_json

        srv, url = self.serve([(401, {"code": "InvalidApiKey", "message": "Invalid API-key provided."})])
        with self.assertRaises(RemoteError) as cm:
            request_json("POST", url, {}, sleep=lambda s: None)
        self.assertEqual((cm.exception.status, cm.exception.code, cm.exception.retryable), (401, "InvalidApiKey", False))
        self.assertEqual(len(srv.seen), 1)


class _FakeOss(http.server.BaseHTTPRequestHandler):
    BODY = b"hello-oss-object"

    def log_message(self, *a):
        pass

    def _err(self, status, code):
        x = (f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code><Message>m</Message>'
             f'<RequestId>1</RequestId><HostId>h</HostId></Error>').encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/xml")
        self.send_header("x-oss-request-id", "1")
        self.send_header("Content-Length", str(len(x)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(x)

    def _ok(self, body):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.BODY)))
        self.send_header("x-oss-request-id", "1")
        self.end_headers()
        if body:
            self.wfile.write(self.BODY)

    def do_HEAD(self):
        if "missing" in self.path:
            return self._err(404, "NoSuchKey")
        if "denied" in self.path:
            return self._err(403, "AccessDenied")
        self._ok(False)

    def do_GET(self):
        if "missing" in self.path:
            return self._err(404, "NoSuchKey")
        self._ok(True)


@unittest.skipUnless(HAVE_OSS and HAVE_API, "需要 alibabacloud-oss-v2 与 fastapi")
class TestOssFetcher(unittest.TestCase):
    def setUp(self):
        import alibabacloud_oss_v2 as oss

        from brandvault_adapters.oss_store import OssFetcher

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOss)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        cfg = oss.config.load_default()
        cfg.credentials_provider = oss.credentials.StaticCredentialsProvider("ak", "sk")
        cfg.region = "cn-hangzhou"
        cfg.endpoint = f"http://127.0.0.1:{srv.server_port}"
        cfg.use_path_style = True
        cfg.retry_max_attempts = 2
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.f = OssFetcher("bv-test", "cn-hangzhou", prefix="brands", cache_dir=self.tmp, client=oss.Client(cfg))

    def test_exists_fetch_release(self):
        self.assertTrue(self.f.exists("b1/a.mp4"))
        self.assertFalse(self.f.exists("b1/missing.mp4"))
        p = self.f.fetch("b1/a.mp4")
        self.assertEqual(os.path.basename(p), "a.mp4", "保留原文件名（类型推断与规则打标依赖它）")
        with open(p, "rb") as fh:
            self.assertEqual(fh.read(), _FakeOss.BODY)
        self.f.release(p)
        self.assertFalse(os.path.exists(p))

    def test_missing_object_maps_to_e5004(self):
        from brandvault_api.errors import ApiError

        with self.assertRaises(ApiError) as cm:
            self.f.fetch("b1/missing.mp4")
        self.assertEqual(cm.exception.error_code, "E5004")

    def test_access_denied_maps_to_e5004_and_network_to_e5006(self):
        import alibabacloud_oss_v2 as oss

        from brandvault_adapters.oss_store import OssFetcher
        from brandvault_api.errors import ApiError

        with self.assertRaises(ApiError) as cm:
            self.f.exists("b1/denied.mp4")
        self.assertEqual((cm.exception.error_code, cm.exception.retryable), ("E5004", False))
        cfg = oss.config.load_default()
        cfg.credentials_provider = oss.credentials.StaticCredentialsProvider("ak", "sk")
        cfg.region, cfg.endpoint, cfg.use_path_style, cfg.retry_max_attempts = (
            "cn-hangzhou", "http://127.0.0.1:9", True, 2)
        down = OssFetcher("bv-test", "cn-hangzhou", cache_dir=self.tmp, client=oss.Client(cfg))
        with self.assertRaises(ApiError) as cm:
            down.exists("b1/a.mp4")
        self.assertEqual((cm.exception.error_code, cm.exception.retryable), ("E5006", True))

    def test_internal_endpoint_still_signs_public_url(self):
        from brandvault_adapters.oss_store import OssFetcher

        f = OssFetcher("bv-test", "cn-hangzhou", endpoint="https://oss-cn-hangzhou-internal.aliyuncs.com",
                       cache_dir=self.tmp, credentials=("ak", "sk", None))
        self.assertNotIn("-internal", f.url_for("b1/a.mp4"), "签给百炼的 URL 必须能从公网访问")
        f2 = OssFetcher("bv-test", "cn-hangzhou", endpoint="https://oss-cn-hangzhou-internal.aliyuncs.com",
                        public_endpoint="https://cdn-oss.example.com", cache_dir=self.tmp, credentials=("ak", "sk", None))
        self.assertIn("cdn-oss.example.com", f2.url_for("b1/a.mp4"))

    def test_concurrent_fetches_of_same_key_do_not_collide(self):
        p1, p2 = self.f.fetch("b1/a.mp4"), self.f.fetch("b1/a.mp4")
        self.assertNotEqual(p1, p2)
        self.f.release(p1)
        self.assertTrue(os.path.exists(p2))
        self.f.release(p2)

    def test_key_validation_and_presign(self):
        from brandvault_api.errors import ApiError

        for bad in ("../x", "/abs", "a//b", "a/./b", ""):
            with self.assertRaises(ApiError):
                self.f.exists(bad)
        url = self.f.url_for("b1/探店 拿铁.mp4")
        self.assertIn("/brands/b1/", url)
        self.assertIn("x-oss-signature-version=OSS4-HMAC-SHA256", url)
        self.assertRegex(url, r"x-oss-expires=(3599|3600)")


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestConfig(unittest.TestCase):
    def build(self, **env):
        from brandvault_api.config import build_from_env

        return build_from_env("/tmp", env)

    def test_defaults_are_degraded_local(self):
        _, fetcher, summary = self.build()
        self.assertEqual(summary, {"object_store": "local-dir", "scene": "fixed-window", "asr": "null",
                                   "embedder": "hash-v1"})

    def test_bad_choice_and_missing_key_refuse(self):
        with self.assertRaises(RuntimeError):
            self.build(BRANDVAULT_ASR="whisperx")
        with self.assertRaises(RuntimeError) as cm:
            self.build(BRANDVAULT_EMBEDDER="dashscope")
        self.assertIn("DASHSCOPE_API_KEY", str(cm.exception))

    def test_paraformer_requires_oss(self):
        with self.assertRaises(RuntimeError) as cm:
            self.build(BRANDVAULT_ASR="paraformer", DASHSCOPE_API_KEY="sk")
        self.assertIn("OBJECT_STORE=oss", str(cm.exception))

    @unittest.skipUnless(HAVE_SCENEDETECT and HAVE_OSS, "需要可选依赖")
    def test_full_cloud_config(self):
        _, _, summary = self.build(
            BRANDVAULT_OBJECT_STORE="oss", OSS_BUCKET="bv-test", OSS_REGION="cn-hangzhou",
            OSS_ACCESS_KEY_ID="ak", OSS_ACCESS_KEY_SECRET="sk", BRANDVAULT_SCENE="pyscenedetect",
            BRANDVAULT_ASR="paraformer", BRANDVAULT_EMBEDDER="dashscope", DASHSCOPE_API_KEY="sk-x")
        self.assertEqual(summary["object_store"], "oss")
        self.assertEqual(summary["asr"], "dashscope:paraformer-v2")
        self.assertEqual(summary["embedder"], "dashscope:qwen3-vl-embedding:1024")
        self.assertNotIn("sk-x", json.dumps(summary))


@unittest.skipUnless(os.environ.get("BRANDVAULT_TEST_SPEECH"), "设置 BRANDVAULT_TEST_SPEECH=<英文语音音频> 才跑真实 ASR")
class TestFasterWhisperReal(unittest.TestCase):
    def test_transcribes_with_timestamps(self):
        from brandvault_adapters.asr import FasterWhisperTranscriber

        segs = FasterWhisperTranscriber(model_size=os.environ.get("BRANDVAULT_TEST_WHISPER_MODEL", "tiny"),
                                        language="en").transcribe(os.environ["BRANDVAULT_TEST_SPEECH"])
        self.assertTrue(segs)
        text = " ".join(s["text"] for s in segs).lower()
        self.assertIn(os.environ.get("BRANDVAULT_TEST_EXPECT", "quilter").lower(), text)
        for s in segs:
            self.assertLess(s["start"], s["end"])


if __name__ == "__main__":
    unittest.main()
