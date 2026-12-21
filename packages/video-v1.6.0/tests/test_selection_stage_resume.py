import copy
import argparse
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))
import batch_worker as worker
from tools.workflow import selection_recovery, scheduled
from tools.queueing import contracts
from orchestrator.application import recovery_audio
from orchestrator.selection import timing_contract


class WorkerSelectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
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

    def test_worker_handoff_preserves_bound_exclusion_warning(self):
        cached = self.root / "shared.json"
        warning = {"type": "shot_skipped_unauditable", "shot_id": "bad", "reasks": 2}
        good = {"shot_id": "good", "video": "source.mp4", "description": "No action", "visual_tags": ["paper"],
                "evidence_tags": [], "analysis_confidence": .9, "visual_observation_complete": True,
                "action_complete": False, "status": "pending_analysis"}
        bad = {"shot_id": "bad", "video": "source.mp4", "status": "pending_analysis", "excluded_from_pool": True,
               "exclusion_cache_key": "bound-input", "exclusion_reason": "VISION_UNAUDITABLE_AFTER_REASK"}
        cached.write_text(json.dumps({"shots": [good, bad], "warnings": [warning]}))
        with patch.object(selection_recovery, "pending", return_value=False), \
             patch.object(selection_recovery, "draft_pending", return_value=False), \
             patch.object(worker, "SKILL", ROOT / "doubao-jianying-orchestrator"), \
             patch.object(worker, "log"), \
             patch.object(worker.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")):
            result = worker.run_build(self.manifest, self.report, "handoff", timeout=60, reuse_analysis=str(cached))
        supplied = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))["shot_analysis"]
        self.assertEqual(supplied["warnings"], [warning])
        self.assertEqual(supplied["shots"][1], bad)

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

    def test_qc_refill_freezes_original_sentences_and_audio(self):
        from orchestrator.runtime.file_safety import content_identity
        self.snapshot['audio_files'] = [content_identity(self.audio)]
        self.write('selection_resume.json', self.snapshot)
        request = {**self.manifest, 'ai_refill_indices': [1], 'qc_rejected_shots': {}}
        result = selection_recovery.freeze_refill_input(request, self.report)
        self.assertEqual(result['segments'][0]['text'], '保持原句。')
        self.assertEqual(result['segments'][0]['audio'], str(self.audio))
        self.assertEqual(result['segments'][0]['audio_duration_us'], 1_000_000)
        self.assertEqual(result['ai_refill_indices'], [1])
        self.assertEqual(result['retained_tts_audio'], [str(self.audio)])
        self.audio.write_bytes(b'changed audio')
        with self.assertRaisesRegex(ValueError, 'REFILL_FROZEN_AUDIO_CHANGED'):
            selection_recovery.freeze_refill_input(request, self.report)

    def test_explicit_force_build_refill_reuses_frozen_audio_and_feedback(self):
        from orchestrator.runtime.file_safety import content_identity
        self.snapshot['audio_files'] = [content_identity(self.audio)]
        self.snapshot['manifest']['force_overwrite'] = True
        self.snapshot['manifest']['_selection_attempt'] = 'old-run'
        self.write('selection_resume.json', self.snapshot)
        self.write('selection_recovery_state.json', {'status': 'SUCCESS', 'source_run_id': 'current-attempt'})
        feedback = {'1': {'claim': '保持原句。', 'observed': 'prior display', 'reason': 'action missing',
                          'match_level': 'ACCEPTABLE_DEGRADED', 'prior_shot_ids': ['old-shot']}}
        request = {**self.manifest, 'force_overwrite': False, '_selection_attempt': 'new-run',
                   'ai_refill_indices': [1], 'ai_refill_feedback': feedback}
        def subprocess_build(command, **kwargs):
            input_path = Path(command[command.index('--input') + 1])
            actual = json.loads(input_path.read_text(encoding='utf-8'))
            self.assertEqual(actual['draft_name'], 'new-draft')
            self.assertFalse(actual['force_overwrite'])
            self.assertEqual(actual['_selection_attempt'], 'new-run')
            self.assertEqual(actual['segments'][0]['audio'], str(self.audio))
            self.assertEqual(actual['segments'][0]['audio_duration_us'], 1_000_000)
            self.assertEqual(actual['ai_refill_feedback'], feedback)
            return SimpleNamespace(returncode=0, stdout='fixture success', stderr='')
        with patch.object(worker, 'log'), patch.object(worker.subprocess, 'run', side_effect=subprocess_build) as run:
            result = worker.run_build(request, self.report, 'new-draft', timeout=60, force_rebuild=True)
        self.assertEqual(result['rc'], 0)
        run.assert_called_once()
        self.assertTrue(list(self.report.glob('selection_recovery_state.*.json')))
        self.assertEqual(self.audio.read_bytes(), b'retained audio fixture')

    def test_existing_dispatcher_resume_build_forwards_explicit_force(self):
        from tools import batch_dispatch
        queue = self.root / 'queue.json'
        queue.write_text(json.dumps([{'record_id': 'one', 'force_rebuild': True},
                                     {'record_id': 'other'}]), encoding='utf-8')
        with patch.object(batch_dispatch, 'dispatch', return_value=[]) as dispatched, \
                patch('builtins.print'):
            code = batch_dispatch.main(['resume', '--queue', str(queue), '--work-root', str(self.root),
                                        '--record-id', 'one', '--stage', 'build'])
        self.assertEqual(code, 0)
        self.assertEqual(dispatched.call_args.args[0], [{'record_id': 'one', 'force_rebuild': True}])
        self.assertEqual(dispatched.call_args.kwargs['resume_stage'], 'build')

    def test_default_worker_runs_recovery_stages_and_keeps_original_audio_and_timing(self):
        before = self.audio.read_bytes()
        with patch.object(worker, "DRAFTS", self.drafts), patch.object(worker, "log"), \
                patch.object(worker.subprocess, "run", side_effect=self.successful_cli) as run:
            result = worker.run_build(self.manifest, self.report, "requested-name", timeout=60)
        self.assertEqual(result["rc"], 0, result)
        self.assertEqual(result["draft_name"], "unique-recovery")
        self.assertEqual([c.args[0][-1] for c in run.call_args_list], ["preflight", "semantic_match", "draft_write"])
        self.assertTrue(all("build" not in c.args[0] for c in run.call_args_list))
        self.assertEqual(self.audio.read_bytes(), before)
        self.assertEqual(json.loads((self.report / "narration_timing.json").read_text(encoding="utf-8")), self.timing)
        frozen = json.loads((self.report / "selection_recovery_input.json").read_text(encoding="utf-8"))
        self.assertEqual(frozen["parent_run_id"], "current-attempt")
        bound = recovery_audio.bind(frozen)
        self.assertEqual(bound["voice"], "fixed-voice")
        self.assertEqual(bound["segments"][0]["audio"], str(self.audio.resolve()))
        self.assertEqual(bound["segments"][0]["audio_duration_us"], 1_000_000)
        self.assertEqual(bound["segments"][0]["audio_mode"], "file")
        self.assertFalse(selection_recovery.pending(self.report))

    def test_failed_preflight_preserves_the_single_selection_retry(self):
        before = self.audio.read_bytes()
        blocked = Mock(return_value=SimpleNamespace(returncode=1, stdout='missing font', stderr=''))
        first = self.recover(run=blocked)
        self.assertFalse(first['stage_retry_exhausted'])
        self.assertIn('SELECTION_RECOVERY_PREFLIGHT_FAILED', first['stdout'])
        self.assertEqual(json.loads((self.report / 'selection_recovery_state.json').read_text())['attempts'], 0)
        self.assertEqual(self.audio.read_bytes(), before)
        retry = Mock(side_effect=self.successful_cli)
        second = self.recover(run=retry)
        self.assertEqual(second['rc'], 0, second)
        self.assertEqual([call.args[0][-1] for call in retry.call_args_list],
                         ['preflight', 'semantic_match', 'draft_write'])
        self.assertEqual(self.audio.read_bytes(), before)

    def test_second_explicit_preflight_failure_preserves_budget_but_unknown_failure_does_not(self):
        def failed_inside_semantic(command, **kwargs):
            if command[-1] == 'preflight':
                return SimpleNamespace(returncode=0, stdout='{}', stderr='')
            return SimpleNamespace(returncode=1, stdout=json.dumps({'status': 'ENV_ERROR',
                'failure_class': 'environment', 'failed_stage': 'preflight'}), stderr='')
        result = self.recover(run=Mock(side_effect=failed_inside_semantic))
        self.assertTrue(result['preflight_only'])
        self.assertEqual(json.loads((self.report / 'selection_recovery_state.json').read_text())['attempts'], 0)

    def test_changed_audio_after_blocked_preflight_is_not_retryable(self):
        blocked = Mock(return_value=SimpleNamespace(returncode=1, stdout='missing font', stderr=''))
        self.recover(run=blocked)
        self.audio.write_bytes(b'changed audio bytes')
        result = self.recover(run=Mock())
        self.assertIn('SELECTION_RECOVERY_AUDIO_CHANGED', result['stdout'])
        self.assertFalse(result['preflight_only'])
        self.assertFalse(json.loads(result['stdout'])['retryable'])

    def test_same_metadata_changed_audio_cannot_resume_when_snapshot_has_hash(self):
        import os
        from orchestrator.runtime.file_safety import content_identity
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
        import os
        from orchestrator.runtime.file_safety import content_identity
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

    def test_fixed_bgm_must_be_frozen_and_unchanged_through_recovery(self):
        import os
        from orchestrator.runtime.file_safety import content_identity
        music = self.root / "music.wav"
        music.write_bytes(b"original-music-fixture")
        self.manifest["bgm"] = {"path": str(music)}
        self.snapshot["input_manifest"] = copy.deepcopy(self.manifest)
        self.snapshot["manifest"]["bgm"] = {"path": str(music)}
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
        import os
        from orchestrator.runtime.file_safety import content_identity
        for changed in ("audio", "bgm"):
            with self.subTest(changed=changed):
                music = self.root / (changed + "-music.wav")
                music.write_bytes(b"original-music-fixture")
                self.manifest["bgm"] = {"path": str(music)}
                self.snapshot["input_manifest"] = copy.deepcopy(self.manifest)
                self.snapshot["manifest"]["bgm"] = {"path": str(music)}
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

    def test_bgm_changed_when_preflight_child_fails_is_not_retryable(self):
        from orchestrator.runtime.file_safety import content_identity
        music = self.root / "music-preflight-failure.wav"
        music.write_bytes(b"original-music-fixture")
        self.manifest["bgm"] = {"path": str(music)}
        self.snapshot["input_manifest"] = copy.deepcopy(self.manifest)
        self.snapshot["manifest"]["bgm"] = {"path": str(music)}
        self.snapshot["bgm_file"] = content_identity(music)
        self.write("selection_resume.json", self.snapshot)

        def failed_preflight(command, **kwargs):
            music.write_bytes(b"changed-music-fixture!")
            return SimpleNamespace(returncode=1, stdout="preflight failed", stderr="")

        result = self.recover(run=Mock(side_effect=failed_preflight))
        self.assertIn("SELECTION_RECOVERY_BGM_CHANGED", result["stdout"])
        self.assertFalse(result["preflight_only"])
        self.assertFalse(json.loads(result["stdout"])["retryable"])

    def test_bgm_changed_during_preflight_timeout_is_not_retryable(self):
        from orchestrator.runtime.file_safety import content_identity
        music = self.root / "music-preflight-timeout.wav"
        music.write_bytes(b"original-music-fixture")
        self.manifest["bgm"] = {"path": str(music)}
        self.snapshot["input_manifest"] = copy.deepcopy(self.manifest)
        self.snapshot["manifest"]["bgm"] = {"path": str(music)}
        self.snapshot["bgm_file"] = content_identity(music)
        self.write("selection_resume.json", self.snapshot)

        def timeout(command, **kwargs):
            music.write_bytes(b"changed-music-fixture!")
            raise subprocess.TimeoutExpired(command, 1)

        result = self.recover(run=Mock(side_effect=timeout))
        self.assertIn("SELECTION_RECOVERY_BGM_CHANGED", result["stdout"])
        self.assertFalse(result["preflight_only"])
        self.assertFalse(json.loads(result["stdout"])["retryable"])

    def test_changed_task_input_never_launches_cli_or_falls_back_to_build(self):
        run = Mock()
        for field, value in (("voice", "another-speaker"), ("full_script", "另一句"), ("material_sources", ["different.mp4"])):
            with self.subTest(field=field):
                result = self.recover({**self.manifest, field: value}, run=run)
                self.assertIn("SELECTION_RECOVERY_INPUT_CHANGED", result["stdout"])
        run.assert_not_called()

    def test_changed_audio_or_timing_is_not_regenerated_or_promoted(self):
        run = Mock()
        self.audio.write_bytes(b"changed recording")
        result = self.recover(run=run)
        self.assertIn("SELECTION_RECOVERY_AUDIO_CHANGED", result["stdout"])
        run.assert_not_called()
        self.snapshot["audio_files"][0].update(size=self.audio.stat().st_size, mtime_ns=self.audio.stat().st_mtime_ns)
        self.snapshot["timing"]["rows"][0]["timing_certainty"] = "estimated"
        self.write("selection_resume.json", self.snapshot)
        self.write("narration_timing.json", self.snapshot["timing"])
        self.assertIn("SELECTION_RECOVERY_AUDIO_REQUIRED", self.recover(run=run)["stdout"])
        frozen = {**self.snapshot["manifest"], "narration_timing_file": str(self.report / "narration_timing.json")}
        with self.assertRaisesRegex(ValueError, "TIMING_CHANGED"):
            recovery_audio.bind(frozen)
        run.assert_not_called()

    def test_interrupted_recovery_is_persisted_and_cannot_return_to_full_build(self):
        def interrupted(command, **kwargs):
            if command[-1] == "preflight":
                return self.successful_cli(command, **kwargs)
            raise subprocess.TimeoutExpired(command, 1)
        run = Mock(side_effect=interrupted)
        first = self.recover(run=run)
        self.assertTrue(first["stage_retry_exhausted"])
        self.assertTrue(selection_recovery.pending(self.report))
        with patch.object(worker, "DRAFTS", self.drafts), patch.object(worker, "log"), \
                patch.object(worker.subprocess, "run", side_effect=AssertionError("must not launch another process")):
            second = worker.run_build(self.manifest, self.report, "requested-name", timeout=60)
        self.assertIn("SELECTION_STAGE_RETRY_EXHAUSTED", second["stdout"])
        self.assertEqual(run.call_count, 2)

    def test_parent_timeout_retains_only_the_current_selection_attempt(self):
        self.write("last_result.json", {"status": "PREFLIGHT_READY"})
        self.write("shot_match_report.json", {"ok": True, "segments": ["stale success"]})
        def timed_out(command, **kwargs):
            self.snapshot["run_id"] = "new-selection-attempt"
            self.write("selection_resume.json", self.snapshot)
            self.write("ai_editor/plan.json", {"phase": "selection_edit", "attempt_run_id": "new-selection-attempt"})
            raise subprocess.TimeoutExpired(command, 1)
        with patch.object(worker, "log"), patch.object(worker.subprocess, "run", side_effect=timed_out):
            result = worker.run_build(self.manifest, self.report, "original", timeout=1)
        self.assertEqual(json.loads(result["stdout"])["resume_stage"], "semantic_match")
        self.assertFalse(json.loads((self.report / "shot_match_report.json").read_text(encoding="utf-8"))["ok"])
        archives = list((self.report / "match_history").glob("*.json"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(json.loads(archives[0].read_text(encoding="utf-8"))["segments"], ["stale success"])
        self.write("ai_editor/plan.json", {"phase": "selection_edit", "attempt_run_id": "old-attempt"})
        self.assertIsNone(selection_recovery.selection_timeout(self.report))

    def test_late_draft_timeout_retains_completed_matching_instead_of_reselecting(self):
        self.write("last_result.json", {"status": "PREFLIGHT_READY"})
        def timed_out(command, **kwargs):
            self.snapshot["run_id"] = "completed-current-attempt"
            self.write("selection_resume.json", self.snapshot)
            self.write("ai_editor/plan.json", {"ok": True, "phase": "selection_complete", "attempt_run_id": "completed-current-attempt"})
            self.write("shot_match_report.json", {"ok": True, "input_manifest": self.manifest})
            raise subprocess.TimeoutExpired(command, 1)
        with patch.object(worker, "log"), patch.object(worker.subprocess, "run", side_effect=timed_out):
            result = worker.run_build(self.manifest, self.report, "original", timeout=1)
        self.assertEqual(json.loads(result["stdout"])["resume_stage"], "draft_write")
        self.assertTrue(json.loads(result["stdout"])["retryable"])
        self.assertTrue(json.loads((self.report / "shot_match_report.json").read_text(encoding="utf-8"))["ok"])

    def test_interrupted_gap_recovery_never_starts_full_build_with_missing_freeze(self):
        self.write("last_result.json", {"status": "NARRATION_GAP_EXCEEDED", "retryable": False,
                   "recovery_stage": "draft_write", "resume_stage": "semantic_match"})
        (self.report / "selection_resume.json").unlink()
        with patch.object(worker, "log"), patch.object(worker.subprocess, "run") as child:
            for _ in range(2):
                result = worker.run_build(self.manifest, self.report, "original", timeout=30)
                self.assertNotEqual(result["rc"], 0)
                self.assertTrue(result["stage_retry_exhausted"])
        child.assert_not_called()

    def test_missing_last_result_resumes_only_with_verified_frozen_inputs(self):
        self.write("last_result.json", {})
        self.assertTrue(selection_recovery.pending(self.report))
        (self.report / "last_result.json").unlink()
        self.assertTrue(selection_recovery.pending(self.report))
        self.audio.write_bytes(b"changed")
        with patch.object(worker, "log"), patch.object(worker.subprocess, "run") as child:
            self.assertNotEqual(worker.run_build(self.manifest, self.report, "original", timeout=30)["rc"], 0)
            child.assert_not_called()

    def test_policy_change_routes_once_through_frozen_recovery(self):
        self._check_frozen_rematch("AI_SELECTION_RULES_CHANGED")

    def test_legacy_narration_gap_routes_once_through_frozen_audio_recovery(self):
        self._check_frozen_rematch("NARRATION_GAP_EXCEEDED")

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

    def test_draft_timeout_recovery_uses_only_matched_draft_write(self):
        self.write('last_result.json', {'retryable': True, 'resume_stage': 'draft_write'})
        self.write('shot_match_report.json', {'ok': True, 'input_manifest': self.manifest})
        self.drafts.mkdir(exist_ok=True)
        draft = self.drafts / 'recovered'
        draft.mkdir()
        def completed(command, **kwargs):
            self.assertEqual(command[-2:], ['--stage', 'draft_write'])
            self.write('last_result.json', {'status': 'SUCCESS', 'draft_path': str(draft)})
            return SimpleNamespace(returncode=0, stdout='ok', stderr='')
        with patch.object(worker, 'DRAFTS', self.drafts), patch.object(worker.subprocess, 'run', side_effect=completed) as run:
            result = worker.run_build(self.manifest, self.report, 'requested-name', timeout=60)
        self.assertEqual(result['draft_name'], 'recovered')
        self.assertEqual(run.call_count, 1)

    def test_frozen_refill_timeout_reaches_cli_writer_with_current_name(self):
        from orchestrator.application import cli
        from orchestrator.runtime.file_safety import content_identity
        texts = [f'句子{i}' for i in range(1, 12)]
        self.manifest = {'task_id': 'offline', 'full_script': '，'.join(texts), 'delivery_mode': 'formal',
                         'draft_name': 'first', 'material_sources': [str(self.root / 'source.mp4')]}
        Path(self.manifest['material_sources'][0]).write_bytes(b'source')
        sentences = [{'text': text} for text in texts]
        rows, files = [], []
        for index, sentence in enumerate(sentences, 1):
            audio = self.root / f'audio{index}.wav'; audio.write_bytes(f'audio-{index}'.encode())
            files.append(content_identity(audio))
            rows.append({'key': timing_contract.sentence_key(sentence, index), 'text': sentence['text'],
                         'tts_path': str(audio), 'audio_duration_us': 1_000_000 + index,
                         'timing_certainty': 'audio', 'estimated': False})
        timing = {'rows': rows}
        self.write('narration_timing.json', timing)
        prepared = {**self.manifest, 'segments': sentences, 'narration_timing_file': str(self.report / 'narration_timing.json'),
                    'voice_tempo': 1.0, 'sentence_plan_version': 'v1'}
        self.write('selection_resume.json', {'input_manifest': self.manifest, 'manifest': prepared,
                                             'timing': timing, 'audio_files': files, 'run_id': 'original'})
        enriched = selection_recovery.freeze_refill_input({**self.manifest, 'draft_name': 'old-a2',
                                                           'ai_refill_indices': [2]}, self.report)
        segments = [{**row, 'shot_id': f'source-{i}', 'video': str(self.root / 'source.mp4')}
                    for i, row in enumerate(enriched['segments'], 1)]
        segments[1]['shot_id'] = 'replacement-B'
        matched_manifest = {**enriched, 'segments': segments}
        self.write('shot_match_report.json', {'ok': True, 'input_manifest': enriched,
                                             'manifest': matched_manifest, 'segments': segments,
                                             'delivery_mode': 'formal'})
        self.write('last_result.json', {'retryable': True, 'resume_stage': 'draft_write'})
        captured = []
        class FakeEngine:
            def __init__(inner, manifest, *args, **kwargs): captured.append(copy.deepcopy(manifest))
            def placed_cuts(inner):
                return [{"video": segments[1]["video"], "scene_source_start": 0,
                         "source_start": 3.25, "source_end": 4.75}]
            def run(inner):
                draft = self.drafts / captured[-1]['draft_name']
                draft.mkdir()
                return {'status': 'SUCCESS', 'draft_path': str(draft)}
        def run_cli(command, **kwargs):
            arg = lambda key: command[command.index(key) + 1]
            args = argparse.Namespace(input=arg('--input'), report_dir=arg('--report-dir'),
                                      stage=arg('--stage'), draft_name=arg('--draft-name'))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = cli.cmd_recover(args)
            return SimpleNamespace(returncode=code, stdout='', stderr='')
        with patch.dict("os.environ", {"JY_USAGE_LEDGER_DIR": str(self.root / "ledger")}), \
             patch.object(worker, 'DRAFTS', self.drafts), \
             patch.object(worker.subprocess, 'run', side_effect=run_cli) as child, \
             patch.object(cli, '_vision_configuration_gate', return_value=None), \
             patch.object(cli, 'OrchestrationEngine', FakeEngine), \
             patch.object(cli, '_temporary_match') as selection, \
             patch.object(cli, '_pre_synthesize_narration') as tts:
            result = worker.run_build(self.manifest, self.report, 'new-a3', timeout=60)
        self.assertEqual(result['rc'], 0, result)
        child.assert_called_once(); selection.assert_not_called(); tts.assert_not_called()
        ledger_file, = (self.root / "ledger").glob("shot_usage_*.json")
        uses, = json.loads(ledger_file.read_text("utf-8"))["shots"].values()
        self.assertEqual(uses[0]["windows"], [{"video": segments[1]["video"],
                                              "start_us": 3_250_000, "end_us": 4_750_000}])
        writer = captured[0]
        self.assertTrue(writer['draft_name'].startswith('new-a3_recovery_'))
        self.assertFalse(writer['force_overwrite'])
        self.assertFalse(writer['auto_match_shots'])
        self.assertEqual(writer['segments'][1]['shot_id'], 'replacement-B')
        self.assertEqual([r['audio'] for r in writer['segments']], [r['tts_path'] for r in rows])
        self.assertEqual([r['audio_duration_us'] for r in writer['segments']], [r['audio_duration_us'] for r in rows])
        for mutation in ('text', 'audio'):
            request = copy.deepcopy(self.manifest)
            if mutation == 'text': request['full_script'] += '变化'
            else: Path(rows[0]['tts_path']).write_bytes(b'changed audio')
            blocked = selection_recovery.recover_draft(request, self.report, prefix=['python'], run=Mock(),
                env={}, cwd=str(ROOT), deadline=time.time()+60, drafts_root=self.drafts)
            self.assertNotEqual(blocked['rc'], 0)
            self.assertIn('REFILL_', blocked['stdout'])

    def test_retry_budget_belongs_to_the_selection_generation(self):
        self.write("selection_recovery_state.json", {"attempts": 1, "source_run_id": "old-generation", "status": "RUNNING"})
        self.assertTrue(selection_recovery.pending(self.report))
        run = Mock(side_effect=self.successful_cli)
        self.assertEqual(self.recover(run=run)["rc"], 0)
        self.assertEqual(run.call_count, 3)
        self.snapshot["run_id"] = "another-explicit-build"
        self.write("selection_resume.json", self.snapshot)
        self.write("last_result.json", {"status": "VISION_CALL_FAILED", "retryable": True, "resume_stage": "semantic_match"})
        self.assertTrue(selection_recovery.pending(self.report))
        failed = Mock(return_value=SimpleNamespace(returncode=1, stdout="preflight blocked", stderr=""))
        self.assertNotEqual(self.recover(run=failed)["rc"], 0)
        failed.assert_called_once()
        state = json.loads((self.report / "selection_recovery_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["source_run_id"], "another-explicit-build")

    def test_explicit_force_build_archives_previous_recovery_state(self):
        self.write("selection_recovery_state.json", {"attempts": 1, "source_run_id": "current-attempt", "status": "RUNNING"})
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout="{}", stderr=""))
        with patch.object(worker, "log"), patch.object(worker.subprocess, "run", run):
            worker.run_build(self.manifest, self.report, "requested-name", timeout=1, force_rebuild=True)
        self.assertIn("build", run.call_args.args[0])
        self.assertFalse((self.report / "selection_recovery_state.json").exists())
        self.assertEqual(len(list(self.report.glob("selection_recovery_state.*.json"))), 1)

    def test_exhausted_recovery_is_not_scheduled_as_another_build(self):
        base = {"message": "VISION_CALL_FAILED:DEADLINE_EXCEEDED", "resume_stage": "semantic_match"}
        def receipt(failure):
            return contracts.batch_result_contract("ERROR", task_id="offline", run_id="offline",
                parent_run_id=None, pipeline_version="test", manifest_sha256="test", runtime={}, failures=[failure])
        self.assertTrue(receipt(base)["retryable"])
        stopped = receipt({**base, "stage_retry_exhausted": True})
        self.assertFalse(stopped["retryable"])
        task_dir = self.root / "record"
        task_dir.mkdir()
        (task_dir / "done.json").write_text(json.dumps({"status": "ERROR", **stopped}), encoding="utf-8")
        stage, reason = scheduled._plan({"record_id": "record", "delivery_mode": "formal"}, self.root, {})
        self.assertIsNone(stage)
        self.assertEqual(reason, "FAILED_OR_ATTEMPTED_REQUIRES_RECOVERY")
