import json
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import batch_dispatch as dispatch
from orchestrator.runtime_policy import RuntimePolicy
from orchestrator.file_safety import file_lock


class BatchDispatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = RuntimePolicy(task_workers=1, prep_workers=2, slot_dir=str(self.root / "slots"))
        self.preflight = patch.object(dispatch, "_production_preflight", return_value={"ready": True, "runtime": {}})
        self.preflight.start()
        self.addCleanup(self.preflight.stop)

    def dispatch_orders(self, tasks, **kwargs):
        orders = []
        for task in tasks:
            script = task.get("script") or "试音"
            orders.append({**task, "material_dir": str(self.root), "category": task.get("category") or "general",
                           "voice": task.get("voice") or task.get("voice_original") or "憨熊",
                           "script": script, "catalog_draft": {"plan": [
                               {"text": script, "shots": [{"source": "demo.mp4", "start_s": 0}]}]}})
        return dispatch.dispatch(orders, **kwargs)

    def test_old_dispatch_cli_cannot_force_a_rebuild(self):
        result = subprocess.run([sys.executable, "-m", "tools.batch_dispatch", "resume",
                                 "--record-id", "one", "--stage", "build"],
                                cwd=ROOT, capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"run_grouped.ps1", result.stderr)

    def test_task_speed_cap_is_forwarded_from_top_level_and_nested_manifest(self):
        from tools.queueing.contracts import task_runtime_overrides
        self.assertEqual(task_runtime_overrides({'max_absorb_demo_speed': 1.5,
            'manifest': {'max_absorb_demo_speed': 2}})['max_absorb_demo_speed'], 1.5)
        self.assertEqual(task_runtime_overrides({'manifest': {'max_absorb_demo_speed': 2}})
                         ['max_absorb_demo_speed'], 2)
        self.assertNotIn('max_absorb_demo_speed', task_runtime_overrides({}))

    def test_new_note_input_has_versioned_numbering_and_old_retry_is_unchanged(self):
        from tools.queueing.contracts import task_shot_note_overrides
        task = {'画面备注': '第2句：展示包装'}
        self.assertEqual(task_shot_note_overrides(task, remark_field='画面备注', new_task=True),
            {'shot_notes': '第2句：展示包装', 'shot_notes_index_basis': 'original_sentence'})
        self.assertEqual(task_shot_note_overrides(task, remark_field='画面备注', new_task=False), {})
        self.assertEqual(task_shot_note_overrides({'manifest': {'自定义备注': '说明'}},
            remark_field='自定义备注', new_task=True)['shot_notes'], '说明')

    def test_task_writer_preflight_blocks_before_build(self):
        self.preflight.stop()
        from orchestrator.application import cli
        from orchestrator.runtime import platform_env, task_log
        with patch.object(platform_env, "environment_report", return_value={"ready": True}), \
             patch.object(cli, "_production_environment_report", return_value={
                 "ready": False, "reason": "HEADLESS_SUBTITLE_FONT_REQUIRED"}) as check, \
             patch.object(task_log, "runtime_facts", return_value={"pipeline_version": "test"}):
            rows = self.dispatch_orders([{"record_id": "r1", "draft_backend": "headless",
                                       "subtitle_font_path": "missing-font"}],
                work=self.root, policy=self.policy,
                runner=lambda *args: self.fail("worker must not run"))
        self.assertEqual(rows[0]["stage"], "preflight")
        self.assertIn("HEADLESS_SUBTITLE_FONT_REQUIRED", rows[0]["error"])
        self.assertEqual(check.call_args.args[1]["subtitle_font_path"], "missing-font")

    def test_qc_resume_preflights_the_frozen_task_before_the_runner(self):
        task_dir = self.root / 'qc'
        task_dir.mkdir()
        (task_dir / 'task.json').write_text(json.dumps({
            'record_id': 'qc', 'selection_mode': 'legacy'}), encoding='utf-8')
        self.preflight.stop()
        with patch.object(dispatch, '_production_preflight', return_value={
                'ready': False, 'reason': 'font missing', 'runtime': {}}) as check:
            result = self.dispatch_orders([{'record_id': 'qc', 'selection_mode': 'ai_editor', 'category': 'zhipin'}],
                work=self.root, policy=self.policy, resume_stage='qc',
                runner=lambda *args: self.fail('QC must not call the model'))
        self.assertEqual(check.call_args.args[0]['selection_mode'], 'legacy')
        self.assertEqual(result[0]['stage'], 'preflight')
        self.assertEqual(result[0]['status'], 'BLOCKED')

    def test_mixed_catalog_preflight_selects_current_review(self):
        self.preflight.stop()
        with patch.dict(dispatch.os.environ, JY_CATALOG_QC_REVIEWER="agent"), \
             patch("orchestrator.runtime.task_log.runtime_facts",
                   side_effect=lambda *_: {"vision_configuration_error": "legacy provider missing"}), \
             patch("orchestrator.runtime.platform_env.environment_report", return_value={}), \
             patch("orchestrator.application.cli._production_environment_report", return_value={"ready": True}), \
             patch("tools.workflow.catalog_intake.selected_inputs"):
            cache = {}
            for category in ("weipin", "general", "zhipin", "other", None, "weipin"):
                result = dispatch._production_preflight(
                    {"record_id": "one", "category": category, "catalog_draft": {"edl": "test"}},
                    environment_cache=cache)
                self.assertTrue(result["ready"])
                self.assertEqual(result["runtime"]["content_qc"],
                                 "lean_review" if category in ("weipin", "zhipin") else "QC_MODULE_REMOVED")

    def test_agent_preflight_does_not_require_legacy_provider(self):
        self.preflight.stop()
        with patch.dict(dispatch.os.environ, JY_CATALOG_QC_REVIEWER="agent"), \
             patch("orchestrator.runtime.task_log.runtime_facts", return_value={"vision_configuration_error": "old"}), \
             patch("orchestrator.runtime.platform_env.environment_report", return_value={}), \
             patch("orchestrator.application.cli._production_environment_report", return_value={"ready": True}) as preflight, \
             patch("tools.workflow.catalog_intake.selected_inputs") as inputs:
            result = dispatch._production_preflight({"record_id": "one", "category": "zhipin", "catalog_draft": {"edl": "test"}})
        self.assertTrue(result["ready"])
        self.assertFalse(preflight.call_args.kwargs["require_vision"])
        inputs.assert_called_once()

    def test_missing_legacy_qwen_configuration_does_not_block_new_review(self):
        self.preflight.stop()
        from orchestrator.runtime import platform_env
        env = {'JY_CATALOG_QC_REVIEWER': 'legacy', 'JY_VISION_TRANSPORT': 'qwen', 'JY_QWEN_BASE_URL': '', 'JY_QWEN_MODEL': '',
               'JY_QWEN_API_KEY': '', 'JY_VISION_TEXT_BASE_URL': '', 'JY_VISION_TEXT_MODEL': '',
               'JY_VISION_TEXT_API_KEY': ''}
        with patch.dict(dispatch.os.environ, env), \
             patch.object(platform_env, 'environment_report', return_value={'ready': True}), \
             patch('orchestrator.application.cli._production_environment_report', return_value={'ready': True}), \
             patch('tools.edit_plan.sources'):
            result = self.dispatch_orders([{'record_id': 'missing', 'category': 'zhipin'}],
                work=self.root, policy=self.policy, runner=lambda task, *args: {"status": "OK", "record_id": task["record_id"]})
        self.assertEqual(result[0]['status'], 'OK')

    def test_old_model_configuration_does_not_leak_during_new_preflight(self):
        self.preflight.stop()
        from orchestrator.runtime import platform_env
        env = {'JY_CATALOG_QC_REVIEWER': 'legacy', 'JY_VISION_TRANSPORT': 'glm', 'ARK_API_KEY': 'fixture-secret', 'JY_AI_EDITOR_QWEN': '1',
               'JY_VISION_TEXT_BASE_URL': '', 'JY_VISION_TEXT_MODEL': '', 'JY_VISION_TEXT_API_KEY': ''}
        with patch.dict(dispatch.os.environ, env), \
             patch.object(platform_env, 'environment_report', return_value={'ready': True}), \
             patch('orchestrator.application.cli._production_environment_report', return_value={'ready': True}), \
             patch('tools.edit_plan.sources'):
            result = self.dispatch_orders([{'record_id': 'missing', 'category': 'weipin'}],
                work=self.root, policy=self.policy, runner=lambda task, *args: {"status": "OK", "record_id": task["record_id"]})
        self.assertEqual(result[0]['status'], 'OK')
        self.assertNotIn('fixture-secret', json.dumps(result))

    def test_invalid_qwen_url_is_reported_without_echoing_it(self):
        from orchestrator.runtime import vision_config
        for address in ('not-a-url-secret', 'http://localhost:notaport',
                        'http://bad host', 'http://example.com:99999'):
            with self.subTest(address=address), patch.dict(dispatch.os.environ, {'JY_VISION_TRANSPORT': 'qwen',
                    'JY_QWEN_BASE_URL': address, 'JY_QWEN_MODEL': 'fixture',
                    'JY_QWEN_API_KEY': 'fixture-secret'}):
                errors = vision_config.missing_required()
            self.assertEqual(errors, ['JY_QWEN_BASE_URL_INVALID'])
            self.assertNotIn(address, str(errors))

    def test_legacy_spool_blocks_replay_and_preserves_original(self):
        spool = Path(self.policy.slot_dir) / "batch_submissions"
        spool.mkdir(parents=True)
        path = spool / "old.json"
        payload = json.dumps({"tasks": [{"record_id": "same"}], "work_root": str(self.root)})
        for data, tasks in ((payload, []), ("{not-json", []), (payload, [{"record_id": "same"}])):
            with self.subTest(data=data, tasks=tasks):
                path.write_text(data, encoding="utf-8")
                rows = self.dispatch_orders(tasks, work=self.root, policy=self.policy,
                                            runner=lambda *args: self.fail("legacy spool replayed"))
                self.assertTrue(rows)
                self.assertTrue(all(row["status"] == "BLOCKED" for row in rows))
                self.assertEqual(Path(rows[0]["submission"]), path)
                self.assertEqual(rows[0]["error"], "LEGACY_SUBMISSION_REQUIRES_RECOVERY")
                self.assertEqual(path.read_text(encoding="utf-8"), data)

    def test_qc_priority_then_fifo_and_duplicate_record_is_once(self):
        ran = []
        for rid in ("q1", "q2"):
            directory = self.root / rid
            directory.mkdir()
            (directory / "eval").mkdir()
            (directory / "eval" / "active_contract.json").write_text("{}")
            (directory / "done.json").write_text(json.dumps({"drafts": [rid], "resume_stage": "qc"}))
        def run(task, stage, env, work):
            ran.append((task["record_id"], stage))
            return {"record_id": task["record_id"]}
        tasks = [{"record_id": rid, "material_dir": "same", "category": "zhipin"} for rid in ("b1", "q1", "q2", "b2", "b1")]
        self.dispatch_orders(tasks, work=self.root, policy=self.policy,
                          runner=run)
        self.assertEqual(ran, [("q1", "qc"), ("q2", "qc"), ("b1", "build"), ("b2", "build")])

    def test_enrollment_survives_a_pre_worker_failure_and_changes_for_new_copy(self):
        task = {"record_id": "r", "script": "original", "title": "demo"}
        run = mock.Mock(return_value={"status": "OK"})
        with patch.object(dispatch, "_production_preflight", return_value={"ready": False, "runtime": {}}):
            self.dispatch_orders([task], work=self.root, policy=self.policy, runner=run)
        run.assert_not_called()
        saved = json.loads((self.root / "first_pass_cohorts" / "active.json").read_text(encoding="utf8"))["r"]["cohort"]
        self.dispatch_orders([task], work=self.root, policy=self.policy, runner=run)
        self.assertEqual(run.call_args.args[0]["_dispatch_first_pass_cohort"], saved)
        self.dispatch_orders([{**task, "script": "changed"}], work=self.root, policy=self.policy,
                          runner=run)
        self.assertNotEqual(run.call_args.args[0]["_dispatch_first_pass_cohort"], saved)

    def test_busy_supervisor_leaves_second_entry_retryable_without_persisting_config(self):
        slots = Path(self.policy.slot_dir)
        slots.mkdir(parents=True, exist_ok=True)
        with file_lock(slots / "batch_dispatch", timeout=0), \
             patch.dict(dispatch.os.environ, {"JY_SELECTION_MODE": "legacy", "ARK_API_KEY": "fixture-secret"}):
            result = self.dispatch_orders([{"record_id": "queued"}], work=self.root, policy=self.policy)
        self.assertEqual(result[0]["status"], "BLOCKED")
        self.assertEqual(result[0]["error"], "DISPATCH_SUPERVISOR_BUSY_RETRY")
        self.assertTrue(result[0]["retryable"])
        self.assertFalse((slots / "batch_submissions").exists())
        self.assertNotIn("fixture-secret", json.dumps(result))

    def test_dry_run_is_read_only_and_material_resume_does_not_build(self):
        work = self.root / "new"
        task = {"record_id": "a"}
        self.dispatch_orders([task], work=work, policy=self.policy, dry_run=True)
        self.assertFalse(work.exists())
        with self.assertRaisesRegex(ValueError, "INVALID_RESUME_STAGE"):
            self.dispatch_orders([task], work=work, policy=self.policy, resume_stage="material")

    def test_missing_or_invalid_queue_cannot_look_like_an_empty_queue(self):
        for name, contents in [('missing', None), ('invalid', '{}')]:
            path = self.root / (name + '.json')
            if contents is not None:
                path.write_text(contents, encoding='utf-8')
            proc = subprocess.run([sys.executable, '-m', 'tools.workflow.grouped',
                                   '--queue', str(path), '--work-root', str(self.root), '--dry-run'],
                                  cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)

    def test_dispatch_polls_with_timeout_and_reports_only_verified_deliveries(self):
        with patch.object(dispatch, "wait", wraps=dispatch.wait) as wait:
            rows = self.dispatch_orders([{"record_id": "timed", "material_dir": "m"}],
                                        work=self.root, policy=self.policy,
                                        runner=lambda *args: {"record_id": "timed", "formal_deliveries": 2})
        self.assertTrue(any((call.kwargs.get("timeout") or 0) > 0 for call in wait.call_args_list))
        task, = rows
        self.assertEqual(task["material_wait_s"], 0)
        self.assertEqual(task["stage"], "build")
        self.assertGreaterEqual(task["elapsed_s"], 0)
        self.assertAlmostEqual(task["queue_wait_s"],
                               task["material_wait_s"] + task["worker_queue_wait_s"])
        self.assertEqual(task["verified_draft_deliveries"], 2)
        self.assertIsNone(task["final_mp4_deliveries"])
        self.assertEqual(task["queue_wait_origin"], "supervisor_admission")

    def test_ok_or_preview_flags_without_certified_delivery_never_count(self):
        for status in ("OK", "PREVIEW_READY", "ERROR"):
            self.assertEqual(dispatch.formal_delivery_count({"status": status, "drafts": ["x"]}), 0)
        self.assertEqual(dispatch.formal_delivery_count({"status": "OK", "distribution_status": "SHIPPED_VERIFIED",
            "drafts": ["x"], "qc_reports": [{"draft": "x", "status": "UNCERTIFIED_TIMEOUT"}],
            "distribution_receipts": [{"draft_name": "x", "status": "VERIFIED"}]}), 0)

    def test_qc_resume_preserves_frozen_task_snapshot(self):
        task_dir = self.root / 'r1'
        task_dir.mkdir()
        frozen_task = {'record_id': 'r1', 'script': 'original', 'retry_deferred': True}
        (task_dir / 'task.json').write_text(json.dumps(frozen_task), encoding='utf-8')
        def invoke(args, **kwargs):
            self.assertEqual(json.loads((task_dir / 'task.json').read_text(encoding='utf-8')), frozen_task)
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.object(dispatch.subprocess, 'run', side_effect=invoke):
            dispatch.run_task({'record_id': 'r1', 'script': 'changed'}, 'qc',
                              {'JY_TASK_DEADLINE_EPOCH': str(time.time() + 20)}, self.root)
        self.assertEqual(json.loads((task_dir / 'task.json').read_text(encoding='utf-8')), frozen_task)


    def test_unresolved_voice_does_not_start_build(self):
        result = self.dispatch_orders(
            [{"record_id": "bad-voice", "material_dir": "pool", "voice": "不存在的音色XYZ"}],
            work=self.root, policy=self.policy,
            runner=lambda task, stage, env, work: {"record_id": task["record_id"]})
        self.assertEqual(result[0]["stage"], "voice")
        self.assertEqual(result[0]["status"], "BLOCKED")
        self.assertTrue(result[0]["error"])

    def test_bad_voice_inputs_are_isolated_and_corrected_task_can_resume(self):
        invalid = [
            {"voice": "憨熊3.0"}, {"voice": "憨熊0.3"}, {"voice": "1.2倍速"},
            {"voice": "憨熊", "voice_tempo": 3.0},
            {"voice": "憨熊", "voice_tempo": "nan"},
            {"voice": "憨熊", "voice_tempo": True},
            {"voice": "憨熊", "voice_tempo_status": "invalid"},
            {"voice": "", "voice_original": "憨熊3.0"},
            {"voice": "", "voice_tempo": "fast"},
        ]
        tasks = [dict(case, record_id=f"bad-{i}", material_dir="same")
                 for i, case in enumerate(invalid)]
        tasks.append({"record_id": "good", "material_dir": "same", "voice": "憨熊1.2"})
        ran = []
        def run(task, *args):
            ran.append(task["record_id"])
            return {"record_id": task["record_id"], "status": "OK"}
        rows = self.dispatch_orders(tasks, work=self.root, policy=self.policy,
                                 runner=run)
        self.assertEqual(ran, ["good"])
        blocked = [row for row in rows if row.get("status") == "BLOCKED"]
        self.assertEqual(len(blocked), len(invalid))
        self.assertTrue(all(row["stage"] == "voice" and row["error"] and
                            row["formal_deliveries"] == 0 for row in blocked))
        runs = [json.loads(path.read_text(encoding="utf-8")) for path in
                (self.root / "dispatch_runs").glob("*.json")]
        self.assertEqual(len(runs), 1)
        self.assertIsNotNone(runs[0]["finished_at"])
        self.assertEqual(runs[0]["results"], rows)
        progress = [json.loads(line) for line in
                    (self.root / "batch_dispatch_progress.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(progress), len(rows))
        fixed = dict(tasks[0], voice="憨熊0.5")
        recovered = self.dispatch_orders([fixed], work=self.root, policy=self.policy,
                                      resume_stage="build", runner=run)
        self.assertEqual(recovered[-1]["status"], "OK")
        self.assertEqual(ran, ["good", "bad-0"])

    def test_voice_admission_matches_worker_normalization_and_tempo_boundaries(self):
        valid = [
            {"voice": "憨熊0.5"}, {"voice": "憨熊2.0"},
            {"voice": "憨熊1.2", "voice_tempo": 1.0},
            {"voice": "", "voice_original": "憨熊1.2"},
            {"voice": "", "voice_tempo": 1.2}, {}, {"voice": "default"},
        ]
        for task in valid:
            original = dict(task)
            with self.subTest(task=task):
                self.assertIsNone(dispatch._voice_error(task))
                self.assertEqual(task, original)
        with patch.dict(dispatch.os.environ, {"JY_OPERATOR_VOICE": "憨熊3.0"}):
            self.assertIsNotNone(dispatch._voice_error({"voice": ""}))
            self.assertIsNone(dispatch._voice_error({"voice": "憨熊1.2"}))
        with patch.dict(dispatch.os.environ, {"JY_OPERATOR_VOICE": "憨熊1.2"}):
            self.assertIsNone(dispatch._voice_error({"voice": ""}))

    def test_missing_music_blocks_auto_bgm_but_local_path_and_qc_resume_continue(self):
        from orchestrator.audio import library_resources
        catalog = library_resources.CATALOGS_ROOT
        with patch.object(library_resources, "CATALOGS_ROOT", self.root / "catalogs"):
            library_resources.CATALOGS_ROOT.mkdir()
            import shutil
            for name in ("jianying_voice_catalog.csv", "tts_speakers.csv"):
                shutil.copyfile(catalog / name, library_resources.CATALOGS_ROOT / name)
            ran = []
            tasks = [{"record_id": "auto", "voice": "憨熊"},
                     {"record_id": "local", "voice": "憨熊", "bgm": "C:/fixture.wav"}]
            rows = self.dispatch_orders(tasks, work=self.root, policy=self.policy,
                runner=lambda task, *args: ran.append(task["record_id"]) or {"record_id": task["record_id"]})
            self.assertEqual(ran, ["local"])
            self.assertEqual(rows[0]["status"], "BLOCKED")
            self.assertIn("RUNTIME_CATALOG_MISSING:cloud_music_library.csv", rows[0]["error"])
        with patch.object(library_resources, "CATALOGS_ROOT", self.root / "absent"):
            rows = self.dispatch_orders([{"record_id": "qc", "voice": "憨熊3.0", "category": "zhipin"}],
                work=self.root, policy=self.policy, resume_stage="qc",
                runner=lambda task, *args: {"record_id": task["record_id"], "status": "OK"})
            self.assertEqual(rows[0]["status"], "OK")

    def test_missing_voice_catalog_blocks_even_empty_or_preset_voice_before_build(self):
        from orchestrator.audio import library_resources
        for voice in ("", "male_energetic", "真人播客女"):
            with self.subTest(voice=voice), patch.object(library_resources, "CATALOGS_ROOT", self.root / "absent"):
                rows = self.dispatch_orders([{"record_id": "missing", "voice": voice}],
                    work=self.root, policy=self.policy,
                    runner=lambda *args: self.fail("catalog failure must precede build"))
                self.assertEqual(rows[0]["status"], "BLOCKED")
                self.assertIn("RUNTIME_CATALOG_MISSING", rows[0]["error"])


if __name__ == "__main__":
    unittest.main()
