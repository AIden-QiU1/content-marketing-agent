"""brandvault 测试。零第三方依赖：python -m unittest discover -s tests -v"""

from __future__ import annotations

import os
import tempfile
import unittest

from brandvault import (
    Asset,
    AssetType,
    BrandProfile,
    HashEmbedder,
    HybridSearch,
    License,
    LogoRules,
    Store,
    asset_uid_from_sha256,
    build_default_pipeline,
    check_banned_words,
    check_color,
    check_license,
    check_logo_placement,
    compliance_score,
    delta_e2000,
    deterministic_point_id,
    hex_to_lab,
    sha256_bytes,
    sha256_file,
)
from brandvault.models import StageStatus


class TestContentAddress(unittest.TestCase):
    def test_same_bytes_same_uid(self):
        a = asset_uid_from_sha256(sha256_bytes(b"hello"))
        b = asset_uid_from_sha256(sha256_bytes(b"hello"))
        self.assertEqual(a, b)
        self.assertNotEqual(a, asset_uid_from_sha256(sha256_bytes(b"hello2")))

    def test_file_hash_matches_bytes_hash(self):
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            fh.write(b"brand asset payload")
            path = fh.name
        try:
            self.assertEqual(sha256_file(path), sha256_bytes(b"brand asset payload"))
        finally:
            os.unlink(path)

    def test_point_id_is_deterministic(self):
        p1 = deterministic_point_id("ast_1", "chunk", "shot", "0")
        p2 = deterministic_point_id("ast_1", "chunk", "shot", "0")
        p3 = deterministic_point_id("ast_1", "chunk", "shot", "1")
        self.assertEqual(p1, p2)
        self.assertNotEqual(p1, p3)


class TestColor(unittest.TestCase):
    def test_identical_color_zero_delta(self):
        self.assertAlmostEqual(delta_e2000(hex_to_lab("#6c4cf6"), hex_to_lab("#6c4cf6")), 0.0, places=6)

    def test_known_pair_delta_e2000(self):
        # CIEDE2000 官方示例：Lab(50,2.6772,-79.7751) vs Lab(50,0,-82.7485) → 2.0425
        d = delta_e2000((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485))
        self.assertAlmostEqual(d, 2.0425, places=3)

    def test_off_brand_color_flagged(self):
        brand = BrandProfile(brand_id="b", name="n", palette_hex=["#6c4cf6"])
        self.assertEqual(check_color("#6c4cf6", brand), [])
        v = check_color("#00ff00", brand)
        self.assertTrue(v)
        self.assertEqual(v[0].code, "COLOR_OFF_BRAND")


class TestCompliance(unittest.TestCase):
    def setUp(self):
        self.brand = BrandProfile(
            brand_id="b1",
            name="拾光咖啡",
            banned_words=["最", "第一", "top"],
            palette_hex=["#6c4cf6", "#ffb34d"],
            logo_rules=LogoRules(),
        )

    def test_banned_word_cn_and_en(self):
        self.assertTrue(check_banned_words("全网最好喝", self.brand))
        self.assertTrue(check_banned_words("This is TOP quality", self.brand))
        self.assertEqual(check_banned_words("口感顺滑，通勤刚好", self.brand), [])

    def test_english_word_boundary_no_false_positive(self):
        self.assertEqual(check_banned_words("laptop 支架", self.brand), [])

    def test_logo_placement_pass_and_fail(self):
        # 1920x1080 画布，Logo 在右上安全区内
        good = check_logo_placement((1500, 60, 1800, 260), (1920, 1080), self.brand.logo_rules)
        self.assertEqual(good[1], [])
        self.assertEqual(good[0], 1.0)
        # 贴边 + 拉伸 + 中心区
        bad = check_logo_placement((0, 0, 400, 1200), (1920, 1080), self.brand.logo_rules)
        self.assertTrue(bad[1])
        codes = {v.code for v in bad[1]}
        self.assertIn("LOGO_EDGE", codes)
        self.assertIn("LOGO_ASPECT", codes)

    def test_license_expiry_and_scope(self):
        expired = License("l1", scope="commercial", valid_until="2026-01-01")
        self.assertTrue(any(v.code == "LICENSE_EXPIRED_OR_SCOPE" for v in check_license(expired, "2026-12-05")))
        ok = License("l2", scope="commercial", channels=("抖音",), valid_until="2027-01-01")
        self.assertEqual(check_license(ok, "2026-12-05", "抖音"), [])
        self.assertTrue(check_license(ok, "2026-12-05", "小红书"))
        internal = License("l3", scope="internal")
        self.assertTrue(any(v.code == "LICENSE_NOT_COMMERCIAL" for v in check_license(internal, "2026-12-05")))

    def test_score_monotonic(self):
        self.assertEqual(compliance_score([]), 1.0)
        blocker = check_banned_words("最好", self.brand)
        self.assertLess(compliance_score(blocker), 1.0)


