"""Focused tests for the reviewer's actual timeline and frame preparation."""
import json
from pathlib import Path
import tempfile
import unittest

from tools.acceptance.review_media import check_timing, _sample_indices, _sample_plan


class ReviewTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        voice = root / "voice.wav"
        voice.write_bytes(b"voice")
        binding = root / "timing.json"
        binding.write_text(json.dumps({"rows": [
            {"text": "第一句", "start_us": 0, "end_us": 2000000},
            {"text": "第二句", "start_us": 2000000, "end_us": 4000000},
        ]}, ensure_ascii=False), encoding="utf-8")
        self.plan = {
            "shots": [
                {"start_us": 0, "duration_us": 2200000},
                {"start_us": 2200000, "duration_us": 1800000},
            ],
            "subtitles": [
                {"text": "第一句", "start_us": 0, "duration_us": 2000000},
                {"text": "第二句", "start_us": 2000000, "duration_us": 2000000},
            ],
            "voice": {"file": str(voice), "start_us": 0, "duration_us": 4000000},
            "provenance": {"narration_timing": str(binding)},
        }
        self.probe = {"video_s": 4, "audio_s": 4, "audio_present": True}
        self.receipt = {"audio_segments": [{"source": str(voice),
                         "source_start_us": 0, "source_duration_us": 4000000,
                         "target_start_us": 0, "target_duration_us": 4000000}]}

    def test_cross_sentence_cut_does_not_block(self):
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(result["voice_verified"])
        self.assertEqual(result["sentences"][1]["shot_indices"], [1, 2])

    def test_small_gap_is_tolerated_and_large_gap_is_reported(self):
        self.plan["shots"][1]["start_us"] = 2350000
        self.plan["shots"][1]["duration_us"] = 1650000
        self.assertEqual(check_timing(self.plan, self.probe, self.receipt)["status"], "PASS")
        self.plan["shots"][1]["start_us"] = 2500000
        self.plan["shots"][1]["duration_us"] = 1500000
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("NARRATION_PICTURE_GAP", [i["code"] for i in result["issues"]])

    def test_shifted_render_audio_is_flagged(self):
        self.receipt["audio_segments"][0]["target_start_us"] = 400000
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("VOICE_PLACEMENT_MISMATCH", [i["code"] for i in result["issues"]])

    def test_trimmed_source_voice_is_flagged(self):
        self.receipt["audio_segments"][0]["source_start_us"] = 500000
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("VOICE_PLACEMENT_MISMATCH", [i["code"] for i in result["issues"]])

    def test_unverified_binding_or_render_cannot_pass(self):
        result = check_timing(self.plan, self.probe)
        self.assertEqual(result["status"], "UNCERTIFIED")
        self.assertIn("VOICE_RENDER_UNVERIFIED", [i["code"] for i in result["issues"]])
        self.plan["provenance"]["narration_timing"] = ""
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "UNCERTIFIED")
        self.assertFalse(result["voice_verified"])

    def test_binding_for_different_sentence_cannot_pass(self):
        binding = Path(self.plan["provenance"]["narration_timing"])
        data = json.loads(binding.read_text(encoding="utf-8"))
        data["rows"][0]["text"] = "完全不同"
        binding.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        result = check_timing(self.plan, self.probe, self.receipt)
        self.assertEqual(result["status"], "UNCERTIFIED")
        self.assertIn("NARRATION_TEXT_MISMATCH", [i["code"] for i in result["issues"]])

    def test_audio_missing_and_unknown_duration_are_distinct(self):
        missing = check_timing(self.plan, {"video_s": 4, "audio_s": None}, self.receipt)
        self.assertEqual(missing["status"], "FAIL")
        unknown = check_timing(self.plan, {"video_s": 4, "audio_s": None,
                                          "audio_present": True}, self.receipt)
        self.assertEqual(unknown["status"], "UNCERTIFIED")

    def test_narration_outlasting_picture_is_flagged(self):
        result = check_timing(self.plan, {"video_s": 3, "audio_s": 4}, self.receipt)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("NARRATION_OUTLASTS_VIDEO", [i["code"] for i in result["issues"]])


class SamplingTests(unittest.TestCase):
    def test_cut_has_samples_both_sides_and_last_frame(self):
        indices, limited = _sample_indices(4.0, [{"start_s": 0, "end_s": 2.2},
                                                  {"start_s": 2.2, "end_s": 4}])
        self.assertFalse(limited)
        self.assertIn(65, indices)
        self.assertIn(67, indices)
        self.assertEqual(indices[-1], 119)

    def test_focus_includes_more_frames_with_bounded_output(self):
        full, _ = _sample_indices(4.0, [])
        focused, limited = _sample_indices(4.0, [], (1, 2))
        self.assertFalse(limited)
        self.assertGreater(len(focused), len([i for i in full if 30 <= i <= 60]))
        long, limited, density_limited = _sample_plan(180.0, [])
        self.assertFalse(limited)
        self.assertTrue(density_limited)
        self.assertLessEqual(len(long), 240)

    def test_long_video_keeps_each_cut_and_shot_before_optional_frames(self):
        cuts = [{"start_s": i, "end_s": i + 1} for i in range(60)]
        indices, limited, density_limited = _sample_plan(60, cuts)
        self.assertFalse(limited)
        self.assertLessEqual(len(indices), 240)
        for i in range(1, 60):
            self.assertIn(i * 30 - 1, indices)
            self.assertIn(i * 30 + 1, indices)
        for i in range(60):
            self.assertIn(i * 30 + 15, indices)

    def test_inadequate_budget_is_reported(self):
        cuts = [{"start_s": i, "end_s": i + 1} for i in range(100)]
        indices, limited, density_limited = _sample_plan(100, cuts)
        self.assertTrue(limited)
        self.assertTrue(density_limited)
        self.assertEqual(len(indices), 240)

    def test_focus_outside_video_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "FOCUS_INVALID"):
            _sample_indices(4.0, [], (3.5, 5))


if __name__ == "__main__":
    unittest.main()
