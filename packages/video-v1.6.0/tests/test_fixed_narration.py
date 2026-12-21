import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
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
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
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

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe needed to verify real audio")
    def test_direct_build_rejects_bad_audio_before_voice_or_selection(self):
        bad = self.root / "corrupt.wav"
        bad.write_bytes(b"not an audio file")
        manifest = {"task_id": "fixture", "mode": "standard", "full_script": "一句。",
                    "temporary_material_analysis": True,
                    "segments": [{"text": "一句。", "audio": "corrupt.wav"}]}
        source = self.root / "manifest.json"
        source.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        args = SimpleNamespace(input=str(source), report_dir=str(self.root / "report"),
                               delivery_mode="preview", trigger_phrase="", strict_script=False)
        with patch.object(cli, "environment_report", return_value={"ready": True, "ffprobe": shutil.which("ffprobe")}), \
             patch.object(cli, "_production_environment_report", return_value={"ready": True}), \
             patch.object(cli, "_vision_configuration_gate", return_value=None), \
             patch.object(cli, "_lock_voice_once", side_effect=AssertionError("voice started")), \
             patch.object(cli, "_temporary_match", side_effect=AssertionError("selection started")), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.cmd_build(args)
        self.assertEqual(code, 1)
        self.assertIn("FIXED_NARRATION_AUDIO_INVALID:S1", output.getvalue())

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe needed to verify real audio")
    def test_direct_build_blocks_changed_or_unbound_audio_before_engine(self):
        for failure in ("changed", "unbound"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                audio = root / "audio.wav"
                shutil.copyfile(self.audio, audio)
                manifest = {"task_id": "fixture", "mode": "standard", "full_script": "一句。",
                            "temporary_material_analysis": True,
                            "segments": [{"text": "一句。", "audio": str(audio), "audio_mode": "file"}]}
                source = root / "manifest.json"
                source.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                args = SimpleNamespace(input=str(source), report_dir=str(root / "report"),
                                       delivery_mode="preview", trigger_phrase="", strict_script=False)

                def matching(current, *_args, **_kwargs):
                    if failure == "changed":
                        data = bytearray(audio.read_bytes())
                        data[-1] ^= 1
                        before = audio.stat()
                        audio.write_bytes(data)
                        import os
                        os.utime(audio, ns=(before.st_atime_ns, before.st_mtime_ns))
                        return current, None
                    return {**current, "segments": [{"text": "一句。", "video": "fixture.mp4"}]}, None

                cli._PROBE_CACHE.clear()
                with patch.object(cli, "environment_report", return_value={"ready": True, "ffprobe": shutil.which("ffprobe")}), \
                     patch.object(cli, "_production_environment_report", return_value={"ready": True}), \
                     patch.object(cli, "_vision_configuration_gate", return_value=None), \
                     patch.object(cli, "_lock_voice_once", return_value=(None, None)), \
                     patch.object(cli, "_temporary_match", side_effect=matching), \
                     patch.object(cli, "OrchestrationEngine") as engine, \
                     patch.object(cli.voice_tts, "generate_batch") as tts, \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    code = cli.cmd_build(args)
                self.assertEqual(code, 1)
                self.assertIn("SELECTION_AUDIO_CHANGED" if failure == "changed" else
                              "FIXED_NARRATION_BINDING_CHANGED:S1", output.getvalue())
                engine.assert_not_called()
                tts.assert_not_called()
        cli._PROBE_CACHE.clear()

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe needed to verify real audio")
    def test_engine_cannot_publish_success_if_fixed_audio_changes_during_build(self):
        import os
        for changed in ("narration", "bgm"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                audio, bgm = root / "audio.wav", root / "bgm.wav"
                shutil.copyfile(self.audio, audio)
                shutil.copyfile(self.audio, bgm)
                manifest = {"task_id": "fixture", "mode": "standard", "full_script": "一句。",
                            "temporary_material_analysis": True, "bgm": {"path": str(bgm)},
                            "segments": [{"text": "一句。", "audio": str(audio), "audio_mode": "file"}]}
                source = root / "manifest.json"
                source.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                args = SimpleNamespace(input=str(source), report_dir=str(root / "report"),
                                       delivery_mode="preview", trigger_phrase="", strict_script=False)

                def build():
                    target = audio if changed == "narration" else bgm
                    before = target.stat()
                    data = bytearray(target.read_bytes())
                    data[-1] ^= 1
                    target.write_bytes(data)
                    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                    return {"status": "SUCCESS", "draft_path": str(root / "draft")}

                cli._PROBE_CACHE.clear()
                with patch.object(cli, "environment_report", return_value={"ready": True, "ffprobe": shutil.which("ffprobe")}), \
                     patch.object(cli, "_production_environment_report", return_value={"ready": True}), \
                     patch.object(cli, "_vision_configuration_gate", return_value=None), \
                     patch.object(cli, "_lock_voice_once", return_value=(None, None)), \
                     patch.object(cli, "_temporary_match", side_effect=lambda current, *_a, **_k: (current, None)), \
                     patch.object(cli, "OrchestrationEngine", return_value=SimpleNamespace(run=build)) as engine, \
                     patch.object(cli.voice_tts, "generate_batch") as tts, \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    code = cli.cmd_build(args)
                self.assertEqual(code, 1)
                self.assertIn("FIXED_NARRATION_CHANGED_DURING_BUILD" if changed == "narration" else
                              "BGM_CHANGED_DURING_BUILD", output.getvalue())
                self.assertEqual(json.loads(output.getvalue())["draft_path"], str(root / "draft"))
                engine.assert_called_once()
                tts.assert_not_called()
        cli._PROBE_CACHE.clear()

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