class _FixedProber:
    name = "fixed-prober"

    def __init__(self, duration):
        self.duration = duration

    def probe(self, path):
        return {"asset_type": "video", "mime": "video/mp4", "duration_sec": self.duration,
                "width": 1080, "height": 1920}


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.video = os.path.join(self.tmp, "开箱实拍_通勤.mp4")
        with open(self.video, "wb") as fh:
            fh.write(b"fake-video-bytes" * 64)
        self.image = os.path.join(self.tmp, "产品主图_夏日咖啡.png")
        with open(self.image, "wb") as fh:
            fh.write(b"fake-image-bytes" * 32)

        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.brand = BrandProfile(brand_id="b1", name="拾光咖啡", banned_words=["最"])
        self.store.save_brand(self.brand)
        self.pipe = build_default_pipeline(self.store)

    def _asset(self, path: str, asset_type: AssetType, duration=None) -> Asset:
        sha = sha256_file(path)
        return Asset(
            asset_uid=asset_uid_from_sha256(sha),
            brand_id="b1",
            path=path,
            asset_type=asset_type,
            sha256=sha,
            size_bytes=os.path.getsize(path),
            duration_sec=duration,
            license=License("lic-1", scope="commercial", channels=("抖音",)),
            tags_manual=["通勤", "实拍"],
        )

    def test_ingest_video_creates_time_coded_chunks(self):
        asset = self._asset(self.video, AssetType.VIDEO, duration=12.0)
        results = self.pipe.run(asset, self.brand)
        names = [r.stage for r in results]
        self.assertEqual(names, ["probe", "chunk", "transcribe", "tag", "embed", "compliance", "index"])
        self.assertTrue(all(r.status is not StageStatus.FAILED for r in results))
        self.assertEqual(asset.status, "ready")

        chunks = self.store.chunks(asset_uid=asset.asset_uid)
        self.assertGreaterEqual(len(chunks), 2)
        for c in chunks:
            self.assertIsNotNone(c.start_ts)
            self.assertIsNotNone(c.end_ts)
            self.assertLess(c.start_ts, c.end_ts)
            self.assertTrue(c.vector)

    def test_second_run_caches_all_cacheable_stages(self):
        asset = self._asset(self.video, AssetType.VIDEO, duration=12.0)
        self.pipe.run(asset, self.brand)
        again = self._asset(self.video, AssetType.VIDEO, duration=12.0)
        results = self.pipe.run(again, self.brand)
        status = {r.stage: r.cached for r in results}
        # compliance 依赖当天日期与授权、index 负责落库置 ready：设计上每次都执行
        self.assertEqual(status, {"probe": True, "chunk": True, "transcribe": True, "tag": True,
                                  "embed": True, "compliance": False, "index": False})

    def test_rerun_with_fresh_asset_object_restores_all_outputs(self):
        # 回归（2026-12-08 审查发现）：重试 / 重启恢复时调用方会传入新的 Asset 对象；
        # 缓存命中的阶段若不回填，资产会丢时长、AI 标签、合规结果，且永远停在 parsing。
        first = self._asset(self.video, AssetType.VIDEO, duration=None)
        self.pipe._prober = _FixedProber(12.0)  # noqa: SLF001
        self.pipe.run(first, self.brand)
        ref = self.store.get_asset(first.asset_uid)

        fresh = self._asset(self.video, AssetType.VIDEO, duration=None)
        fresh.status = "parsing"
        self.store.upsert_asset(fresh)  # 与 API 执行器一致：先落一条 parsing 记录再跑管道
        self.pipe.run(fresh, self.brand)
        got = self.store.get_asset(fresh.asset_uid)
        self.assertEqual(got.status, "ready")
        self.assertEqual(got.duration_sec, 12.0)
        self.assertEqual(got.tags_ai, ref.tags_ai)
        self.assertTrue(got.tags_ai)
        self.assertIn("compliance", got.meta)
        chunks = self.store.chunks(asset_uid=fresh.asset_uid)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(c.tags and c.vector for c in chunks))

    def test_changing_embedder_only_reruns_downstream(self):
        asset = self._asset(self.video, AssetType.VIDEO, duration=12.0)
        self.pipe.run(asset, self.brand)
        pipe2 = build_default_pipeline(self.store, embedder=HashEmbedder(dim=128, name="hash-v2"))
        again = self._asset(self.video, AssetType.VIDEO, duration=12.0)
        results = {r.stage: r for r in pipe2.run(again, self.brand)}
        self.assertTrue(results["probe"].cached)
        self.assertTrue(results["chunk"].cached)
        self.assertFalse(results["embed"].cached, "换 embedding 模型必须重算 embed")
        self.assertFalse(results["index"].cached, "向量变了必须重建索引")

    def test_banned_word_in_transcript_blocks_compliance(self):
        asset = self._asset(self.video, AssetType.VIDEO, duration=6.0)

        class FakeASR:
            name = "fake"

            def transcribe(self, path):
                return [{"start": 0.0, "end": 6.0, "text": "这是全网最好喝的咖啡"}]

        pipe = build_default_pipeline(self.store, transcriber=FakeASR())
        results = pipe.run(asset, self.brand)
        comp = next(r for r in results if r.stage == "compliance")
        self.assertLess(comp.output["score"], 1.0)
        self.assertTrue(any(v["code"] == "BANNED_WORD" for v in comp.output["violations"]))


