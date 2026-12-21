"""A music correction cannot erase or replay a real production attempt."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.workflow import scheduled
from tools.acceptance import evaluation


class BgmPreflightRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name) / "work"
        self.task_dir = self.work / "record"
        self.task_dir.mkdir(parents=True)
        self.original = {"record_id": "record", "task_id": "record", "script": "script", "bgm": "unavailable",
                         "catalog_draft": {"edl": "fixture"}}
        self.revised = dict(self.original, bgm=None, parent_run_id="record-deferred-123")
        self.prior = {"input_key": scheduled._input_key(self.original), "retryable": False}
        self.deferred = {"status": "DEFERRED", "terminal_state": "DEFERRED", "deferred_reason": "operator_skip_current",
                         "run_id": "record-deferred-123", "parent_run_id": "prior-run",
                         "error": "BGM_REQUIRED_NO_MATCHING_TRACK: unavailable", "manifest_sha256": self.prior["input_key"]}
        self.summary = {"run_id": "prior-run", "status": "ERROR", "dispatch_results": [
            {"record_id": "record", "stage": "bgm", "status": "BLOCKED", "error": "BGM_REQUIRED_NO_MATCHING_TRACK"}]}
        self.write(self.task_dir / "task.json", self.original)
        self.write(self.task_dir / "done.json", self.deferred)
        self.write(self.work / "pipeline_runs" / "prior-run.json", self.summary)
        media = self.work / "input.mp4"
        media.write_bytes(b"same input")
        runtime = {"package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64,
                   "tool_version": "1.6.0", "visual_policy_version": "1"}
        self.original_contract = evaluation.freeze(self.original, "old", [media], runtime)
        self.revised_contract = evaluation.freeze(self.revised, "new", [media], runtime)
        self.write(self.task_dir / "eval" / "active_contract.json", self.original_contract)
        self.write(self.task_dir / "bgm_preflight_recovery_contract.json", self.revised_contract)
        self.make_request()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def make_request(self):
        self.request = {"schema": "bgm_preflight_recovery_v1", "record_id": "record",
                        "authorization": "operator_approved_auto_bgm",
                        "original_task_sha256": self.digest(self.task_dir / "task.json"),
                        "deferred_receipt_sha256": self.digest(self.task_dir / "done.json"),
                        "parent_summary_sha256": self.digest(self.work / "pipeline_runs" / "prior-run.json"),
                        "original_contract_sha256": self.digest(self.task_dir / "eval" / "active_contract.json"),
                        "revised_contract_sha256": self.digest(self.task_dir / "bgm_preflight_recovery_contract.json"),
                        "revised_input_key": scheduled._input_key(self.revised)}
        self.write(self.task_dir / "bgm_preflight_recovery_request.json", self.request)

    def plan(self):
        return scheduled._plan(self.revised, self.work.resolve(), self.prior)

    def test_dispatch_history_does_not_route_a_music_correction_to_a_new_budget(self):
        from tools.first_pass import revision_work_root
        submitted = dict(self.revised, _dispatch_edit_batch="batch", _dispatch_history_root=str(self.work))
        self.assertEqual(revision_work_root(submitted, self.work), self.work)
        self.assertNotEqual(revision_work_root(dict(submitted, script="new script"), self.work), self.work)
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": ""}):
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")

    def test_requires_explicit_record_scoped_authorization(self):
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": ""}):
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "different"}):
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "record"}):
            self.assertEqual(self.plan(), ("build", "OPERATOR_BGM_AUTO_AFTER_PREFLIGHT"))

    def test_rejects_other_input_changes_and_an_already_started_build(self):
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "record"}):
            self.revised["script"] = "changed"
            self.make_request()
            self.assertNotEqual(self.plan()[1], "OPERATOR_BGM_AUTO_AFTER_PREFLIGHT")
            self.revised["script"] = "script"
            self.prior["build_attempts"] = 1
            self.make_request()
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
            self.prior["build_attempts"] = 0
            self.prior["qc_attempts"] = 1
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")

    def test_rejects_changed_receipts_and_any_real_work(self):
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "record"}):
            self.deferred["drafts"] = ["existing"]
            self.write(self.task_dir / "done.json", self.deferred)
            self.make_request()
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
            self.deferred.pop("drafts")
            self.write(self.task_dir / "done.json", self.deferred)
            self.summary["dispatch_results"].append({"record_id": "record", "stage": "material", "status": "READY"})
            self.write(self.work / "pipeline_runs" / "prior-run.json", self.summary)
            self.make_request()
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
            self.summary["dispatch_results"].pop()
            self.write(self.work / "pipeline_runs" / "prior-run.json", self.summary)
            self.make_request()
            self.write(self.task_dir / "done.json", {**self.deferred, "error": "changed"})
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")
            self.write(self.task_dir / "done.json", {**self.deferred, "terminal_state": "SUCCESS"})
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")

    def test_rejects_changed_frozen_inputs_even_with_valid_new_contract(self):
        media = self.work / "input.mp4"
        media.write_bytes(b"changed input")
        newer = evaluation.freeze(self.revised, "newer", [media], self.revised_contract["runtime"])
        self.write(self.task_dir / "bgm_preflight_recovery_contract.json", newer)
        self.make_request()
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "record"}):
            self.assertEqual(self.plan()[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")

    def test_records_amendment_and_spends_first_build_attempt(self):
        queue = self.work / "queue.json"
        self.write(queue, [self.revised])
        self.write(self.work / "pipeline_state.json", {"schema_version": 1, "records": {"record": self.prior}})
        with patch.dict(os.environ, {"JY_OPERATOR_BGM_AUTO_RECORD": "record"}):
            result = scheduled.run_once(queue, self.work, dispatcher=lambda tasks, **kwargs: [
                {"record_id": "record", "stage": "build", "status": "ERROR", "retryable": False}])
        state = json.loads((self.work / "pipeline_state.json").read_text(encoding="utf8"))["records"]["record"]
        self.assertEqual(result["tasks"][0]["reason"], "OPERATOR_BGM_AUTO_AFTER_PREFLIGHT")
        self.assertEqual(state["build_attempts"], 1)
        self.assertEqual(state["input_key"], scheduled._input_key(self.revised))
        self.assertEqual(state["input_amendments"][0]["previous_input_key"], scheduled._input_key(self.original))
        self.assertEqual(state["input_amendments"][0]["prior_run_id"], "record-deferred-123")
        self.assertEqual(json.loads((self.task_dir / "done.json").read_text(encoding="utf8")), self.deferred)


if __name__ == "__main__":
    unittest.main()
