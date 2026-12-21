import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))
from tools.workflow import selection_recovery
from orchestrator.runtime.file_safety import content_identity
from orchestrator.selection import timing_contract


class WorkerSelectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.report = self.root / "report"
        self.report.mkdir()
        self.drafts = self.root / "drafts"
        self.drafts.mkdir()
        self.audio = self.root / "original.wav"
        self.audio.write_bytes(b"retained audio fixture")
        self.manifest = {"task_id": "offline", "full_script": "保持原句。", "voice": "fixed-voice",
                         "delivery_mode": "formal", "draft_name": "original", "material_sources": ["source.mp4"]}
        segment = {"text": "保持原句。"}
        key = timing_contract.sentence_key(segment, 1)
        self.timing = {"rows": [{"key": key, "text": "保持原句。", "tts_path": str(self.audio),
                               "audio_duration_us": 1_000_000, "timing_certainty": "audio", "estimated": False}]}
        frozen = {**self.manifest, "segments": [segment]}
        stat = self.audio.stat()
        self.snapshot = {"input_manifest": self.manifest, "manifest": frozen, "timing": self.timing,
            "run_id": "current-attempt", "audio_files": [{"path": str(self.audio), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}]}
        self.write("selection_resume.json", self.snapshot)
        self.write("narration_timing.json", self.timing)
        self.write("shot_candidates.json", {"shots": [{"shot_id": "retained"}]})
        self.write("last_result.json", {"status": "VISION_CALL_FAILED", "retryable": True, "resume_stage": "semantic_match"})

    def write(self, name, value):
        path = self.report / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def recover(self, manifest=None, run=None):
        return selection_recovery.recover(manifest or self.manifest, self.report,
            prefix=[sys.executable, "-m", "orchestrator.cli"], run=run or Mock(), env={},
            cwd=str(ROOT), deadline=time.time() + 60, drafts_root=self.drafts)

    def successful_cli(self, command, **kwargs):
        stage = command[-1]
        if stage == "draft_write":
            draft = self.drafts / "unique-recovery"
            draft.mkdir()
            self.write("last_result.json", {"status": "SUCCESS", "draft_path": str(draft)})
        else:
            self.write("last_result.json", {"status": "PREFLIGHT_READY" if stage == "preflight" else "SHOT_MATCH_READY"})
        return SimpleNamespace(returncode=0, stdout=json.dumps({"stage": stage}), stderr="")

    def test_same_metadata_changed_audio_cannot_resume_when_snapshot_has_hash(self):
        self.snapshot["audio_files"] = [content_identity(self.audio)]
        self.write("selection_resume.json", self.snapshot)
        before = self.audio.stat()
        contents = bytearray(self.audio.read_bytes())
        contents[0] ^= 1
        self.audio.write_bytes(contents)
        os.utime(self.audio, ns=(before.st_atime_ns, before.st_mtime_ns))
        run = Mock()
        result = self.recover(run=run)
        self.assertIn("SELECTION_RECOVERY_AUDIO_CHANGED", result["stdout"])
        run.assert_not_called()

    def test_audio_changed_during_recovered_draft_write_cannot_succeed(self):
        self.snapshot["audio_files"] = [content_identity(self.audio)]
        self.write("selection_resume.json", self.snapshot)

        def changed_during_write(command, **kwargs):
            result = self.successful_cli(command, **kwargs)
            if command[-1] == "draft_write":
                before = self.audio.stat()
                contents = bytearray(self.audio.read_bytes())
                contents[0] ^= 1
                self.audio.write_bytes(contents)
                os.utime(self.audio, ns=(before.st_atime_ns, before.st_mtime_ns))
            return result

        result = self.recover(run=Mock(side_effect=changed_during_write))
        self.assertEqual(result["rc"], 1)
        self.assertIn("SELECTION_RECOVERY_AUDIO_CHANGED", result["stdout"])

    def _attach_music(self, name):
        music = self.root / name
        music.write_bytes(b"original-music-fixture")
        self.manifest["bgm"] = {"path": str(music)}
        self.snapshot["input_manifest"] = copy.deepcopy(self.manifest)
        self.snapshot["manifest"]["bgm"] = {"path": str(music)}
        return music

    def test_fixed_bgm_must_be_frozen_and_unchanged_through_recovery(self):
        music = self._attach_music("music.wav")
        self.write("selection_resume.json", self.snapshot)
        run = Mock()
        self.assertIn("SELECTION_RECOVERY_BGM_IDENTITY_REQUIRED", self.recover(run=run)["stdout"])
        run.assert_not_called()
        self.snapshot["bgm_file"] = content_identity(music)
        self.write("selection_resume.json", self.snapshot)

        def changed_during_write(command, **kwargs):
            result = self.successful_cli(command, **kwargs)
            if command[-1] == "draft_write":
                before = music.stat()
                contents = bytearray(music.read_bytes())
                contents[0] ^= 1
                music.write_bytes(contents)
                os.utime(music, ns=(before.st_atime_ns, before.st_mtime_ns))
            return result

        result = self.recover(run=Mock(side_effect=changed_during_write))
        self.assertEqual(result["rc"], 1)
        self.assertIn("SELECTION_RECOVERY_BGM_CHANGED", result["stdout"])

    def test_audio_or_bgm_changed_during_preflight_is_not_a_retryable_preflight(self):
        for changed in ("audio", "bgm"):
            with self.subTest(changed=changed):
                music = self._attach_music(changed + "-music.wav")
                self.snapshot["audio_files"] = [content_identity(self.audio)]
                self.snapshot["bgm_file"] = content_identity(music)
                self.write("selection_resume.json", self.snapshot)

                def changed_during_preflight(command, **kwargs):
                    result = self.successful_cli(command, **kwargs)
                    target = self.audio if changed == "audio" else music
                    before = target.stat()
                    data = bytearray(target.read_bytes())
                    data[0] ^= 1
                    target.write_bytes(data)
                    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                    return result

                run = Mock(side_effect=changed_during_preflight)
                result = self.recover(run=run)
                self.assertEqual(result["rc"], 1)
                self.assertFalse(result["preflight_only"])
                self.assertFalse(json.loads(result["stdout"])["retryable"])
                run.assert_called_once()
                state = self.report / "selection_recovery_state.json"
                if state.exists():
                    state.unlink()

    def test_replan_routes_once_through_frozen_recovery(self):
        for reason in ("AI_SELECTION_RULES_CHANGED", "NARRATION_GAP_EXCEEDED"):
            with self.subTest(reason=reason):
                self.report = self.root / reason
                self.drafts = self.root / (reason + "-drafts")
                self.drafts.mkdir()
                self.write("shot_candidates.json", {"shots": [{"shot_id": "retained"}]})
                self.write("last_result.json", {"status": reason, "retryable": True, "resume_stage": "semantic_match"})
                self._check_frozen_rematch(reason)

    def _check_frozen_rematch(self, reason):
        self.write("shot_match_report.json", {"ok": True, "input_manifest": self.manifest})
        updated_timing = {**self.timing, "tts_attempted": 0}
        self.write("narration_timing.json", updated_timing)
        self.snapshot["manifest"]["usage_ledger_path"] = "obsolete/task/.cache/usage.json"
        self.write("selection_resume.json", self.snapshot)
        stages = []
        def run(command, **kwargs):
            stages.append(command[-1])
            if command[-1] == "semantic_match":
                recovered = json.loads(Path(command[command.index("--input") + 1]).read_text(encoding="utf8"))
                self.assertNotIn("usage_ledger_path", recovered)
            if len(stages) == 1:
                return SimpleNamespace(returncode=1, stderr="", stdout=json.dumps({
                    "status": reason, "resume_stage": "semantic_match"}))
            return self.successful_cli(command, **kwargs)
        result = selection_recovery.recover_draft(self.manifest, self.report, prefix=["python"],
            run=run, env={}, cwd=str(ROOT), deadline=time.time()+60, drafts_root=self.drafts)
        self.assertEqual(result["rc"], 0, result)
        self.assertEqual(stages, ["draft_write", "preflight", "semantic_match", "draft_write"])