class TestRetrieval(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.brand = BrandProfile(brand_id="b1", name="拾光咖啡")
        self.store.save_brand(self.brand)
        self.pipe = build_default_pipeline(self.store)
        self.hs = HybridSearch(self.store, HashEmbedder())
        self.tmp = tempfile.mkdtemp()

    def _ingest(self, name: str, body: bytes, asset_type=AssetType.IMAGE, license_=None, tags=None):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(body)
        sha = sha256_file(path)
        asset = Asset(
            asset_uid=asset_uid_from_sha256(sha),
            brand_id="b1",
            path=path,
            asset_type=asset_type,
            sha256=sha,
            size_bytes=len(body),
            license=license_ or License("l", scope="commercial", channels=("抖音",)),
            tags_manual=tags or [],
        )
        self.store.upsert_asset(asset)
        self.pipe.run(asset, self.brand)
        return asset

    def test_rrf_returns_hits_with_time_codes(self):
        asset = self._ingest("通勤_咖啡.png", b"a" * 128, tags=["通勤", "咖啡"])
        hits = self.hs.search("通勤 咖啡", top_k=5, brand_id="b1")
        self.assertTrue(hits)
        self.assertEqual(hits[0].asset_uid, asset.asset_uid)
        self.assertGreater(hits[0].score, 0.0)
        self.assertIsNotNone(hits[0].dense_rank)
        self.assertIsNotNone(hits[0].bm25_rank)

    def test_video_hits_carry_time_coordinates(self):
        asset = Asset(
            asset_uid=asset_uid_from_sha256(sha256_bytes(b"v" * 64)),
            brand_id="b1",
            path=os.path.join(self.tmp, "通勤实拍.mp4"),
            asset_type=AssetType.VIDEO,
            sha256=sha256_bytes(b"v" * 64),
            duration_sec=12.0,
            license=License("l", scope="commercial"),
            tags_manual=["通勤"],
        )
        with open(asset.path, "wb") as fh:
            fh.write(b"v" * 64)
        self.store.upsert_asset(asset)
        self.pipe.run(asset, self.brand)
        hits = self.hs.search("通勤", brand_id="b1", kind="shot")
        self.assertTrue(hits)
        self.assertIsNotNone(hits[0].start_ts)
        self.assertIsNotNone(hits[0].end_ts)

    def test_expired_license_filtered_before_ranking(self):
        expired = License("l-exp", scope="commercial", valid_until="2020-01-01")
        self._ingest("过期素材.png", b"b" * 128, license_=expired, tags=["通勤", "咖啡"])
        hits = self.hs.search("通勤 咖啡", top_k=5, brand_id="b1", day="2026-12-05")
        self.assertEqual(hits, [], "到期素材必须在排序前被过滤")

    def test_channel_scope_filter(self):
        self._ingest("仅小红书.png", b"c" * 128, license_=License("l-xhs", scope="commercial", channels=("小红书",)), tags=["通勤"])
        self.assertTrue(self.hs.search("通勤", brand_id="b1", channel="小红书"))
        self.assertEqual(self.hs.search("通勤", brand_id="b1", channel="抖音"), [])

    def test_non_commercial_excluded_by_default(self):
        self._ingest("内部素材.png", b"d" * 128, license_=License("l-int", scope="internal"), tags=["通勤"])
        self.assertEqual(self.hs.search("通勤", brand_id="b1"), [])
        self.assertTrue(self.hs.search("通勤", brand_id="b1", require_commercial=False))

    def test_missing_license_excluded_by_default(self):
        # 回归：LICENSE_MISSING 是 major 而非 blocker，曾被默认可商用检索放行（2026-12-08 修复）
        path = os.path.join(self.tmp, "无授权素材.png")
        with open(path, "wb") as fh:
            fh.write(b"e" * 128)
        sha = sha256_file(path)
        asset = Asset(asset_uid=asset_uid_from_sha256(sha), brand_id="b1", path=path,
                      asset_type=AssetType.IMAGE, sha256=sha, license=None, tags_manual=["通勤"])
        self.store.upsert_asset(asset)
        self.pipe.run(asset, self.brand)
        self.assertEqual(self.hs.search("通勤", brand_id="b1"), [])
        self.assertTrue(self.hs.search("通勤", brand_id="b1", require_commercial=False))


if __name__ == "__main__":
    unittest.main()


class TestSegmentAssignment(unittest.TestCase):
    """转写文本 → 镜头的分配规则（I2）。"""

    def chunks(self):
        from brandvault.models import Chunk

        return [Chunk(f"c{i}", "a", "b", "shot", start_ts=s, end_ts=e)
                for i, (s, e) in enumerate([(0.0, 5.0), (5.0, 10.0), (10.0, 12.0)])]

    def test_words_go_to_shot_containing_midpoint(self):
        from brandvault.pipeline import _apply_segments

        cs = self.chunks()
        _apply_segments(cs, [{"start": 3.0, "end": 7.0, "text": "这杯 拿铁", "words": [
            {"start": 3.0, "end": 4.8, "text": "这杯"}, {"start": 4.9, "end": 5.4, "text": "拿铁", "punctuation": "。"}]}])
        self.assertEqual([c.text for c in cs], ["这杯", "拿铁。", ""])

    def test_sentence_without_words_ignores_grazing_overlap(self):
        from brandvault.pipeline import _apply_segments

        cs = self.chunks()
        _apply_segments(cs, [{"start": 0.5, "end": 5.3, "text": "第一句"},   # 只擦到第二个镜头 0.3 秒
                             {"start": 5.5, "end": 11.5, "text": "第二句"}])  # 跨两个镜头
        self.assertEqual([c.text for c in cs], ["第一句", "第二句", "第二句"])

    def test_words_after_last_shot_end_go_to_last_shot(self):
        from brandvault.pipeline import _apply_segments

        cs = self.chunks()
        _apply_segments(cs, [{"start": 11.8, "end": 12.4, "text": "尾", "words": [
            {"start": 11.9, "end": 12.3, "text": "尾"}]}])
        self.assertEqual(cs[-1].text, "尾")
