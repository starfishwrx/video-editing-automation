import importlib
import json
import sys
import unittest
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest import mock

from orchestrator import ship_distribute
from orchestrator.vision import evidence_import, evidence_store


class RemovedQcTests(unittest.TestCase):
    def test_old_qc_modules_cannot_be_imported(self):
        for name in ("orchestrator.ai_editor_qc", "orchestrator.draft_visual_qc",
                     "orchestrator.quality.ai_editor_qc", "orchestrator.quality.draft_visual_qc",
                     "orchestrator.quality.production_qc", "orchestrator.visual_qc_contract"):
            with self.subTest(module=name), self.assertRaises(ModuleNotFoundError):
                importlib.import_module(name)

    def test_old_qc_evidence_cannot_be_reimported(self):
        with mock.patch.object(evidence_store, "connect") as connect:
            with self.assertRaisesRegex(RuntimeError, "QC_MODULE_REMOVED"):
                evidence_import.import_qc({}, {"status": "PASS"}, "old-report.json")
            connect.assert_not_called()

    def test_direct_ship_and_cli_block_before_staging_or_nas(self):
        args = Namespace(style="unc", skip_dist=False)
        with mock.patch.object(ship_distribute, "require_ship_dependencies") as dependencies, \
             mock.patch.object(ship_distribute, "log") as log:
            self.assertEqual(ship_distribute._ship_staged(args, "unused"), 11)
            response = json.loads(log.call_args.args[0])
            self.assertEqual(response["reason"], "DELIVERY_TASK_REQUIRED")
            self.assertFalse(response["formal_delivery_allowed"])
            dependencies.assert_not_called()
        with mock.patch.object(sys, "argv", ["ship_distribute", "--draft", "unused"]), \
             mock.patch.object(ship_distribute, "require_ship_dependencies") as dependencies, \
             mock.patch.object(ship_distribute, "log"):
            self.assertEqual(ship_distribute.main(), 11)
            dependencies.assert_not_called()

    def test_local_and_nonpublishing_recovery_paths_remain_available(self):
        for style, skip in (("local", False), ("unc", True)):
            with self.subTest(style=style, skip=skip), \
                 mock.patch.object(ship_distribute, "require_ship_dependencies", side_effect=RuntimeError("dependency-probe")) as probe, \
                 mock.patch.object(ship_distribute, "log") as log:
                self.assertEqual(ship_distribute._ship_staged(Namespace(style=style, skip_dist=skip), "unused"), 11)
                probe.assert_called_once()
                self.assertIn("dependency-probe", log.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
