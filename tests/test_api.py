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
                                 api_token=self.token)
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


if __name__ == "__main__":
    unittest.main()
