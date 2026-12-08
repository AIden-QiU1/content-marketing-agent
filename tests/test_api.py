"""brandvault_api 测试。需要 requirements-api.txt；未安装时整体跳过，核心库测试仍零依赖。

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
import time
import unittest

try:
    from fastapi.testclient import TestClient

    from brandvault_api.app import create_app
    from brandvault_api.service import Adapters, BrandvaultService, Settings
    from brandvault_api.tasks import InlineExecutor, ThreadPoolTaskExecutor

    HAVE_API = True
except ImportError:  # pragma: no cover
    HAVE_API = False

CONTRACT_PATHS = {
    ("post", "/ai/brands"),
    ("post", "/ai/assets/ingest"),
    ("get", "/ai/tasks/{task_id}"),
    ("post", "/ai/search"),
    ("get", "/ai/assets/{asset_uid}"),
    ("post", "/ai/compliance/check"),
}


class FakeProber:
    """固定返回 12 秒视频，测试不依赖本机 ffprobe。"""

    name = "fake-prober"

    def probe(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext == ".mp4":
            return {"asset_type": "video", "mime": "video/mp4", "duration_sec": 12.0, "width": 1080, "height": 1920}
        return {"asset_type": "image", "mime": "image/png", "duration_sec": None, "width": 800, "height": 800}


class GatedProber(FakeProber):
    """探测阶段阻塞到 gate 放行，用于验证「接口不等管道跑完就返回」。"""

    name = "gated-prober"

    def __init__(self, gate: threading.Event):
        self.gate = gate

    def probe(self, path):
        self.gate.wait(5)
        return super().probe(path)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@unittest.skipUnless(HAVE_API, "需要 pip install -r requirements-api.txt")
class ApiTestBase(unittest.TestCase):
    token: str | None = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.objects = os.path.join(self.tmp, "objects")
        os.makedirs(self.objects)
        self.settings = Settings(db_path=os.path.join(self.tmp, "bv.db"), object_root=self.objects,
                                 api_token=self.token, auth_disabled=self.token is None)
        self.svc = self.make_service()
        self.client = TestClient(create_app(self.svc))
        self.headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def make_service(self, **kw):
        kw.setdefault("adapters", Adapters(prober=FakeProber))
        kw.setdefault("executor_factory", InlineExecutor)
        return BrandvaultService(self.settings, **kw)

    def tearDown(self):
        self.svc.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def put_object(self, key: str, body: bytes) -> str:
        path = os.path.join(self.objects, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(body)
        return sha(body)

    def post(self, path, json):
        return self.client.post(path, json=json, headers=self.headers)

    def get(self, path):
        return self.client.get(path, headers=self.headers)

    def make_brand(self, brand_id="b1", **extra):
        body = {"brand_id": brand_id, "name": "拾光咖啡", "banned_words": ["最", "第一"],
                "palette_hex": ["#6c4cf6", "#ffb34d"], **extra}
        r = self.post("/ai/brands", body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def ingest(self, key, body: bytes, brand_id="b1", license=True, **extra):
        digest = self.put_object(key, body)
        payload = {"brand_id": brand_id, "object_key": key, "sha256": digest, **extra}
        if license:
            payload["license"] = {"license_id": "lic-1", "scope": "commercial"}
        return self.post("/ai/assets/ingest", payload)

    def wait_done(self, task_id, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = self.get(f"/ai/tasks/{task_id}").json()
            if t["status"] in ("done", "failed"):
                return t
            time.sleep(0.02)
        self.fail(f"task {task_id} 未在 {timeout}s 内结束")


class TestContract(ApiTestBase):
    def test_openapi_covers_all_contract_endpoints(self):
        spec = self.client.get("/openapi.json").json()
        have = {(m, p) for p, ops in spec["paths"].items() for m in ops}
        self.assertEqual(CONTRACT_PATHS - have, set(), "契约 §2 的端点必须全部实现")

    def test_validation_error_uses_contract_error_body(self):
        r = self.post("/ai/brands", {"brand_id": "b1", "name": "x", "palette_hex": ["red"]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error_code"], "E5001")
        self.assertFalse(r.json()["retryable"])

    def test_unknown_task_and_asset_404(self):
        self.assertEqual(self.get("/ai/tasks/tsk_nope").json()["error_code"], "E5002")
        self.assertEqual(self.get("/ai/assets/ast_nope").status_code, 404)


class TestBrands(ApiTestBase):
    def test_upsert_is_idempotent_update(self):
        self.make_brand(slogan="v1")
        out = self.make_brand(slogan="v2")
        self.assertEqual(out["slogan"], "v2")
        self.assertEqual(out["logo_rules"], None)


class TestIngest(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.make_brand()

    def test_video_ingest_end_to_end_with_time_coordinates(self):
        r = self.ingest("b1/开箱实拍_通勤.mp4", b"video-bytes" * 50, tags_manual=["通勤"])
        self.assertEqual(r.status_code, 202, r.text)
        acc = r.json()
        self.assertTrue(acc["task_id"].startswith("tsk_"))
        self.assertTrue(acc["asset_uid"].startswith("ast_"))
        self.assertFalse(acc["deduplicated"])

        task = self.wait_done(acc["task_id"])
        self.assertEqual(task["status"], "done", task)
        names = [s["name"] for s in task["stages"]]
        self.assertEqual(names, ["probe", "chunk", "transcribe", "tag", "embed", "compliance", "index"])
        by = {s["name"]: s["status"] for s in task["stages"]}
        self.assertEqual(by["transcribe"], "skipped", "未接 ASR 时 transcribe 必须是 skipped（契约 §4）")
        self.assertTrue(all(v in ("done", "skipped") for v in by.values()), by)

        asset = self.get(f"/ai/assets/{acc['asset_uid']}").json()
        self.assertEqual(asset["status"], "ready")
        self.assertEqual(asset["asset_type"], "video")
        self.assertEqual(len(asset["chunks"]), 3)  # 12 秒 / 5 秒窗口
        starts = [c["start_ts"] for c in asset["chunks"]]
        self.assertEqual(starts, [0.0, 5.0, 10.0], "镜头必须按时间先后返回")
        self.assertEqual(asset["chunks"][-1]["end_ts"], 12.0)
        self.assertIn("通勤", asset["tags_manual"])
        self.assertNotIn("vector", asset["chunks"][0], "详情接口不应外泄向量")

        hits = self.post("/ai/search", {"query": "通勤", "brand_id": "b1", "kind": "shot"}).json()["hits"]
        self.assertTrue(hits)
        self.assertIsInstance(hits[0]["start_ts"], float)
        self.assertIsNotNone(hits[0]["dense_rank"])

    def test_resubmit_same_bytes_returns_same_task(self):
        a = self.ingest("b1/a.png", b"same").json()
        b = self.ingest("b1/a-copy.png", b"same").json()
        self.assertEqual(a["task_id"], b["task_id"])
        self.assertTrue(b["deduplicated"])
        self.assertEqual(b["status"], "done")

    def test_cross_brand_same_file_rejected(self):
        self.make_brand("b2")
        self.ingest("b1/x.png", b"shared-file")
        r = self.ingest("b2/x.png", b"shared-file", brand_id="b2")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error_code"], "E5003")

    def test_missing_object_and_traversal_rejected(self):
        r = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/none.png", "sha256": sha(b"x")})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5004"))
        # root 外放一个真实存在的文件：只有越界检查生效才会被拒
        with open(os.path.join(self.tmp, "escape.png"), "wb") as fh:
            fh.write(b"x")
        r = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "../escape.png", "sha256": sha(b"x")})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5004"))

    def test_unknown_brand_404(self):
        r = self.ingest("b9/a.png", b"z", brand_id="b9")
        self.assertEqual((r.status_code, r.json()["error_code"]), (404, "E5002"))

    def test_sha_mismatch_fails_task_not_retryable(self):
        self.put_object("b1/m.png", b"actual")
        r = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/m.png", "sha256": sha(b"claimed")})
        self.assertEqual(r.status_code, 202)
        t = self.wait_done(r.json()["task_id"])
        self.assertEqual((t["status"], t["error_code"], t["retryable"]), ("failed", "E5004", False))

    def test_failed_task_resubmit_requeues(self):
        self.put_object("b1/r.png", b"later-fixed")
        bad = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/r.png", "sha256": sha(b"wrong")})
        # 提交正确 sha 的同一对象是新素材；这里验证同一 sha 的失败任务被重新入队
        self.put_object("b1/r.png", b"wrong")
        again = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/r.png", "sha256": sha(b"wrong")})
        self.assertEqual(bad.json()["task_id"], again.json()["task_id"])
        self.assertEqual(self.wait_done(again.json()["task_id"])["status"], "done")


class TestLicenseFiltering(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.make_brand()

    def test_unlicensed_asset_hidden_from_commercial_search(self):
        r = self.ingest("b1/无授权_通勤.png", b"no-license", license=False)
        self.wait_done(r.json()["task_id"])
        q = {"query": "通勤", "brand_id": "b1"}
        self.assertEqual(self.post("/ai/search", q).json()["hits"], [])
        self.assertTrue(self.post("/ai/search", {**q, "require_commercial": False}).json()["hits"])

    def test_index_refreshes_after_new_ingest(self):
        self.assertEqual(self.post("/ai/search", {"query": "拿铁", "brand_id": "b1"}).json()["hits"], [])
        self.wait_done(self.ingest("b1/拿铁_特写.png", b"latte").json()["task_id"])
        self.assertTrue(self.post("/ai/search", {"query": "拿铁", "brand_id": "b1"}).json()["hits"])


class TestCompliance(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.make_brand()

    def test_banned_word_and_color(self):
        r = self.post("/ai/compliance/check", {"brand_id": "b1", "text": "全网最好喝", "color_hex": "#00ff00"})
        self.assertEqual(r.status_code, 200)
        codes = {v["code"] for v in r.json()["violations"]}
        self.assertEqual(codes, {"BANNED_WORD", "COLOR_OFF_BRAND"})
        self.assertEqual(r.json()["compliance_score"], 0.0)

    def test_clean_text_scores_one(self):
        r = self.post("/ai/compliance/check", {"brand_id": "b1", "text": "通勤路上的一杯拿铁", "color_hex": "#6c4cf6"})
        self.assertEqual(r.json(), {"compliance_score": 1.0, "violations": []})

    def test_asset_license_is_checked(self):
        uid = self.ingest("b1/c.png", b"c", license=False).json()["asset_uid"]
        r = self.post("/ai/compliance/check", {"brand_id": "b1", "asset_uid": uid})
        self.assertEqual([v["code"] for v in r.json()["violations"]], ["LICENSE_MISSING"])

    def test_logo_check(self):
        r = self.post("/ai/compliance/check", {"brand_id": "b1",
                                                "logo": {"bbox": [500, 500, 600, 600], "image_size": [1080, 1080]}})
        self.assertIn("LOGO_ZONE", {v["code"] for v in r.json()["violations"]})


class TestAuth(ApiTestBase):
    token = "test-token"

    def test_token_required(self):
        r = self.client.post("/ai/brands", json={"brand_id": "b1", "name": "x"})
        self.assertEqual((r.status_code, r.json()["error_code"]), (401, "E5008"))
        r = self.client.post("/ai/brands", json={"brand_id": "b1", "name": "x"},
                             headers={"Authorization": "Bearer wrong"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.post("/ai/brands", {"brand_id": "b1", "name": "x"}).status_code, 200)

    def test_non_ascii_token_is_401_not_500(self):
        # 审查 #5：hmac.compare_digest 对非 ASCII str 抛 TypeError
        r = self.client.get("/ai/tasks/x", headers={"Authorization": "Bearer é".encode("latin-1")})
        self.assertEqual((r.status_code, r.json()["error_code"]), (401, "E5008"))


class TestAsyncExecution(ApiTestBase):
    def make_service(self, **kw):
        self.gate = threading.Event()
        return BrandvaultService(self.settings, adapters=Adapters(prober=lambda: GatedProber(self.gate)),
                                 executor_factory=lambda run: ThreadPoolTaskExecutor(run, 2))

    def tearDown(self):
        self.gate.set()
        super().tearDown()

    def test_ingest_returns_before_pipeline_finishes(self):
        self.make_brand()
        t0 = time.time()
        r = self.ingest("b1/慢_通勤.mp4", b"slow-video")
        self.assertEqual(r.status_code, 202)
        self.assertLess(time.time() - t0, 2.0)
        status = self.get(f"/ai/tasks/{r.json()['task_id']}").json()["status"]
        self.assertIn(status, ("queued", "probing"), "管道被闸住时任务不能已完成")
        self.gate.set()
        self.assertEqual(self.wait_done(r.json()["task_id"])["status"], "done")


class TestRecovery(ApiTestBase):
    def test_unfinished_tasks_rerun_on_restart(self):
        self.make_brand()
        digest = self.put_object("b1/恢复.png", b"recover-me")
        # 模拟进程在入队后、执行前崩溃：只建任务，不执行
        svc_dead = BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber),
                                     executor_factory=lambda run: _Noop(), recover=False)
        from brandvault_api import schemas
        acc = svc_dead.submit_ingest(schemas.IngestRequest(brand_id="b1", object_key="b1/恢复.png", sha256=digest))
        self.assertEqual(self.svc.tasks.get(acc.task_id)["status"], "queued")
        svc_new = self.make_service()  # 重启：recover=True
        try:
            self.assertEqual(svc_new.tasks.get(acc.task_id)["status"], "done")
        finally:
            svc_new.shutdown()


class _Noop:
    def submit(self, task_id):
        pass

    def shutdown(self, wait=True):
        pass


class TestReviewRegressions(ApiTestBase):
    """2026-12-08 独立审查发现的问题，每条一个回归用例。"""

    def setUp(self):
        super().setUp()
        self.make_brand()

    def test_retry_after_mid_pipeline_failure_keeps_metadata(self):
        # #1：embed 首次失败 → 重试时 probe/chunk 命中缓存，素材不能丢时长和标签
        flaky = _FlakyEmbedder()
        self.svc.shutdown()
        self.svc = BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber, embedder=flaky),
                                     executor_factory=InlineExecutor)
        self.client = TestClient(create_app(self.svc))
        first = self.ingest("b1/重试_通勤.mp4", b"retry-video", tags_manual=["通勤"]).json()
        t = self.get(f"/ai/tasks/{first['task_id']}").json()
        self.assertEqual((t["status"], t["error_code"], t["retryable"]), ("failed", "E5007", True))
        self.assertNotIn("/", t["error_message"], "失败原因不应带服务器路径")
        again = self.ingest("b1/重试_通勤.mp4", b"retry-video", tags_manual=["通勤"]).json()
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertEqual(self.get(f"/ai/tasks/{first['task_id']}").json()["status"], "done")
        a = self.get(f"/ai/assets/{first['asset_uid']}").json()
        self.assertEqual((a["status"], a["duration_sec"]), ("ready", 12.0))
        self.assertIn("通勤", a["tags_ai"])
        self.assertTrue(all(c["tags"] for c in a["chunks"]))
        hits = self.post("/ai/search", {"query": "通勤", "brand_id": "b1"}).json()["hits"]
        self.assertTrue(hits and hits[0]["bm25_rank"] is not None)

    def test_recover_after_crash_between_index_and_done(self):
        # #1：index 跑完、没写 done 时进程被杀 → 重启后素材必须是 ready 且元数据完整
        acc = self.ingest("b1/崩溃_通勤.mp4", b"crash-video", tags_manual=["通勤"]).json()
        self.svc.tasks.update(acc["task_id"], status="indexing")
        self.svc.shutdown()
        self.svc = self.make_service()  # recover=True
        self.client = TestClient(create_app(self.svc))
        self.assertEqual(self.get(f"/ai/tasks/{acc['task_id']}").json()["status"], "done")
        a = self.get(f"/ai/assets/{acc['asset_uid']}").json()
        self.assertEqual((a["status"], a["duration_sec"]), ("ready", 12.0))
        self.assertTrue(a["tags_ai"] and a["compliance"] is not None)

    def test_cross_brand_rejected_while_first_task_queued(self):
        # #2：A 的任务还在排队（素材行未写），B 提交同一文件也必须 409
        self.make_brand("b2")
        self.svc.shutdown()
        self.svc = BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber),
                                     executor_factory=lambda run: _Noop(), recover=False)
        self.client = TestClient(create_app(self.svc))
        self.assertEqual(self.ingest("b1/q.png", b"queued-shared").json()["status"], "queued")
        r = self.ingest("b2/q.png", b"queued-shared", brand_id="b2")
        self.assertEqual((r.status_code, r.json()["error_code"]), (409, "E5003"))

    def test_resubmit_after_failure_uses_new_request(self):
        # #3：首次 object_key 指向坏文件失败；换 key 重提交必须用新 key
        digest = sha(b"good-bytes")
        self.put_object("b1/partial.png", b"good-by")  # 上传不完整
        r1 = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/partial.png", "sha256": digest})
        self.assertEqual(self.get(f"/ai/tasks/{r1.json()['task_id']}").json()["status"], "failed")
        self.put_object("b1/full.png", b"good-bytes")
        r2 = self.post("/ai/assets/ingest", {"brand_id": "b1", "object_key": "b1/full.png", "sha256": digest,
                                             "license": {"license_id": "L2"}})
        self.assertEqual(r2.json()["task_id"], r1.json()["task_id"])
        self.assertEqual(self.get(f"/ai/tasks/{r1.json()['task_id']}").json()["status"], "done")
        self.assertEqual(self.get(f"/ai/assets/{r2.json()['asset_uid']}").json()["license"]["license_id"], "L2")

    def test_unexpected_errors_return_error_body(self):
        # #5：非 ASCII 令牌不能 500；未处理异常返回 ErrorBody
        self.svc.search = _boom  # type: ignore[method-assign]
        client = TestClient(create_app(self.svc), raise_server_exceptions=False)
        r = client.post("/ai/search", json={"query": "x"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json(), {"error_code": "E5007", "message": "内部错误，请稍后重试", "retryable": True})

    def test_executor_unavailable_gives_503_and_retryable_failure(self):
        # #4：执行器挂了不能留下没人管的 queued 任务
        self.svc.executor.shutdown()
        self.svc.executor = _Broken()
        r = self.ingest("b1/broken.png", b"broken")
        self.assertEqual((r.status_code, r.json()["error_code"]), (503, "E5006"))
        self.svc.executor = InlineExecutor(self.svc.run_ingest_task)
        again = self.ingest("b1/broken.png", b"broken").json()
        self.assertEqual(again["status"], "done")

    def test_compliance_check_does_not_leak_other_brand_asset(self):
        self.make_brand("b2")
        uid = self.ingest("b1/own.png", b"own").json()["asset_uid"]
        r = self.post("/ai/compliance/check", {"brand_id": "b2", "asset_uid": uid})
        self.assertEqual((r.status_code, r.json()["error_code"]), (404, "E5002"))

    def test_openapi_has_bearer_and_no_unused_422(self):
        spec = self.client.get("/openapi.json").json()
        self.assertIn("HTTPBearer", spec["components"]["securitySchemes"])
        self.assertNotIn("HTTPValidationError", spec["components"]["schemas"])
        self.assertNotIn("422", spec["paths"]["/ai/search"]["post"]["responses"])


class _UrlFetcher:
    """模拟 OSS：拉到临时副本、能签 URL、任务结束要 release。"""

    name = "fake-oss"

    def __init__(self, root):
        from brandvault_api.objects import LocalDirFetcher

        self.inner = LocalDirFetcher(root)
        self.released = []

    def exists(self, key):
        return self.inner.exists(key)

    def fetch(self, key):
        import shutil as _sh

        src = self.inner.fetch(key)
        root, ext = os.path.splitext(src)
        dst = root + ".tmpcopy" + ext  # 与真实 OssFetcher 一样保留扩展名
        _sh.copy(src, dst)
        return dst

    def release(self, path):
        self.released.append(path)
        os.unlink(path)

    def url_for(self, key):
        return f"https://oss.example/{key}?x-oss-signature=SECRET"


class _UrlAsr:
    name = "url-asr"
    accepts_url = True
    seen = []

    def transcribe(self, path, url=None):
        _UrlAsr.seen.append(url)
        return [{"start": 0.0, "end": 4.0, "text": "门店 拿铁"}]


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestCloudAdaptersWiring(ApiTestBase):
    def make_service(self, **kw):
        self.fetcher = _UrlFetcher(self.objects)
        return BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber, transcriber=_UrlAsr),
                                 fetcher=self.fetcher, executor_factory=InlineExecutor)

    def test_signed_url_reaches_asr_but_is_never_persisted(self):
        self.make_brand()
        acc = self.ingest("b1/门店.mp4", b"store-video").json()
        self.assertEqual(self.get(f"/ai/tasks/{acc['task_id']}").json()["status"], "done")
        self.assertEqual(_UrlAsr.seen[-1], "https://oss.example/b1/门店.mp4?x-oss-signature=SECRET")
        self.assertEqual(len(self.fetcher.released), 1, "临时副本必须删除")
        with open(self.settings.db_path, "rb") as fh:
            self.assertNotIn(b"x-oss-signature", fh.read(), "签名 URL 不能落库")
        hits = self.post("/ai/search", {"query": "拿铁", "brand_id": "b1"}).json()["hits"]
        self.assertTrue(hits and hits[0]["start_ts"] == 0.0)
        self.assertIn("拿铁", hits[0]["text"])

    def test_healthz_reports_adapters_without_secrets(self):
        h = self.client.get("/healthz").json()
        self.assertEqual(h["adapters"]["object_store"], "fake-oss")
        self.assertEqual(h["adapters"]["asr"], "url-asr")


class _FailingAsr:
    name = "failing-asr"

    def __init__(self):
        from brandvault_adapters._http import RemoteError

        self.err = RemoteError(200, "InvalidFile.DownloadFailed", "cannot download", False)

    def transcribe(self, path):
        if _FailingAsr.fail:
            raise self.err
        return [{"start": 0.0, "end": 3.0, "text": "补做的转写"}]


class _KeyErrorEmbedder:
    name = "bad-key"
    dim = 8

    def embed_text(self, text):
        from brandvault_adapters._http import RemoteError

        raise RemoteError(401, "InvalidApiKey", "Invalid API-key provided.", False)


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestI2ReviewRegressions(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.make_brand()

    def _svc(self, **adapters):
        self.svc.shutdown()
        self.svc = BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber, **adapters),
                                     executor_factory=InlineExecutor)
        self.client = TestClient(create_app(self.svc))

    def test_optional_stage_failure_is_visible_and_resubmit_fills_it(self):
        _FailingAsr.fail = True
        self._svc(transcriber=_FailingAsr)
        acc = self.ingest("b1/口播.mp4", b"talking-video").json()
        t = self.get(f"/ai/tasks/{acc['task_id']}").json()
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["warnings"], ["transcribe: InvalidFile.DownloadFailed"])
        tr = [s for s in t["stages"] if s["name"] == "transcribe"][0]
        self.assertEqual((tr["status"], tr["error_code"]), ("failed", "InvalidFile.DownloadFailed"))
        _FailingAsr.fail = False
        again = self.ingest("b1/口播.mp4", b"talking-video").json()
        self.assertEqual(again["task_id"], acc["task_id"])
        t = self.get(f"/ai/tasks/{acc['task_id']}").json()
        self.assertEqual((t["status"], t["warnings"]), ("done", []))
        hits = self.post("/ai/search", {"query": "补做的转写", "brand_id": "b1"}).json()["hits"]
        self.assertTrue(hits and "补做的转写" in hits[0]["text"])

    def test_permanent_remote_error_is_not_retryable(self):
        self._svc(embedder=_KeyErrorEmbedder())
        acc = self.ingest("b1/k.png", b"key-error").json()
        t = self.get(f"/ai/tasks/{acc['task_id']}").json()
        self.assertEqual((t["status"], t["retryable"]), ("failed", False))
        self.assertIn("InvalidApiKey", t["error_message"])

    def test_search_falls_back_to_bm25_when_query_embedding_fails(self):
        self.ingest("b1/门店_拿铁.png", b"bm25-only", tags_manual=["拿铁"])
        self.svc.adapters.embedder = _KeyErrorEmbedder()
        hits = self.post("/ai/search", {"query": "拿铁", "brand_id": "b1"}).json()["hits"]
        self.assertTrue(hits)
        self.assertIsNone(hits[0]["dense_rank"])
        self.assertEqual(hits[0]["bm25_rank"], 1)


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestAdminReprocess(ApiTestBase):
    def _env(self, **extra):
        env = {"BRANDVAULT_DB": self.settings.db_path, "BRANDVAULT_OBJECT_ROOT": self.objects}
        env.update(extra)
        return env

    def test_preflight_failure_changes_nothing(self):
        from unittest import mock

        from brandvault_api import admin

        self.make_brand()
        self.ingest("b1/p.png", b"preflight")
        self.svc.shutdown()
        bad = Adapters(embedder=_KeyErrorEmbedder())
        with mock.patch.dict(os.environ, self._env(), clear=False), \
                mock.patch.object(admin, "build_from_env", return_value=(bad, None, {})):
            self.assertEqual(admin.main(["reprocess", "--all"]), 2)
        self.svc = self.make_service()
        self.client = TestClient(create_app(self.svc))
        self.assertTrue(self.post("/ai/search", {"query": "p", "brand_id": "b1"}).json()["hits"],
                        "预检失败时素材必须仍可检索")

    def test_reprocess_all_reruns_and_keeps_searchable(self):
        from unittest import mock

        from brandvault_api import admin
        from brandvault_api.objects import LocalDirFetcher

        self.make_brand()
        self.ingest("b1/r_拿铁.png", b"reproc", tags_manual=["拿铁"])
        self.svc.shutdown()
        good = Adapters(prober=FakeProber)
        with mock.patch.dict(os.environ, self._env(), clear=False), \
                mock.patch.object(admin, "build_from_env", return_value=(good, LocalDirFetcher(self.objects), {})):
            self.assertEqual(admin.main(["reprocess", "--all"]), 0)
        self.svc = self.make_service()
        self.client = TestClient(create_app(self.svc))
        self.assertTrue(self.post("/ai/search", {"query": "拿铁", "brand_id": "b1"}).json()["hits"])


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestStartupGuards(unittest.TestCase):
    def test_missing_token_refuses_to_start(self):
        # #7：没配 token 又没显式关闭鉴权 → 拒绝启动
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                create_app(settings=Settings(db_path=f"{d}/x.db", object_root=d))

    def test_second_process_refused(self):
        # #8：单进程锁
        from brandvault_api.service import ProcessLock

        with tempfile.TemporaryDirectory() as d:
            a, b = ProcessLock(f"{d}/x.db"), ProcessLock(f"{d}/x.db")
            a.acquire()
            try:
                if os.name != "nt":  # flock 在同一进程的不同 fd 之间也互斥
                    with self.assertRaises(RuntimeError):
                        b.acquire()
            finally:
                a.release()
            b.acquire()
            b.release()


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestExecutorRerun(unittest.TestCase):
    def test_submit_while_running_runs_again(self):
        # #4：任务在执行中被再次提交 → 跑完后再跑一次，而不是被丢弃
        gate, calls = threading.Event(), []

        def runner(tid):
            calls.append(tid)
            if len(calls) == 1:
                gate.wait(5)

        ex = ThreadPoolTaskExecutor(runner, 2)
        try:
            ex.submit("t1")
            time.sleep(0.05)
            ex.submit("t1")
            gate.set()
            deadline = time.time() + 3
            while len(calls) < 2 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(calls, ["t1", "t1"])
        finally:
            ex.shutdown()


@unittest.skipUnless(HAVE_API, "需要 fastapi")
class TestDeadPool(ApiTestBase):
    def make_service(self, **kw):
        return BrandvaultService(self.settings, adapters=Adapters(prober=FakeProber),
                                 executor_factory=lambda run: ThreadPoolTaskExecutor(run, 1))

    def test_every_submit_on_dead_pool_is_503(self):
        # 修复回归：第一次提交失败后 task_id 曾残留在 inflight，第二次提交静默返回 queued
        self.make_brand()
        self.svc.executor.shutdown()
        for _ in range(2):
            r = self.ingest("b1/dead.png", b"dead")
            self.assertEqual((r.status_code, r.json()["error_code"]), (503, "E5006"))


class _FlakyEmbedder:
    name = "flaky"
    dim = 64

    def __init__(self):
        from brandvault import HashEmbedder

        self.inner = HashEmbedder(dim=64, name="flaky")
        self.fail_next = True

    def embed_text(self, text):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("model timeout at /srv/secret/path")
        return self.inner.embed_text(text)


class _Broken:
    def submit(self, task_id):
        raise RuntimeError("executor down")

    def shutdown(self, wait=True):
        pass


def _boom(*_a, **_k):
    raise ValueError("boom")


if __name__ == "__main__":
    unittest.main()
