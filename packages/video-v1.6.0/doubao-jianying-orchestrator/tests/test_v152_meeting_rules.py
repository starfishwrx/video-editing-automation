from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import rulepack, voice_tts
from orchestrator.timing_contract import US


class RulepackTests(unittest.TestCase):
    def test_detect_category(self):
        self.assertEqual(rulepack.detect_category({"product": "萌睡裤安睡裤"})[0], "weipin")
        self.assertEqual(rulepack.detect_category({"draft_name": "纯水湿厕纸-rev-1"})[0], "zhipin")
        self.assertEqual(rulepack.detect_category({"product": "湿厕纸", "category": "卫品"})[0],
                         "weipin")
        self.assertEqual(rulepack.detect_category({"product": "保温杯"})[0], "general")
        self.assertEqual(rulepack.detect_category(
            {"material_sources": [r"D:\素材\日用卫生巾\a.mp4"]})[0], "weipin")

    def test_detect_category_from_script(self):
        self.assertEqual(rulepack.detect_category(
            {"product": "优雅", "segments": [{"text": "现在谁来大姨妈还在囤卫生巾啊"}]}),
            ("weipin", "full_script:卫生巾"))
        self.assertEqual(rulepack.detect_category(
            {"product": "优雅", "full_script": "卫生巾和纸巾一起囤"})[0], "general")
        self.assertEqual(rulepack.detect_category({"product": "优雅"})[0], "general")

    def test_voice_defaults_and_explicit_editing_choices(self):
        for product, tempo in (("夜用卫生巾", 1.2), ("湿厕纸", 1.3), ("未知商品", None)):
            with self.subTest(product=product):
                out = rulepack.apply_manifest_defaults({"product": product})
                self.assertEqual(out["tail_pad_s"], 0.0)
                self.assertEqual(out["rulepack"]["voice_max_gap_frames"], 1)
                if tempo is not None:
                    self.assertEqual(out["voice_tempo"], tempo)
        choices = {"voice_tempo": 1.1, "auto_transition": True, "tail_pad_s": 0.1}
        out = rulepack.apply_manifest_defaults({"product": "夜用卫生巾", "voice": "紫薇1.2倍速", **choices})
        for key, value in choices.items():
            self.assertEqual(out[key], value)


class VoicePostTests(unittest.TestCase):
    def test_postprocess_trims_and_speeds_up(self):
        ffmpeg, ffprobe = voice_tts.find_ffmpeg()[:2]
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe not available")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tts_test.ogg"
            subprocess.run([str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.3",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2:sample_rate=48000",
                            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.3",
                            "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
                            "-map", "[a]", "-c:a", "opus", "-strict", "-2", "-b:a", "64k", str(src)],
                           check=True, capture_output=True)
            out = Path(voice_tts.postprocess_voice(src, tempo=1.2))
            self.assertNotEqual(out, src)
            duration = voice_tts._probe_seconds(out)
            self.assertLess(duration, 1.2)
            self.assertGreater(duration, 0.9)
            self.assertEqual(voice_tts.postprocess_voice(src, tempo=1.2), str(out))
            self.assertEqual(voice_tts.postprocess_voice(src, tempo=1.0, edge_trim=False), str(src))


