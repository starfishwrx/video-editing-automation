import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.acceptance import evaluation as pe, task_review
from acceptance_fixtures import make_acceptance, write


class WindowsCoreEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="windows-core-")))
        self.task_dir = self.root / "task"
        self.draft_root = self.root / "drafts"
        self.draft = self.draft_root / "draft-a"
        self.data = make_acceptance(self.task_dir, self.draft_root, [self.draft.name],
            {"record_id": "fixture", "task_id": "fixture-task", "script": "Synthetic script"})
        self.contract = self.data["contract"]
        self.receipt = pe.read(Path(self.data["receipt"]["receipt_path"]))

    def evaluate(self):
        return task_review.evaluate_task(
            self.task_dir, self.data["task"], [self.draft.name], self.data["qc_reports"],
            self.contract, draft_root=self.draft_root, runtime_root=self.data["runtime_root"],
            package_validator=lambda path: task_review.validate_draft_package(
                path, video_extensions=(".mp4", ".mov", ".m4v")), read_json=pe.read)

    def test_four_core_criteria_replay_and_reject_historical_evidence(self):
        self.assertEqual(pe.CRITERIA, ("INPUT-IDENTITY", "RUNTIME-IDENTITY", "DRAFT-PACKAGE", "VISUAL-QC"))
        self.assertEqual(self.receipt["schema_version"], 2)
        self.assertEqual(self.receipt["status"], "UNCERTIFIED")
        self.assertEqual(self.receipt["criteria"][-1]["status"], "UNCERTIFIED")
        self.assertEqual([row["id"] for row in self.receipt["criteria"]], list(pe.CRITERIA))
        self.assertTrue(pe.verify_receipt(self.receipt, self.contract, self.data["task"],
                                         self.data["runtime"], [self.draft]))
        self.assertNotIn("gold_reference", self.contract)
        self.assertNotIn("human_gates", self.contract["eval_contract"])

    def test_old_contract_schema_and_old_acceptance_set_are_rejected(self):
        for schema, criteria in ((1, list(pe.CRITERIA)), (2, list(pe.CRITERIA) + ["MAC-REVIEW", "GOLD-QUALITY"])):
            with self.subTest(schema=schema, criteria=criteria):
                old = copy.deepcopy(self.contract)
                old["schema_version"] = schema
                old["eval_contract"]["acceptance_criteria"] = [{"id": name} for name in criteria]
                old.pop("contract_hash")
                old["contract_hash"] = "sha256:" + pe.digest(old)
                with self.assertRaises(ValueError):
                    pe.verify_contract(old)
                self.assertFalse(pe.verify_receipt(self.receipt, old, self.data["task"],
                                                   self.data["runtime"], [self.draft]))

    def test_old_receipt_cannot_be_promoted_by_rehashing(self):
        old = copy.deepcopy(self.receipt)
        old["schema_version"] = 1
        old.pop("receipt_sha256")
        old["receipt_sha256"] = pe.digest(old)
        self.assertFalse(pe.verify_receipt(old, self.contract, self.data["task"],
                                           self.data["runtime"], [self.draft]))

    def test_changed_input_or_runtime_invalidates_current_receipt(self):
        changed_runtime = {**self.data["runtime"], "tool_version": "other"}
        self.assertFalse(pe.verify_receipt(self.receipt, self.contract, self.data["task"],
                                           changed_runtime, [self.draft]))
        Path(self.contract["inputs"][0]["path"]).write_bytes(b"changed input")
        result = self.evaluate()
        self.assertEqual(next(row["status"] for row in result["criteria"]
                              if row["id"] == "INPUT-IDENTITY"), "UNCERTIFIED")
        self.assertEqual(result["status"], "UNCERTIFIED")

    def test_worker_uses_the_current_package_validator_and_runtime(self):
        import batch_worker as worker

        self.assertTrue(worker.validate_draft_package(self.draft)["ok"])
        write(Path(self.data["qc_reports"][0]["report"]), {"status": "PASS"})
        runtime_root = Path(self.data["runtime_root"])
        with patch.object(worker, "DRAFTS", self.draft_root), \
                patch.object(worker, "VIDEO_EXTS", (".mov",)), \
                patch.object(pe, "runtime_identity", return_value=self.data["runtime"]) as read_runtime, \
                patch.dict(os.environ, {"JY_EVAL_RUNTIME_ROOT": str(runtime_root)}):
            self.assertIn("VIDEO_MEDIA_RESOLVED_ZERO", worker.validate_draft_package(self.draft)["issues"])
            result = worker.evaluate_task(self.root / "recheck", self.data["task"], [self.draft.name],
                                          self.data["qc_reports"], self.contract)
        read_runtime.assert_called_once_with(runtime_root)
        statuses = {row["id"]: row["status"] for row in result["criteria"]}
        self.assertEqual(statuses["DRAFT-PACKAGE"], "FAIL")
        self.assertEqual(statuses["VISUAL-QC"], "UNCERTIFIED")
        self.assertEqual(result["status"], "FAIL")

    def test_preview_and_status_only_qc_never_pass(self):
        report_path = Path(self.data["qc_reports"][0]["report"])
        original = pe.read(report_path)
        for payload in ({**original, "delivery_mode": "preview"}, {"status": "PASS"}):
            with self.subTest(payload=payload):
                write(report_path, payload)
                result = self.evaluate()
                self.assertEqual(result["status"], "UNCERTIFIED")
                self.assertEqual(next(row["status"] for row in result["criteria"]
                                      if row["id"] == "VISUAL-QC"), "UNCERTIFIED")

    def test_output_edits_and_source_edits_reject_stored_acceptance(self):
        media = self.draft / "media" / "qc-source.mp4"
        media.write_bytes(b"changed referenced video")
        self.assertFalse(pe.verify_receipt(self.receipt, self.contract, self.data["task"],
                                           self.data["runtime"], [self.draft]))
        info = pe.read(self.draft / "draft_info.json")
        write(self.draft / "draft_info.json", {**info, "duration": 2000000})
        self.assertEqual(self.evaluate()["status"], "UNCERTIFIED")

    def test_unsafe_or_duplicate_draft_names_are_rejected(self):
        for names in ([".."], [str(self.draft)], [self.draft.name, self.draft.name], [{}]):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "TASK_DRAFTS_MISSING_OR_INVALID"):
                task_review.evaluate_task(
                    self.task_dir, self.data["task"], names, self.data["qc_reports"], self.contract,
                    draft_root=self.draft_root, runtime_root=self.data["runtime_root"],
                    package_validator=lambda _: {"ok": True}, read_json=pe.read)


if __name__ == "__main__":
    unittest.main()
