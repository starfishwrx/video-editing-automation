from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.acceptance import delivery_gate, evaluation, finalization, task_review
from tools.workflow import group_worker, runtime_routes
from tools import batch_dispatch


class LeanDeliveryGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lean_delivery_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task_dir = self.root / "work" / "record"
        self.task_dir.mkdir(parents=True)
        self.draft_root = self.root / "drafts"
        self.draft = self.draft_root / "draft-one"
        self.draft.mkdir(parents=True)
        (self.draft / "draft_info.json").write_text('{}', encoding="utf-8")
        self.input = self.root / "input.txt"
        self.input.write_text("input", encoding="utf-8")
        self.task = {"record_id": "record", "task_id": "task", "category": "zhipin",
                     "delivery_mode": "formal", "script": "商品介绍",
                     "catalog_draft": {"edl": str(self.input)}}
        runtime = {"package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64,
                   "tool_version": "test", "visual_policy_version": "test"}
        self.contract = evaluation.freeze(self.task, "current-run", [self.input], runtime)
        self.contract["content_qc"] = "lean_review"
        self.contract.pop("contract_hash")
        self.contract["contract_hash"] = "sha256:" + evaluation.digest(self.contract)
        self.write(self.task_dir / "eval" / "active_contract.json", self.contract)
        self.report = self.task_dir / "report" / "draft-one" / "lean_review.json"
        self.write(self.report, {"status": "PASS", "issues": [], "reviewer": "lean_review"})
        self.done = {"record_id": "record", "run_id": "current-run", "delivery_mode": "formal",
                     "resume_stage": "delivery", "status": "PREVIEW_READY",
                     "drafts": ["draft-one"], "qc_reports": [
                         {"draft": "draft-one", "status": "PASS", "report": str(self.report)}]}
        self.write(self.task_dir / "task.json", self.task)
        self.write(self.task_dir / "done.json", self.done)

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def statuses(self, task=None, done=None):
        return delivery_gate.qc_statuses(self.task_dir, done or self.done, self.draft_root,
                                         task=task or self.task)

    @patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS")
    def test_current_review_can_authorize_formal(self, review):
        self.assertEqual(self.statuses(), ["PASS"])
        self.assertEqual(delivery_gate.issues(self.task_dir, self.task, self.done,
                                               self.draft_root), [])
        review.assert_called_with({"status": "PASS", "issues": [], "reviewer": "lean_review"},
                                  draft=self.draft, task=self.task, report_dir=self.report.parent)

    @patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS")
    def test_old_reports_and_changed_identity_cannot_authorize(self, review):
        cases = [
            (dict(self.task, script="changed"), self.done),
            (dict(self.task, category="other"), self.done),
            (self.task, dict(self.done, run_id="old-run")),
            (self.task, dict(self.done, record_id="another")),
            (self.task, dict(self.done, qc_reports=[{**self.done["qc_reports"][0], "status": "FAIL"}])),
        ]
        for task, done in cases:
            with self.subTest(task=task, done=done):
                self.assertEqual(self.statuses(task, done), ["UNCERTIFIED"])
        self.write(self.report, {"status": "PASS", "reviewer": "old"})
        self.assertEqual(self.statuses(), ["UNCERTIFIED"])
        self.assertEqual(review.call_count, 1)

    @patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS")
    def test_report_must_be_in_current_task_report_tree(self, _review):
        outside = self.root / "lean_review.json"
        self.write(outside, {"status": "PASS", "reviewer": "lean_review"})
        done = dict(self.done, qc_reports=[{**self.done["qc_reports"][0], "report": str(outside)}])
        self.assertEqual(self.statuses(done=done), ["UNCERTIFIED"])

    @patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS")
    def test_preview_mode_cannot_ship_even_with_valid_report(self, _review):
        self.assertIn("PREVIEW_NOT_FORMAL", delivery_gate.issues(
            self.task_dir, self.task, dict(self.done, delivery_mode="preview"), self.draft_root))
        self.assertFalse(group_worker.ready(self.task, dict(self.done, delivery_mode="preview")))

    def test_historical_package_remains_disabled(self):
        with self.assertRaisesRegex(ValueError, "QC_MODULE_REMOVED"):
            runtime_routes.run({}, self.task, self.root)

    def test_dispatch_requires_explicit_formal_ship(self):
        for task, env in ((self.task, {}),
                          (dict(self.task, delivery_mode="preview"), {"CATALOG_BOT_STAGE": "ship"})):
            with self.subTest(task=task, env=env):
                result = batch_dispatch.run_task(task, "delivery", env, self.root)
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["formal_deliveries"], 0)

    @patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS")
    def test_source_requires_current_explicit_delivery(self, _review):
        env = {"CATALOG_BOT_STAGE": "ship", "JY_DISPATCH_DELIVERY_RUN": "current-run",
               "JY_WORK_ROOT": str(self.task_dir.parent), "JY_DRAFT_ROOT": str(self.draft_root)}
        with patch.dict(os.environ, env, clear=True):
            delivery_gate.authorize_source(self.task_dir, self.draft)
            self.write(self.task_dir / "done.json", dict(self.done, run_id="old-run"))
            with self.assertRaisesRegex(ValueError, "DELIVERY_EVIDENCE_INVALID"):
                delivery_gate.authorize_source(self.task_dir, self.draft)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "EXPLICIT_SHIP_REQUIRED"):
                delivery_gate.authorize_source(self.task_dir, self.draft)

    def test_old_ship_command_is_blocked_before_external_io(self):
        package = Path(__file__).resolve().parents[1]
        script = package / "doubao-jianying-orchestrator/orchestrator/ship_distribute.py"
        result = subprocess.run([sys.executable, str(script), "--draft", str(self.draft)],
                                cwd=package, capture_output=True, text=True, encoding="utf-8",
                                env={**os.environ, "CATALOG_BOT_STAGE": "local"}, timeout=15)
        self.assertEqual(result.returncode, 11)
        self.assertIn("DELIVERY_TASK_REQUIRED", result.stdout)

    def test_current_formal_handoff_runs_full_delivery_sequence_offline(self):
        runtime_root = self.root / "runtime"
        runtime_root.mkdir()
        (runtime_root / "VERSION").write_text("fixture", encoding="utf-8")
        policy_name = "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json"
        self.write(runtime_root / policy_name,
                   {"policy_id": "fixture", "video_tool_version": "fixture", "visual_policy_version": "fixture"})
        self.write(runtime_root / "release-manifest.json", {"version": "fixture", "visual_policy_version": "fixture",
                   "file_count": 2, "files": [{"path": "VERSION"}, {"path": policy_name}]})
        tool = self.root / "closed_loop.py"
        tool.write_text("# fixture", encoding="utf-8")
        task = dict(self.task, category="weipin")
        context = finalization.DeliveryContext(draft_root=self.draft_root, workflow_root=self.root,
            skill_root=self.root, work_root=self.task_dir.parent, runtime_root=runtime_root,
            closed_loop_tool=tool, closed_loop_policy=runtime_root / policy_name, python=sys.executable)
        env = {"CATALOG_BOT_STAGE": "ship", "JY_DISPATCH_DELIVERY_RUN": "current-run"}
        events = []
        with patch.dict(os.environ, env, clear=True):
            runtime = evaluation.runtime_identity(runtime_root)
            contract = evaluation.freeze(task, "current-run", [self.input], runtime)
            self.write(self.task_dir / "eval" / "active_contract.json", contract)
            self.write(self.task_dir / "task.json", task)
            self.write(self.task_dir / "done.json", self.done)
            def evaluate(task_dir, actual_task, drafts, refs, frozen):
                return task_review.evaluate_task(task_dir, actual_task, drafts, refs, frozen,
                    draft_root=self.draft_root, runtime_root=runtime_root,
                    package_validator=lambda _draft: {"ok": True}, read_json=evaluation.read)
            def ship(_source, **_kwargs):
                events.append("ship")
                return {"rc": 0, "receipt": {"draft_name": self.draft.name, "nas_target": "fixture-target"}}
            def run(command, **_kwargs):
                events.append("archive" if "archive-parent" in command else "table")
                return subprocess.CompletedProcess(command, 0, '{"ok": true}', '')
            with patch("tools.acceptance.catalog_draft.qc_status", return_value="PASS"), \
                 patch("tools.acceptance.catalog_draft.windows_check", return_value={"status": "PASS"}):
                result = finalization.finalize_closed_loop(self.task_dir, task, [self.draft.name],
                    self.done["qc_reports"], context=context, read_json=evaluation.read, evaluate=evaluate,
                    validate_package=lambda _draft: {"ok": True}, ship=ship, run=run,
                    verify_shared=lambda *_args: {}, tree_identity=lambda *_args: {})
        self.assertTrue(result["ok"], result)
        self.assertEqual(events, ["ship", "archive", "table"])
        self.assertEqual(evaluation.read(self.task_dir / "done.json")["status"], "OK")


if __name__ == "__main__":
    unittest.main()
