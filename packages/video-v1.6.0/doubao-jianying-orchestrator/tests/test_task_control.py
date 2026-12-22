import json
import sys
import tempfile
import unittest

from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.task_log import (TaskAlreadyRunningError, TaskLogger,
                                   result_contract, runtime_version)  # noqa: E402
import batch_worker  # noqa: E402


class ResultContractTests(unittest.TestCase):
    def test_transient_vision_failure_is_retryable_but_not_safe_to_continue(self):
        result = result_contract(
            {"status": "ERROR", "message": "VISION_CALL_FAILED: network timeout"},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["pipeline_version"], "1.6.0")
        self.assertEqual(result["failure_class"], "vision")
        self.assertEqual(result["failure_code"], "VISION_CALL_FAILED")
        self.assertTrue(result["retryable"])
        self.assertFalse(result["safe_to_continue"])
        self.assertEqual(result["next_action"], "retry_stage")

    def test_semantic_block_is_not_retryable(self):
        result = result_contract(
            {"status": "SHOT_MATCH_BLOCKED", "message": "material gaps reported (2)",
             "pending_items": [{"type": "material_gap"}]},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["terminal_state"], "BLOCKED")
        self.assertEqual(result["failure_class"], "semantic")
        self.assertFalse(result["retryable"])
        self.assertFalse(result["safe_to_continue"])
        self.assertEqual(result["next_action"], "manual_review")

    def test_environment_problems_remain_blocked(self):
        result = result_contract(
            {"status": "ENV_ERROR", "problems": ["ffmpeg missing"]},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["terminal_state"], "BLOCKED")
        self.assertEqual(result["failure_class"], "environment")

    def test_known_marker_overrides_generic_failure_class(self):
        result = result_contract(
            {"status": "ERROR", "failure_class": "unknown",
             "error": "VISION_CALL_FAILED: credentials rejected"},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["failure_class"], "vision")
        self.assertFalse(result["retryable"])

    def test_deferred_result_is_not_safe_to_continue(self):
        result = result_contract(
            {"status": "DEFERRED", "message": "operator skipped"},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["terminal_state"], "DEFERRED")
        self.assertEqual(result["next_action"], "skip_task")
        self.assertFalse(result["safe_to_continue"])

    def test_preview_success_is_uncertified(self):
        result = result_contract(
            {"status": "SUCCESS", "delivery_mode": "preview",
             "coverage": {"certification": "UNCERTIFIED"}},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["terminal_state"], "UNCERTIFIED")
        self.assertFalse(result["safe_to_continue"])

    def test_package_not_active_is_a_blocked_ui_result(self):
        result = result_contract(
            {"status": "PACKAGE_NOT_ACTIVE", "failure_class": "ui"},
            task_id="task", run_id="run", task_log="/tmp/task",
        )
        self.assertEqual(result["terminal_state"], "BLOCKED")
        self.assertEqual(result["failure_class"], "ui")
        self.assertEqual(result["failure_code"], "PACKAGE_NOT_ACTIVE")
        self.assertFalse(result["safe_to_continue"])

    def test_logger_persists_runtime_and_terminal_receipt(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logger = TaskLogger(root, {"task_id": "source-task"}, version="stale")
            result = logger.finalize({"status": "SUCCESS"})
            self.assertEqual(result["run_id"], logger.run_id)
            self.assertEqual(result["pipeline_version"], runtime_version())
            self.assertTrue(result["manifest_sha256"])
            self.assertEqual(result["runtime"]["skill_root"], str(
                Path(__file__).resolve().parents[1]))
            task = json.loads((logger.task_dir / "task.json").read_text(encoding="utf-8"))
            saved = json.loads((root / "last_result.json").read_text(encoding="utf-8"))
            self.assertEqual(task["pipeline_version"], runtime_version())
            self.assertIn("runtime", task)
            self.assertTrue(saved["safe_to_continue"])

    def test_same_report_directory_cannot_run_twice(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = TaskLogger(root, {"task_id": "source-task"})
            try:
                with self.assertRaises(TaskAlreadyRunningError):
                    TaskLogger(root, {"task_id": "source-task"})
            finally:
                first.finalize({"status": "ERROR", "error": "test cleanup"})


class BatchContinuationTests(unittest.TestCase):
    def test_voice_bgm_and_sentence_blockers_keep_their_reason(self):
        for code, kind in (("VOICE_SELECTION_REQUIRED", "environment"),
                           ("BGM_REQUIRED", "environment"),
                           ("SENTENCE_PLAN_REVIEW_REQUIRED", "semantic")):
            with self.subTest(code=code):
                result = batch_worker._batch_result_contract("ERROR", run_id="test",
                    failures=[{"message": code}])
                self.assertEqual(result["failure_code"], code)
                self.assertEqual(result["failure_class"], kind)
                self.assertFalse(result["retryable"])

    def test_task_budget_is_blocked_and_never_retryable(self):
        contract = batch_worker._batch_result_contract(
            "ERROR", run_id="run", error="TASK_BUDGET_EXHAUSTED")
        self.assertEqual(contract["terminal_state"], "BLOCKED")
        self.assertEqual(contract["failure_class"], "environment")
        self.assertFalse(contract["retryable"])

    def test_main_skip_current_marks_deferred_and_selects_only_next_task(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            queue = [
                {"record_id": "first", "title": "First"},
                {"record_id": "second", "title": "Second"},
            ]
            (root / "batch_queue.json").write_text(json.dumps(queue), encoding="utf-8")
            (root / "first").mkdir()
            (root / "first" / "done.json").write_text(json.dumps({
                "record_id": "first", "status": "ERROR", "run_id": "old-run",
                "terminal_state": "BLOCKED", "safe_to_continue": False,
            }), encoding="utf-8")
            selected = []
            with mock.patch.object(batch_worker, "WORK", root), \
                 mock.patch.object(batch_worker, "_queue_preflight", return_value={"ok": True, "issues": []}), \
                 mock.patch.object(batch_worker, "PROGRESS", root / "progress.jsonl"), \
                 mock.patch.object(batch_worker, "STATUS_SNAPSHOT", root / "snapshot.json"), \
                 mock.patch.object(batch_worker, "LOG", root / "worker.log"), \
                 mock.patch("tools.batch_dispatch.dispatch", side_effect=lambda tasks, **kwargs: selected.extend(task["record_id"] for task in tasks)), \
                 mock.patch.dict(batch_worker.os.environ, {
                     "JY_TASK_SKIP_CURRENT": "1", "JY_TASK_RECORD_ID": "",
                     "JY_TASK_FORCE_REBUILD": "",
                 }, clear=False):
                batch_worker.main()
            self.assertEqual(selected, ["second"])
            saved = json.loads((root / "first" / "done.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "DEFERRED")
            self.assertEqual(saved["parent_run_id"], "old-run")

    def test_repeated_worker_invocations_keep_failed_task_held(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            queue = [
                {"record_id": "first", "title": "First"},
                {"record_id": "second", "title": "Second"},
            ]
            (root / "batch_queue.json").write_text(json.dumps(queue), encoding="utf-8")
            (root / "first").mkdir()
            failed = {
                "record_id": "first", "status": "ERROR", "run_id": "old-run",
                "terminal_state": "BLOCKED", "failure_class": "semantic",
                "safe_to_continue": False,
            }
            (root / "first" / "done.json").write_text(json.dumps(failed), encoding="utf-8")
            selected = []
            with mock.patch.object(batch_worker, "WORK", root), \
                 mock.patch.object(batch_worker, "PROGRESS", root / "progress.jsonl"), \
                 mock.patch.object(batch_worker, "STATUS_SNAPSHOT", root / "snapshot.json"), \
                 mock.patch.object(batch_worker, "LOG", root / "worker.log"), \
                 mock.patch("tools.batch_dispatch.dispatch",
                            side_effect=lambda tasks, **kw: selected.extend(t["record_id"] for t in tasks)), \
                 mock.patch.dict(batch_worker.os.environ, {
                     "JY_TASK_SKIP_CURRENT": "", "JY_TASK_RECORD_ID": "",
                     "JY_TASK_FORCE_REBUILD": "",
                 }, clear=False):
                batch_worker.main()
                batch_worker.main()
            self.assertEqual(selected, [])
            saved = json.loads((root / "first" / "done.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["run_id"], "old-run")
            events = (root / "progress.jsonl").read_text(encoding="utf-8")
            self.assertEqual(events.count('"event": "queue_hold"'), 2)
            hold_rows = [json.loads(line) for line in events.splitlines()
                         if '"event": "queue_hold"' in line]
            self.assertTrue(all(row.get("failure_class") == "semantic" for row in hold_rows))

    def test_successful_previous_task_allows_next_step(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rid = "rec-test"
            (root / rid).mkdir()
            (root / rid / "done.json").write_text(json.dumps({
                "record_id": rid,
                "status": "OK",
                "terminal_state": "SUCCESS",
                "safe_to_continue": True,
                "finished_at": "2026-10-04 22:00:00",
            }), encoding="utf-8")
            with mock.patch.object(batch_worker, "WORK", root):
                allowed, _ = batch_worker._continuation_allowed({"record_id": rid})
            self.assertTrue(allowed)

    def test_success_without_finish_receipt_is_held(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rid = "rec-test"
            (root / rid).mkdir()
            (root / rid / "done.json").write_text(json.dumps({
                "record_id": rid,
                "status": "OK",
                "terminal_state": "SUCCESS",
                "safe_to_continue": True,
            }), encoding="utf-8")
            with mock.patch.object(batch_worker, "WORK", root):
                allowed, prior = batch_worker._continuation_allowed({"record_id": rid})
            self.assertFalse(allowed)
            self.assertEqual(prior["reason"], "TASK_FINISH_EVENT_MISSING")

    def test_explicit_skip_marks_task_deferred_and_links_parent_attempt(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rid = "rec-test"
            (root / rid).mkdir()
            prior = {"record_id": rid, "status": "ERROR", "run_id": "old-run",
                     "terminal_state": "BLOCKED", "safe_to_continue": False}
            with mock.patch.object(batch_worker, "WORK", root), \
                 mock.patch.object(batch_worker, "_pipeline_version", return_value="1.4.0"), \
                 mock.patch.object(batch_worker, "progress"):
                saved = batch_worker._mark_deferred({"record_id": rid}, prior)
            self.assertEqual(saved["status"], "DEFERRED")
            self.assertEqual(saved["terminal_state"], "DEFERRED")
            self.assertEqual(saved["parent_run_id"], "old-run")
            persisted = json.loads((root / rid / "done.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["next_action"], "skip_task")

    def test_batch_record_lock_blocks_concurrent_attempt(self):
        with tempfile.TemporaryDirectory() as raw:
            task_dir = Path(raw) / "rec-test"
            task_dir.mkdir()
            lock = batch_worker._acquire_record_lock(task_dir, "run-1")
            try:
                with self.assertRaises(RuntimeError) as caught:
                    batch_worker._acquire_record_lock(task_dir, "run-2")
                self.assertIn("TASK_ALREADY_RUNNING", str(caught.exception))
            finally:
                batch_worker._release_record_lock(lock, "run-1")


if __name__ == "__main__":
    unittest.main()
