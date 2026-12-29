import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.workflow import grouped as g, ledger, runtime_routes as routes


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.home / "work"
        self.drafts = self.home / "drafts"
        self.install = self.home / "current"
        self.old = self.home / "previous"
        self.registry = self.home / "shared"
        self.registry.mkdir()
        self.enterContext(patch.dict(os.environ, JY_SLOT_DIR=str(self.home / "slots"),
                                     JY_DRAFT_ROOT=str(self.drafts), JY_SKIP_SHIP="1"))
        self.enterContext(patch.object(g.common, "ROOT", self.install))
        self.task = dict(record_id="rec1", task_id="A", category="zhipin", lark_table_id="paper",
                         delivery_mode="formal", script="text", catalog_draft={"edl": "fixture"})
        self.identity = g.digest("paper", "rec1")
        self.key = "a" * 64
        self.runtime = {"package_sha256": self.key}
        self.order = dict(record_id="rec1", task_id="A", category="zhipin", work=str(self.work),
                          draft_root=str(self.drafts), state="open", pins={".": self.key}, paused=[],
                          revision_runtime=self.key)
        self.cfg = dict(schema=1, registry=str(self.registry), orders={self.identity: self.order},
                        packages={self.key: dict(root=str(self.old), engine="grouped")})
        self.manifest = self.old / "release-manifest.json"
        ledger._write(self.manifest, dict(files=[{"path": n} for n in (
            "scripts/run_grouped.ps1", "tools/workflow/grouped.py", "uv.lock", "pyproject.toml")]))
        self.directory = self.work / "rec1"
        self.frozen = dict(task_id="A", run_id="old", task_sha256=routes.evaluation.digest(self.task),
                           runtime=self.runtime)
        ledger._write(self.directory / "task.json", self.task)
        ledger._write(self.directory / "eval/active_contract.json", self.frozen)
        ledger._write(self.directory / "done.json", dict(run_id="old", record_id="rec1", status="PARTIAL",
                                                        resume_stage="qc", drafts=["d"]))
        self.enterContext(patch.object(routes.evaluation, "verify_contract"))
        self.probe = self.enterContext(patch.object(routes.evaluation, "runtime_identity", return_value=self.runtime))
        self.path = self.install / "local/runtime-routes.json"
        self.queue = self.home / "queue.json"
        ledger._write(self.queue, {"tasks": [self.task]})

    def route(self):
        ledger._write(self.path, self.cfg)
        return routes.resolve(self.install, self.task, self.work, self.work, self.identity)

    def test_cold_package_is_scoped_and_reverified_before_execution(self):
        import zipfile
        path = self.home / "held.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.write(self.manifest, "release-manifest.json")
        self.cfg["packages"][self.key] = dict(archive=str(path), engine="grouped",
                                              archive_sha256=routes.evaluation.file_hash(path))
        route = self.route()
        mounted = []
        def local(entry, task, work):
            mounted.append(entry["root"])
            self.assertTrue((mounted[-1] / "release-manifest.json").is_file())
            return "ok"
        with patch.object(routes, "_invoke", side_effect=local):
            self.assertEqual(routes.run(route, self.task, self.work), "ok")
            self.assertFalse(mounted[-1].exists())
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "BOUND_ARCHIVE_DRIFT"):
                routes.run(route, self.task, self.work)
            self.order["state"] = "hold"
            self.assertEqual(self.route(), {"skip": "BOUND_ORDER_ON_HOLD"})
            self.assertEqual(len(mounted), 1)

    def test_cold_package_does_not_extract_outside_temporary_directory(self):
        import zipfile
        path = self.home / "held.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("../not-a-release", b"bad")
        self.cfg["packages"][self.key] = dict(archive=str(path), engine="grouped",
                                              archive_sha256=routes.evaluation.file_hash(path))
        with self.assertRaisesRegex(ValueError, "BOUND_ARCHIVE_UNSAFE"):
            self.route()

    def test_official_release_directory_is_supported(self):
        import zipfile
        archive = self.home / "release.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.write(self.manifest, "video-v9.1.2/release-manifest.json")
        item = dict(archive=str(archive), engine="grouped",
                    archive_sha256=routes.evaluation.file_hash(archive))
        with routes._mount(item) as root:
            self.assertEqual(root.name, "video-v9.1.2")
            self.assertEqual((root / "release-manifest.json").read_bytes(), self.manifest.read_bytes())
        self.assertFalse(root.exists())

    def test_identity_entry_and_receipt_are_mandatory(self):
        self.assertEqual(self.old, self.route()["root"])
        self.probe.return_value = dict(package_sha256="b" * 64)
        with self.assertRaisesRegex(ValueError, "BOUND_RUNTIME_DRIFT"):
            self.route()
        self.probe.return_value = self.runtime
        ledger._write(self.directory / "done.json", dict(run_id="other"))
        with self.assertRaisesRegex(ValueError, "BOUND_RECEIPT_MISMATCH"):
            self.route()
        (self.directory / "eval/active_contract.json").unlink()
        with self.assertRaisesRegex(ValueError, "BOUND_CONTRACT_MISSING"):
            self.route()

    def test_holds_are_not_reset_and_new_id_with_same_script_is_unbound(self):
        for state in ["archived", "hold"]:
            self.order["state"] = state
            self.assertIn("skip", self.route())
        with self.assertRaisesRegex(ValueError, "BOUND_ORDER_IDENTITY_CHANGED"):
            routes.resolve(self.install, dict(self.task, task_id="B"), self.work, self.work, self.identity)
        new = dict(self.task, record_id="rec2")
        self.assertIsNone(routes.resolve(self.install, new, self.work, self.work, g.digest("paper", "rec2")))
        other = dict(self.task, lark_table_id="different")
        other_id = g.digest("different", "rec1")
        with self.assertRaisesRegex(ValueError, "BOUND_ORDER_LOCATION_CONFLICT"):
            routes.resolve(self.install, other, self.work, self.work, other_id)
        with patch.dict(os.environ, JY_DRAFT_ROOT=str(self.home / "new_drafts")):
            work = self.home / "new_work"
            self.assertIsNone(routes.resolve(self.install, other, work, work, other_id))
        with self.assertRaisesRegex(ValueError, "BOUND_ORDER_USE_GROUPED_ENTRY"):
            routes.guard_direct(self.install, self.task)
        self.probe.assert_not_called()

    def test_unconfirmed_revisions_cannot_be_silently_reassigned(self):
        self.order["paused"] = ["."]
        self.assertIn("skip", self.route())
        root = self.work / "script_revisions" / "b"
        self.assertEqual(self.key, routes.resolve(self.install, self.task, self.work, root, self.identity)["runtime"])
        (root / "rec1").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "BOUND_REVISION_UNKNOWN"):
            routes.resolve(self.install, self.task, self.work, root, self.identity)

    def test_cross_version_record_lock_spans_the_entire_child(self):
        ledger._write(self.path, self.cfg)

        def old(route, task, work):
            with self.assertRaises(TimeoutError):
                with g.common.file_lock(self.registry / self.identity, timeout=0):
                    self.fail("duplicate claim")
            return dict(status="SKIPPED", reason="OLD_SKIPPED")

        with patch.object(routes, "run", side_effect=old) as child:
            with g.common.file_lock(self.registry / self.identity, timeout=0):
                self.assertEqual("ERROR", g.run_once(self.queue, self.work)["status"])
            child.assert_not_called()
            result = g.run_once(self.queue, self.work, record_id="rec1")
            self.assertEqual("OLD_SKIPPED", result["tasks"][0]["reason"])
            child.assert_called_once()
        self.assertFalse((self.work / "pipeline_state.json").exists())

    def test_machine_map_must_be_bound_to_active(self):
        ledger._write(self.install / "ACTIVE_VIDEO_RUNTIME.json",
                      dict(activation_state="ACTIVE", active_verified=True))
        with self.assertRaisesRegex(ValueError, "RUNTIME_ROUTING_REQUIRED"):
            routes.configuration(self.install)
        with self.assertRaisesRegex(ValueError, "RUNTIME_ROUTING_CHANGED"):
            self.route()

    def test_scheduled_release_only_handles_identical_retained_inputs(self):
        self.cfg["packages"][self.key]["engine"] = "scheduled"
        with self.assertRaisesRegex(ValueError, "BOUND_ENTRY_UNVERIFIED"):
            self.route()
        ledger._write(self.manifest, dict(files=[{"path": n} for n in (
            "scripts/run_pipeline.ps1", "tools/workflow/scheduled.py", "uv.lock", "pyproject.toml")]))
        ledger._write(self.work / "pipeline_state.json",
                      {"records": {"rec1": {"input_key": ledger._input_key(self.task)}}})
        self.assertEqual("scripts/run_pipeline.ps1", self.route()["entry"])
        self.task["script"] = "changed"
        with self.assertRaisesRegex(ValueError, "LEGACY_RESTART_INPUT_CHANGED"):
            self.route()

    def test_stale_evaluation_cannot_be_reused_for_delivery(self):
        ledger._write(self.directory / "done.json", dict(run_id="old", record_id="rec1",
                                                        eval_receipt={"status": "PASS"}))
        with self.assertRaisesRegex(ValueError, "BOUND_EVALUATION_MISMATCH"):
            self.route()
