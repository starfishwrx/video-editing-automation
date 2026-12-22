from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))

from orchestrator.application import cli, task_inputs
from orchestrator.runtime import platform_env, task_log
from tools import batch_dispatch


class FixedNarrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.audio = self.root / "first.wav"
        with wave.open(str(self.audio), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes(b"\0\0" * 24000)
        self.task = {"record_id": "fixed", "title": "draft", "script": "第一句。第二句。",
                     "material_dir": str(self.root), "delivery_mode": "preview",
                     "manifest": {"segments": [{"text": "第一句。", "audio": str(self.audio)},
                                               {"text": "第二句。", "audio": str(self.audio)}]}}

    def test_queue_segments_cannot_import_old_selection_or_alter_script(self):
        rows = task_inputs.fixed_narration_segments(self.task)
        self.assertEqual([r["audio_mode"] for r in rows], ["file", "file"])
        for rows, reason in (([{"text": "第一句。", "audio": str(self.audio), "video": "old.mp4"}],
                              "FIXED_NARRATION_FIELDS_INVALID"),
                             ([{"text": "被改写。", "audio": str(self.audio)}],
                              "FIXED_NARRATION_SCRIPT_MISMATCH"),
                             ([{"text": "第一句。第二句。", "audio": str(self.root / "missing.wav")}],
                              "FIXED_NARRATION_AUDIO_MISSING")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                task_inputs.fixed_narration_segments({**self.task, "manifest": {"segments": rows}})

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe needed to verify real audio")
    def test_readable_files_supply_actual_duration_without_tts(self):
        manifest = {"segments": task_inputs.fixed_narration_segments(self.task)}
        cli._PROBE_CACHE.clear()
        self.addCleanup(cli._PROBE_CACHE.clear)
        with patch.object(cli.voice_tts, "generate_batch", side_effect=AssertionError("unexpected TTS")):
            timing = cli._pre_synthesize_narration(manifest, self.root, None)
        self.assertEqual((timing["tts_attempted"], timing["audio_count"], timing["estimated_count"]), (0, 2, 0))
        self.assertEqual([r["audio_duration_us"] for r in timing["rows"]], [500000, 500000])

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe needed to verify real audio")
    def test_relative_audio_is_resolved_against_manifest(self):
        original = [{"text": "一句", "audio": "first.wav"}]
        normalized = task_inputs.validate_explicit_audio(original, self.root, ffprobe=shutil.which("ffprobe"))
        self.assertEqual(normalized[0]["audio"], str(self.audio))
        self.assertEqual(original[0]["audio"], "first.wav")


    def test_qc_preflight_does_not_require_original_narration_files(self):
        bad_task = {**self.task, "manifest": {"segments": [
            {"text": "第一句。第二句。", "audio": str(self.root / "missing.wav")} ]}}
        with patch.object(platform_env, "environment_report", return_value={"ready": True}), \
             patch.object(cli, "_production_environment_report", return_value={"ready": True}), \
             patch.object(task_log, "runtime_facts", return_value={}):
            build = batch_dispatch._production_preflight(bad_task)
            qc = batch_dispatch._production_preflight(bad_task, check_narration=False)
        self.assertFalse(build["ready"])
        self.assertTrue(qc["ready"])

if __name__ == "__main__":
    unittest.main()