class PostDraftQcMappingTests(unittest.TestCase):
    def _run(self, claims, physical, *, verdict="DIRECT"):
        from orchestrator import draft_visual_qc as qc, vision_analyzer
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            draft, report = td / "draft", td / "report"
            draft.mkdir()
            report.mkdir()
            materials, segments, cursor = [], [], 0
            for i, material in enumerate(physical):
                media = td / f"{material}.mp4"
                media.touch()
                if material not in [m["id"] for m in materials]:
                    materials.append({"id": material, "path": str(media)})
                segments.append({"material_id": material,
                                 "source_timerange": {"start": i * US, "duration": US},
                                 "target_timerange": {"start": cursor, "duration": US}})
                cursor += US
            (draft / "draft_info.json").write_text(json.dumps({
                "duration": cursor, "materials": {"videos": materials},
                "tracks": [{"name": "video", "segments": segments}]}), encoding="utf-8")
            (report / "shot_match_report.json").write_text(
                json.dumps({"delivery_mode": "formal", "segments": claims}, ensure_ascii=False), encoding="utf-8")
            prompts = []

            def model(*args, **_kw):
                prompts.append(args[2])
                count = args[2].count("- S")
                return True, json.dumps({"response_version": qc.RESPONSE_VERSION, "segments": [
                    {"index": i + 1, "match_level": verdict, "visual_ok": True, "confidence": 1.0,
                     "observed": "合成测试帧中的完整动作", "reason": "合成观察与测试句匹配"}
                    for i in range(count)], "overall": "PASS"})

            argv = ["qc", "--draft", str(draft), "--report-dir", str(report),
                    "--output", str(td / "qc.json")]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(qc, "_ffmpeg", return_value="fake"), \
                    mock.patch.object(qc, "_extract", return_value=(True, "")), \
                    mock.patch.object(vision_analyzer, "_write_sheet", return_value=True), \
                    mock.patch.object(qc, "_call_qc_model", side_effect=model):
                qc.main()
            return json.loads((td / "qc.json").read_text(encoding="utf-8")), prompts

    SPLIT = {"text": "吸水实验，倒下去瞬吸", "temporary_shot_id": "absorb", "multi_shot": True,
             "span_parts": [{"shot_id": "absorb#pour"}, {"shot_id": "absorb#absorb"},
                            {"shot_id": "absorb#wipe"}]}
    PACK = {"text": "包装设计漂亮", "temporary_shot_id": "pack"}

    def test_split_action_maps_every_part(self):
        data, prompts = self._run([self.SPLIT, self.PACK], ["A", "A", "A", "B"])
        self.assertEqual(data["status"], "PASS", data["issues"])
        self.assertEqual(data["segment_map"], [{"claim_index": 1, "draft_segments": [1, 2, 3]},
                                               {"claim_index": 2, "draft_segments": [4]}])
        self.assertIn("parts=3", prompts[0])
        self.assertEqual(data["checks"][1]["count"], 6)

    def test_missing_part_is_still_a_count_mismatch(self):
        data, _ = self._run([self.SPLIT, self.PACK], ["A", "A", "B"])
        self.assertEqual(data["status"], "FAIL")
        self.assertTrue(any(i.startswith("SEGMENT_COUNT_MISMATCH") for i in data["issues"]))
        self.assertEqual(data["segment_map"], [])

    def test_unmet_scene_rule_blocks_shipping(self):
        unmet = {**self.PACK, "text": "吸水实验，倒下去瞬吸",
                 "scene_rule": {"id": "absorb_test", "status": "unmet",
                                "reason": "SCENE_ACTION_TOO_LONG"}}
        data, _ = self._run([unmet], ["A"])
        self.assertNotEqual(data["release_eligibility"], "SHIP_ALLOWED")
        self.assertIn("SCENE_RULE_UNMET:S01:absorb_test:SCENE_ACTION_TOO_LONG",
                      data["preview_only_reasons"])
        unverified = {**unmet, "scene_rule": {**unmet["scene_rule"], "reason": "SCENE_PHASE_UNVERIFIED"}}
        data, _ = self._run([unverified], ["A"])
        self.assertEqual(data["status"], "UNCERTIFIED")
        partial = {**unmet, "scene_rule": {**unmet["scene_rule"], "status": "partial",
                                           "reason": "SCENE_PHASE_MISSING:wipe"}}
        data, _ = self._run([partial], ["A"])
        self.assertEqual(data["status"], "UNCERTIFIED")
        self.assertIn("SCENE_RULE_UNMET:S01:absorb_test:SCENE_PHASE_MISSING:wipe", data["warnings"])


if __name__ == "__main__":
    unittest.main()
