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


if __name__ == "__main__":
    unittest.main()
