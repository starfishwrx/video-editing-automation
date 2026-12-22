import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import material_cache, shot_analyzer, timing_contract
from orchestrator import vision_analyzer as vision
from vision_fixtures import SHOT_ID, first_pass as _first_pass, text_response as _text


class MaterialCacheTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("JY_")}
        env.update(JY_VISION_CACHE_DIR=str(self.root / "cache"), JY_SLOT_DIR=str(self.root / "slots"),
                   JY_VISION_TEXT_PASS="1", JY_VISION_TEXT_MIN_SHOTS="1")
        self.stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
        self.video = self.root / "source.mp4"
        self.video.write_bytes(b"same source")
        self.frame = self.root / "frame.jpg"
        self.frame.write_bytes(b"frame")
        self.manifest = {"product_id": "p", "product": "same product", "material_sources": [str(self.video)]}

    def raw(self, manifest, base, report, **kwargs):
        frame = report / "frame.jpg"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_bytes(b"frame")
        return {"ok": True, "shots": [{"shot_id": SHOT_ID, "video": manifest["material_sources"][0],
            "source_start": 0, "source_end": 9.4, "frame_exists": True,
            "frame_path": str(frame), "frame_paths": [str(frame)], "status": "pending_analysis"}], "issues": []}

    def test_warm_product_skips_cutting_frames_and_all_observation_calls(self):
        def response(sheet, *args, **kwargs):
            return _text(["80抽"]) if sheet.name.startswith("text_") else (True, _first_pass())
        with mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=self.raw) as prepare, \
                mock.patch.object(vision, "_sample_frames", return_value=[{
                    "path": str(self.frame), "timestamp": 7.4, "suffix": "t1"}]) as frames, \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_run_vision_with_retry", side_effect=response) as api:
            first = material_cache.analyze_source(self.manifest, self.root, self.root / "a")
            warm = material_cache.analyze_source(self.manifest, self.root, self.root / "b")
            vision._vision_cache_path(self.root / "a").write_text("{}", encoding="utf8")
            retained = material_cache.analyze_source(self.manifest, self.root, self.root / "a")
            self.assertTrue(retained["material_cache"]["ready"])
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(frames.call_count, 1)
        self.assertEqual(api.call_count, 3)
        self.assertTrue(first["material_cache"]["ready"] and warm["material_cache"]["ready"])

    def test_duration_refresh_keeps_cached_frames_and_visual_observations(self):
        def response(sheet, *args, **kwargs):
            return _text(["80抽"]) if sheet.name.startswith("text_") else (True, _first_pass())

        bound = {"duration_us": 9_399_667, "source": "ffprobe_video_stream", "confidence": "HIGH"}

        def confirmed_probe(path, *, on_confirmed, **kwargs):
            on_confirmed(bound)
            return bound

        with mock.patch.dict(os.environ, {"JY_MATERIAL_EVIDENCE_DB": str(self.root / "media.sqlite3")}), \
                mock.patch.object(material_cache, "_duration_protocol",
                                  side_effect=lambda ffprobe: "reader-one" if ffprobe else None), \
                mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=self.raw) as prepare, \
                mock.patch.object(vision, "_sample_frames", return_value=[{
                    "path": str(self.frame), "timestamp": 7.4, "suffix": "t1"}]) as frames, \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_run_vision_with_retry", side_effect=response) as api, \
                mock.patch.object(timing_contract, "probe_material_duration_us", side_effect=confirmed_probe) as probe:
            first = material_cache.analyze_source(self.manifest, self.root, self.root / "a")
            warm = material_cache.analyze_source(self.manifest, self.root, self.root / "b", ffprobe="ffprobe")
            again = material_cache.analyze_source(self.manifest, self.root, self.root / "c", ffprobe="ffprobe")
        self.assertEqual((prepare.call_count, frames.call_count, api.call_count, probe.call_count), (1, 1, 3, 1))
        self.assertEqual(first["shots"][0]["source_end"], warm["shots"][0]["source_end"])
        self.assertEqual(warm["shots"][0]["material_duration_us"], 9_399_667)
        self.assertEqual(warm["shots"][0]["analysis_cache_key"], first["shots"][0]["analysis_cache_key"])
        self.assertEqual(again["material_cache"]["sources_hit"], 1)

    def test_unconfirmed_duration_or_changed_source_cannot_refresh_cache(self):
        with mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=self.raw):
            material_cache.analyze_source(self.manifest, self.root, self.root / "a", vision=False)
        with mock.patch.object(timing_contract, "probe_material_duration_us", return_value={
                "duration_us": 9_399_667, "source": "container_duration", "confidence": "LOW"}), \
                self.assertRaisesRegex(ValueError, "MATERIAL_DURATION_BOUND_UNCONFIRMED"):
            material_cache.analyze_source(self.manifest, self.root, self.root / "b", ffprobe="ffprobe", vision=False)
        def changed(*args, **kwargs):
            self.video.write_bytes(b"source changed during probing")
            return {"duration_us": 9_399_667, "source": "ffprobe_video_stream", "confidence": "HIGH"}
        with mock.patch.object(timing_contract, "probe_material_duration_us", side_effect=changed), \
                self.assertRaisesRegex(ValueError, "MATERIAL_SOURCE_CHANGED_DURING_PREPARATION"):
            material_cache.analyze_source(self.manifest, self.root, self.root / "c", ffprobe="ffprobe", vision=False)

    def test_low_duration_with_incomplete_preparation_never_calls_vision(self):
        def incomplete(*args, **kwargs):
            result = self.raw(*args, **kwargs)
            result.update(ok=False, issues=[{"type": "source_frame_failed"}])
            result["shots"][0]["material_duration_confidence"] = "LOW"
            return result
        with mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=incomplete), \
                mock.patch.object(vision, "enrich_with_vision") as api, \
                self.assertRaisesRegex(ValueError, "MATERIAL_DURATION_BOUND_UNCONFIRMED"):
            material_cache.analyze_source(self.manifest, self.root, self.root / "a", ffprobe="ffprobe")
        api.assert_not_called()


    def test_explicit_empty_evidence_rejection_is_cached_but_not_matchable(self):
        response = json.loads(_first_pass())
        response["shots"][0].update(description="空厨房台面，无产品或动作", visual_tags=["厨房台面"],
                                    evidence_tags=[], action_complete=False, confidence=.95)
        with mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=self.raw), \
                mock.patch.object(vision, "_sample_frames", return_value=[{
                    "path": str(self.frame), "timestamp": 7.4, "suffix": "t1"}]), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_run_vision_with_retry", return_value=(True, json.dumps(response))) as api:
            first = material_cache.analyze_source(self.manifest, self.root, self.root / "a")
            warm = material_cache.analyze_source(self.manifest, self.root, self.root / "b")
        self.assertEqual(api.call_count, 1)
        self.assertTrue(first["material_cache"]["ready"] and warm["material_cache"]["ready"])
        for result in (first, warm):
            shot = result["shots"][0]
            self.assertEqual(shot["evidence_tags"], [])
            self.assertFalse(shot["action_complete"])
            self.assertEqual(shot["status"], "pending_analysis")
            self.assertTrue(vision._reusable_visual_observation(shot))

    def test_empty_evidence_does_not_certify_missing_or_positive_action(self):
        for action in (True, None):
            with self.subTest(action=action), mock.patch.dict(os.environ, {"JY_VISION_CACHE_DIR": str(self.root / str(action))}):
                response = json.loads(_first_pass())
                response["shots"][0].update(evidence_tags=[], action_complete=action)
                with mock.patch.object(vision, "_sample_frames", return_value=[{
                        "path": str(self.frame), "timestamp": 7.4, "suffix": "t1"}]), \
                        mock.patch.object(vision, "_orientation", return_value="portrait"), \
                        mock.patch.object(vision, "_write_sheet", return_value=True), \
                        mock.patch.object(vision, "_run_vision_with_retry", return_value=(True, json.dumps(response))):
                    result = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / str(action))
                shot = result["shots"][0]
                self.assertEqual(shot["status"], "pending_analysis")
                self.assertFalse(vision._reusable_visual_observation(shot))

    def analysis(self):
        return {"shots": [{"shot_id": SHOT_ID, "video": str(self.video), "source_start": 0,
            "source_end": 9.4, "frame_path": str(self.frame), "frame_paths": [str(self.frame)],
            "frame_exists": True, "status": "pending_analysis"}]}

    def seed_visual(self, **extra):
        row = json.loads(_first_pass())["shots"][0]
        row.update(status="ready_for_matching", analysis_confidence=.8, action_complete=True,
                   visual_observation_complete=True, **extra)
        key = vision._vision_cache_key(self.manifest, self.analysis()["shots"][0])
        cache = vision._vision_cache_path(self.root / "a")
        vision._save_vision_cache(cache, {key: row})

    def test_explicit_prior_model_reuse_keeps_provenance_and_does_not_promote_cache(self):
        with mock.patch.dict(os.environ, {"JY_VISION_TRANSPORT": "volc_glm", "JY_VISION_MODEL": "glm-5.3-flash"}):
            self.seed_visual(text_pass="not_applicable")
            old_key = vision._vision_cache_key(self.manifest, self.analysis()["shots"][0])
        env = {"JY_VISION_TRANSPORT": "qwen", "JY_QWEN_MODEL": "qwen-test",
               "JY_QWEN_BASE_URL": "https://example.test/v1", "JY_QWEN_API_KEY": "test",
               "JY_REUSE_VISION_MODEL": "glm-5.3-flash", "JY_REUSE_VISION_TRANSPORT": "volc_glm"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(vision, "_run_vision_with_retry") as api:
            qwen_key = vision._vision_cache_key(self.manifest, self.analysis()["shots"][0])
            result = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "a")
        api.assert_not_called()
        shot = result["shots"][0]
        self.assertEqual(shot["analysis_cache_key"], old_key)
        self.assertEqual(shot["analysis_cache_origin"], {"transport": "volc_glm", "model": "glm-5.3-flash"})
        self.assertEqual(result["vision_analysis"]["prior_model_cache_hits"], 1)
        self.assertNotIn(qwen_key, vision._load_vision_cache(vision._vision_cache_path(self.root / "a")))

    def test_prior_model_reuse_keeps_action_interval_gate(self):
        with mock.patch.dict(os.environ, {"JY_VISION_TRANSPORT": "volc_glm", "JY_VISION_MODEL": "glm-5.3-flash"}):
            self.seed_visual(text_pass="not_applicable", action_complete_source="evidence_interval", evidence_intervals=[])
        env = {"JY_VISION_TRANSPORT": "qwen", "JY_QWEN_MODEL": "qwen-test",
               "JY_QWEN_BASE_URL": "https://example.test/v1", "JY_QWEN_API_KEY": "test",
               "JY_REUSE_VISION_MODEL": "glm-5.3-flash", "JY_REUSE_VISION_TRANSPORT": "volc_glm"}
        with mock.patch.dict(os.environ, env), mock.patch.object(vision, "_run_vision_with_retry") as api:
            result = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "a")
        api.assert_not_called()
        self.assertFalse(result["shots"][0]["action_complete"])
        self.assertEqual(result["shots"][0]["status"], "pending_analysis")

    def test_prior_model_does_not_reuse_unverified_text_or_changed_product(self):
        with mock.patch.dict(os.environ, {"JY_VISION_TRANSPORT": "volc_glm", "JY_VISION_MODEL": "glm-5.3-flash"}):
            self.seed_visual()
        env = {"JY_VISION_TRANSPORT": "qwen", "JY_QWEN_MODEL": "qwen-test",
               "JY_QWEN_BASE_URL": "https://example.test/v1", "JY_QWEN_API_KEY": "test",
               "JY_REUSE_VISION_MODEL": "glm-5.3-flash", "JY_REUSE_VISION_TRANSPORT": "volc_glm"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_sample_frames", return_value=[{"path": str(self.frame), "timestamp": 7.4, "suffix": "t1"}]), \
                mock.patch.object(vision, "_run_vision_with_retry", return_value=(False, "test failure")) as api:
            first = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "a")
            second = vision.enrich_with_vision({**self.manifest, "product_id": "other"}, self.analysis(), self.root / "b")
        self.assertGreaterEqual(api.call_count, 2)
        self.assertEqual(first["vision_analysis"]["prior_model_cache_hits"], 0)
        self.assertEqual(second["vision_analysis"]["prior_model_cache_hits"], 0)

    def test_old_visual_cache_without_ocr_only_reads_text_then_warm_calls_zero(self):
        self.seed_visual()
        def response(sheet, prompt, *args, **kwargs):
            self.assertTrue(sheet.name.startswith("text_"))
            return _text(["80抽"])
        with mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_sample_frames") as decode, \
                mock.patch.object(vision, "_run_vision_with_retry", side_effect=response) as api:
            first = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "a")
            second = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "b")
        self.assertEqual(api.call_count, 2)
        decode.assert_not_called()
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual(second["vision_analysis"]["text_cache_hits"], 1)

    def test_failed_ocr_keeps_visual_and_is_not_matchable(self):
        self.seed_visual(text_pass="failed")
        with mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_run_vision_with_retry", return_value=(False, "empty response")) as api:
            failed = vision.enrich_with_vision(self.manifest, self.analysis(), self.root / "a")
        self.assertEqual(api.call_count, 1)
        self.assertFalse(failed["ok"])
        self.assertTrue(vision.needs_vision(failed["shots"][0]))
        self.assertTrue(next(iter(vision._load_vision_cache(vision._vision_cache_path(self.root / "a")).values()))["action_complete"])

    def test_visual_failure_defers_text_and_preserves_successful_observation(self):
        self.seed_visual()
        analysis = self.analysis()
        second = dict(analysis["shots"][0], shot_id="second", source_start=10, source_end=19)
        analysis["shots"].append(second)
        with mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_sample_frames", return_value=[{
                    "path": str(self.frame), "timestamp": 17.4, "suffix": "t1"}]), \
                mock.patch.object(vision, "_run_vision_with_retry", return_value=(False, "empty response")) as api:
            failed = vision.enrich_with_vision(self.manifest, analysis, self.root / "a")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["text_pass"]["status"], "DEFERRED_VISUAL_ERRORS")
        self.assertEqual(failed["text_pass"]["requested"], 1)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(failed["pending_items"][-1]["type"], "VISION_CALL_FAILED")
        cached = vision._load_vision_cache(vision._vision_cache_path(self.root / "a"))
        self.assertTrue(any(row.get("action_complete") for row in cached.values()))


if __name__ == "__main__":
    unittest.main()
