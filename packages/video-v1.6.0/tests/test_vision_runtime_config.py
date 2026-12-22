from pathlib import Path
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))
from orchestrator.runtime import task_log, vision_config
from orchestrator.application import cli
from orchestrator.quality import diagnostics
import batch_worker as worker


class VisionRuntimeConfigTests(unittest.TestCase):
    def test_old_generation_commands_fail_before_reading_input_or_synthesizing_audio(self):
        with patch.object(cli, "_pre_synthesize_narration") as speech, \
             patch.object(cli, "_read") as read_input, contextlib.redirect_stderr(io.StringIO()):
            for command in ("build", "match-shots", "recover", "calibrate-capacity", "--input"):
                with self.subTest(command=command), self.assertRaises(SystemExit) as exit_code:
                    cli.main([command, "missing.json"])
                self.assertEqual(exit_code.exception.code, 2)
        read_input.assert_not_called()
        speech.assert_not_called()

    def test_invalid_provider_does_not_prevent_readonly_draft_diagnosis(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"JY_VISION_TRANSPORT": "removed-provider"}), \
             patch.object(diagnostics, "diagnose_timeline", return_value={"status": "DIAGNOSIS_OK"}) as diagnosis, \
             contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            code = cli.main(["diagnose-timeline", "--draft", str(root), "--report-dir", str(root / "report")])
            self.assertEqual(code, 0)
            diagnosis.assert_called_once()
            saved = json.loads((root / "report/timeline_diagnosis.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "DIAGNOSIS_OK")

    def test_default_and_qwen_identity_ignore_obsolete_profile(self):
        for transport, model in (("volc", "glm-5.3-flash"), ("qwen_compatible", "test-qwen")):
            with self.subTest(transport=transport), patch.dict(os.environ, {
                "JY_VISION_TRANSPORT": transport, "JY_VISION_MODEL": "",
                "JY_QWEN_MODEL": "test-qwen", "JY_VISION_PROFILE": "obsolete",
            }):
                self.assertEqual(task_log.runtime_facts()["vision_model"], model)
                self.assertEqual(worker._runtime_facts()["vision_model"], model)
                self.assertNotIn("vision_profile", worker._runtime_facts())

    def test_invalid_transport_remains_diagnosable_and_queue_is_blocked(self):
        with patch.dict(os.environ, {"JY_VISION_TRANSPORT": "removed-provider"}):
            with self.assertRaisesRegex(ValueError, "UNSUPPORTED_VISION_TRANSPORT"):
                vision_config.transport()
            for facts in (task_log.runtime_facts(), worker._runtime_facts()):
                self.assertIn("UNSUPPORTED_VISION_TRANSPORT", facts["vision_configuration_error"])
            with tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                skill = base / "skill"
                skill.mkdir()
                (skill / "VERSION").write_text("test\n", encoding="utf-8")
                sources = base / "sources"
                sources.mkdir()
                (sources / "fixture.mp4").write_bytes(b"fixture")
                with patch.object(worker, "SKILL", skill), patch.object(worker, "DRAFTS", base / "drafts"), \
                     patch.object(worker, "require_ship_dependencies"), patch.object(worker, "_pipeline_version", return_value="test"):
                    result = worker._queue_preflight({"record_id": "r1", "script": "test", "material_dir": str(sources)})
                self.assertFalse(result["ok"])
                self.assertTrue(any("UNSUPPORTED_VISION_TRANSPORT" in issue for issue in result["issues"]))


if __name__ == "__main__":
    unittest.main()
