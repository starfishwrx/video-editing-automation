from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.catalog_bot import catalog
from tools.catalog_bot import runtime as rt
from tools.catalog_bot.report import describe
from tools.catalog_bot.__main__ import _operate, main


class CatalogBotTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.media = self.base / "product"
        self.media.mkdir()
        self.task = dict(record_id="r1", task_id="t1", category="weipin", voice="voice",
                         title="example", lark_table_id="table1", delivery_mode="formal",
                         script="甲乙", material_dir=str(self.media), product="product", sku="L")
        self.lookup = {"identity": catalog.identity(self.task), "shots": {
            "a": dict(source="a.mov", start_s=0, end_s=4),
            "b": dict(source="b.mov", start_s=0, end_s=4)}}
        self.picks = [dict(text=text, shots=[dict(id="a", start_s=i, end_s=i + 1)])
                      for i, text in enumerate("甲乙")]
        self.plan = catalog.compile_plan(self.task, self.lookup, self.picks)

    def table(self, filename="table.json", **metadata):
        path = self.base / filename
        rt.save(path, {"shots": [dict(video=str(self.media / "a.mov"), source_start=0,
                                       source_end=4)], **metadata})
        return path

    def test_categories_and_duplicate_records(self):
        paper = {**self.task, "category": "zhipin", "record_id": "r2",
                 "material_dir": str(self.base / "paper"), "sku": "box"}
        self.assertEqual(catalog.validate([self.task, paper]), [self.task, paper])
        for other in (self.task, {**self.task, "category": "general", "record_id": "r2"}):
            with self.assertRaises(ValueError):
                catalog.validate([self.task, other])

    def test_blank_sku_and_product_are_rejected(self):
        for field in ("sku", "product"):
            for value in ("", "  ", None):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "CHECK_ORDER_IDENTITY"):
                    catalog.validate([{**self.task, field: value}])

    def test_shared_product_root_requires_each_sku_whitelist(self):
        other = {**self.task, "record_id": "r2", "sku": "XL"}
        with self.assertRaisesRegex(ValueError, "AMBIGUOUS_PRODUCT_ROOT"):
            catalog.validate([self.task, other])
        one = {**self.task, "material_sources": [str(self.media / "a.mov")]}
        two = {**other, "material_sources": [str(self.media / "b.mov")]}
        self.assertEqual(len(catalog.validate([one, two])), 2)
        with self.assertRaisesRegex(ValueError, "INVALID_MATERIAL_SOURCE"):
            catalog.validate([{**one, "material_sources": [str(self.base / "elsewhere.mov")]}])

    def test_wrong_product_sku_category_or_root(self):
        for field, value in (("product", "another"), ("sku", "XL"),
                             ("category", "zhipin"), ("material_dir", str(self.base))):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "WRONG_PRODUCT"):
                catalog.compile_plan({**self.task, field: value}, self.lookup, self.picks)

    def test_script_and_window_are_checked(self):
        with self.assertRaisesRegex(ValueError, "SCRIPT_CHANGED"):
            catalog.compile_plan(self.task, self.lookup, self.picks[::-1])
        self.picks[0]["shots"][0]["end_s"] = 5
        with self.assertRaisesRegex(ValueError, "WINDOW_OUTSIDE_SHOT"):
            catalog.compile_plan(self.task, self.lookup, self.picks)

    def test_source_whitelist_applies_even_during_check(self):
        task = {**self.task, "material_sources": [str(self.media / "b.mov")]}
        with self.assertRaisesRegex(ValueError, "SOURCE_NOT_ALLOWED"):
            catalog.compile_plan(task, self.lookup, self.picks)

    def test_repair_preserves_undeclared_sentences_and_audio(self):
        self.picks[0]["shots"][0]["id"] = "b"
        with self.assertRaisesRegex(ValueError, "UNDECLARED_REPAIR"):
            catalog.compile_plan(self.task, self.lookup, self.picks, self.plan, [2])
        fixed = catalog.compile_plan(self.task, self.lookup, self.picks, self.plan, [1])
        self.assertEqual(fixed["catalog_draft"]["plan"][1], self.plan["catalog_draft"]["plan"][1])
        self.picks[1]["audio"] = "changed.wav"
        with self.assertRaisesRegex(ValueError, "CUE_OR_AUDIO_CHANGED"):
            catalog.compile_plan(self.task, self.lookup, self.picks, self.plan, [1, 2])
        with self.assertRaisesRegex(ValueError, "INVALID_REPAIR_SENTENCE"):
            catalog.compile_plan(self.task, self.lookup, self.picks, repair=[3])

    def test_untagged_table_does_not_become_a_product_bank(self):
        rows = catalog.bank(self.base, [self.task], [self.table()])
        self.assertEqual(rows[0]["status"], "NO_MATCHING_MATERIAL")
        self.assertFalse((self.base / "banks").exists())

    def test_tagged_table_requires_correct_sku(self):
        wrong = self.table(product="product", sku="XL")
        self.assertEqual(catalog.bank(self.base, [self.task], [wrong])[0]["status"],
                         "NO_MATCHING_MATERIAL")
        correct = self.table("correct.json", product="product", sku="L")
        result = catalog.bank(self.base, [self.task], [correct])
        bank = rt.read(Path(result[0]["bank"]))
        self.assertEqual([v["source"] for v in bank["shots"].values()], ["a.mov"])

    def test_explicit_source_whitelist_accepts_an_untagged_table(self):
        task = {**self.task, "material_sources": [str(self.media / "a.mov")]}
        result = catalog.bank(self.base, [task], [self.table()])
        self.assertEqual(result[0]["count"], 1)

    def test_historical_queue_confirms_exact_product_and_sku(self):
        history = self.base / "history"
        table = history / "work/products/a/shot_candidates.json"
        rt.save(table, {"shots": [dict(video=str(self.media / "a.mov"), source_start=0, source_end=4)]})
        rt.save(history / "queue.json", [self.task])
        self.assertEqual(catalog.bank(self.base, [self.task], [table])[0]["count"], 1)
        other = {**self.task, "sku": "XL"}
        self.assertEqual(catalog.bank(self.base, [other], [table])[0]["status"], "NO_MATCHING_MATERIAL")

    def test_mixed_historical_root_requires_an_explicit_whitelist(self):
        history = self.base / "history"
        table = history / "work/products/a/shot_candidates.json"
        rt.save(table, {"shots": [dict(video=str(self.media / "a.mov"), source_start=0, source_end=4)]})
        rt.save(history / "queue.json", [self.task, {**self.task, "record_id": "r2", "sku": "XL"}])
        self.assertEqual(catalog.bank(self.base, [self.task], [table])[0]["status"], "NO_MATCHING_MATERIAL")
        task = {**self.task, "material_sources": [str(self.media / "a.mov")]}
        self.assertEqual(catalog.bank(self.base, [task], [table])[0]["count"], 1)

    def test_reject_path_traversal_and_outside_root(self):
        table = self.table(product="product", sku="L")
        doc = rt.read(table)
        doc["shots"] += [dict(video=str(self.media / ".." / "outside.mov"), source_start=0, source_end=1),
                         dict(video=str(self.base / "outside.mov"), source_start=0, source_end=1)]
        rt.save(table, doc, replace=True)
        bank_path = Path(catalog.bank(self.base, [self.task], [table])[0]["bank"])
        self.assertEqual(len(rt.read(bank_path)["shots"]), 1)

    def test_real_dispatch_checks_source_exists_and_hash(self):
        (self.media / "a.mov").write_bytes(b"media")
        task = {**self.task, "material_sources": [str(self.media / "a.mov")]}
        lookup = {**self.lookup, "shots": {"a": {**self.lookup["shots"]["a"], "source_sha256": "0" * 64}}}
        rt.save(self.base / "banks" / (rt.digest(catalog.identity(task)) + ".json"), lookup)
        rt.save(self.base / "picks/r1.json", self.picks)
        with self.assertRaisesRegex(ValueError, "SOURCE_CHANGED"):
            catalog.prepare(self.base, [task], [], True)
        self.assertEqual(len(catalog.prepare(self.base, [task], [], False)), 1)

    def test_historical_order_cannot_be_reinitialized(self):
        root = self.base / "state/packages" / ("a" * 64)
        root.mkdir(parents=True)
        batch = self.base / "batch"
        batch.mkdir()
        rt.save(batch / "weipin-runtime.json", {})
        with patch.object(rt, "STATE", self.base / "state"):
            with self.assertRaisesRegex(ValueError, "USE_ORIGINAL_BATCH"):
                rt.pin(batch, [self.task], root)

    def test_init_rejects_partial_selection_before_snapshot(self):
        order_file = self.base / "orders.json"
        rt.save(order_file, [self.task])
        with patch("tools.catalog_bot.runtime.snapshot") as snapshot:
            with self.assertRaisesRegex(ValueError, "INIT_REQUIRES_ALL_ORDERS"):
                main(["init", str(self.base / "new"), "--orders", str(order_file), "--record", "missing"])
            snapshot.assert_not_called()

    def test_malformed_active_runtime_is_rejected(self):
        rt.save(self.base / rt.ACTIVE, {})
        with patch.object(rt, "HOST", self.base):
            with self.assertRaisesRegex(ValueError, "HOST_ROUTE_DRIFT"):
                rt.routes(self.base)

    def test_pin_binds_orders_root_and_snapshot_metadata(self):
        state = self.base / "state"
        root = state / "packages" / ("a" * 64)
        for name in (rt.ACTIVE, rt.ROUTES, rt.LEGACY, "release-manifest.json"):
            rt.save(root / name, {})
        batch = self.base / "batch"
        with patch.object(rt, "STATE", state), patch.object(rt, "HOST", self.base), \
                patch.object(rt, "CONFIG", self.base / "config.ps1"), patch.object(rt, "verify"), \
                patch.object(rt, "routes"):
            rt.pin(batch, [self.task], root)
            self.assertEqual(rt.load(batch)[0], root)
            with self.assertRaisesRegex(ValueError, "USE_ORIGINAL_BATCH"):
                rt.pin(batch, [self.task], root)
            rt.save(batch / rt.ORDERS, [{**self.task, "sku": "changed"}], replace=True)
            with self.assertRaisesRegex(ValueError, "ORDERS_CHANGED"):
                rt.load(batch)

    def test_pin_and_snapshot_metadata_are_immutable(self):
        state = self.base / "state"
        root = state / "packages" / ("a" * 64)
        for name in (rt.ROUTES, "release-manifest.json"):
            rt.save(root / name, {})
        batch = self.base / "batch"
        with patch.object(rt, "STATE", state), patch.object(rt, "HOST", self.base), \
                patch.object(rt, "CONFIG", self.base / "config.ps1"), patch.object(rt, "verify"), \
                patch.object(rt, "routes"):
            rt.pin(batch, [self.task], root)
            rt.save(root / rt.ROUTES, {"changed": True}, replace=True)
            with self.assertRaisesRegex(ValueError, "PINNED_FILES_CHANGED"):
                rt.load(batch)
            data = rt.read(batch / rt.PIN)
            data["package"] = "b" * 64
            rt.save(batch / rt.PIN, data, replace=True)
            with self.assertRaisesRegex(ValueError, "BATCH_PIN_CHANGED"):
                rt.load(batch)

    def test_snapshot_runtime_change_is_rejected(self):
        root = self.base / "package"
        required = {rt.ENTRY, rt.REF, rt.REVIEW, "uv.lock", "tools/workflow/grouped.py",
                    "tools/workflow/runtime_routes.py", "tools/catalog_bot/__main__.py",
                    "tools/catalog_bot/__init__.py", "tools/catalog_bot/runtime.py", "tools/catalog_bot/catalog.py",
                    "tools/catalog_bot/report.py",
                    "tools/catalog_bot/config.ps1", *rt.SKILLS.values()}
        rt.save(root / "release-manifest.json", {"file_count": len(required),
                "files": [{"path": name} for name in required]})
        with patch.object(rt, "package_identity", return_value="b" * 64):
            with self.assertRaisesRegex(ValueError, "PACKAGE_DRIFT"):
                rt.verify(root, "a" * 64)

    def test_incomplete_snapshot_rejects_missing_report_module(self):
        root = self.base / "package"
        required = {rt.ENTRY, rt.REF, rt.REVIEW, "uv.lock", "tools/workflow/grouped.py",
                    "tools/workflow/runtime_routes.py", "tools/catalog_bot/__main__.py",
                    "tools/catalog_bot/__init__.py", "tools/catalog_bot/runtime.py", "tools/catalog_bot/catalog.py",
                    "tools/catalog_bot/config.ps1", *rt.SKILLS.values()}
        rt.save(root / "release-manifest.json", {"file_count": len(required),
                "files": [{"path": name} for name in required]})
        with self.assertRaisesRegex(ValueError, "INCOMPLETE_RELEASE_REBUILD_MANIFEST"):
            rt.verify(root)

    def test_old_registered_order_cannot_be_rebound_to_a_new_batch(self):
        import hashlib
        import json
        key = hashlib.sha256(json.dumps(["table1", "r1"]).encode()).hexdigest()
        old_work = self.base / "old/work"
        old_drafts = self.base / "old/drafts"
        prior = {"work": str(old_work), "draft_root": str(old_drafts),
                 "task_digest": hashlib.sha256(json.dumps(["t1"]).encode()).hexdigest()}
        rt.save(self.base / rt.LEGACY, {key: prior})
        cfg = {"orders": {}, "registry": str(self.base)}
        with patch.object(rt, "HOST", self.base), patch.object(rt, "routes", return_value=({}, cfg)):
            with self.assertRaisesRegex(ValueError, "LEGACY_ORDER_USE_ORIGINAL_RUN"):
                rt.admit(self.base, self.base / "new", [self.task])
            rt.admit(self.base, self.base / "old", [self.task])

    def test_paused_registered_order_stays_blocked(self):
        key = __import__("hashlib").sha256(__import__("json").dumps(["table1", "r1"]).encode()).hexdigest()
        cfg = {"orders": {key: {"state": "hold"}}, "registry": str(self.base)}
        with patch.object(rt, "routes", return_value=({}, cfg)):
            with self.assertRaisesRegex(ValueError, "REGISTERED_ORDER_USE_ORIGINAL_RUN"):
                rt.admit(self.base, self.base, [self.task])

    def test_fresh_local_prepares_drafts_only_after_preflight(self):
        drafts = self.base / "drafts"
        observations = []

        def dispatch(root, batch, path, queue, stage, dry):
            observations.append((dry, drafts.is_dir()))
            return {}

        with (patch.object(catalog, "prepare", return_value=[self.task]),
              patch.object(rt, "dispatch", side_effect=dispatch),
              patch.object(rt, "load"), patch("tools.catalog_bot.__main__.describe", return_value={}),
              patch("tools.catalog_bot.__main__._output")):
            for action in ("check", "local"):
                _operate(SimpleNamespace(action=action, repair=[]), self.base, self.base, [self.task], "local")
        self.assertEqual(observations, [(True, False), (True, False), (False, True)])

    def test_ship_requires_formal_mode_and_current_local_pass(self):
        task = {**self.task, "delivery_mode": "formal"}
        with self.assertRaisesRegex(ValueError, "PREVIEW_CANNOT_SHIP"):
            rt.delivery_guard([{**task, "delivery_mode": "preview"}], "ship")
        with self.assertRaisesRegex(ValueError, "LOCAL_PASS_REQUIRED"):
            rt.delivery_guard([task], "ship", {"tasks": [{"stage": "build"}]})
        with (patch("tools.catalog_bot.catalog.prepare", return_value=[task]),
              patch("tools.catalog_bot.runtime.dispatch", return_value={"tasks": [{"stage":"delivery"}]}) as dispatch,
              patch("tools.catalog_bot.__main__.describe", return_value={"historical_qc":"PASS"}) as describe):
            with self.assertRaisesRegex(ValueError, "LOCAL_PASS_REQUIRED"):
                _operate(SimpleNamespace(action="ship", repair=[]), self.base, self.base, [task], "ship")
            describe.assert_called_once()
            self.assertTrue(dispatch.call_args.args[-1])

    def test_old_frozen_snapshot_cannot_be_executed(self):
        root = self.base / "old"
        rt.save(root / "release-manifest.json", {"files": [{"path": "tools/acceptance/agent_cut_qc.py"}]})
        self.assertFalse(rt.safe_runtime(root))
        with patch("tools.catalog_bot.runtime.load", return_value=(root, [self.task])), \
             patch("tools.catalog_bot.__main__._frozen_call") as execute:
            with self.assertRaisesRegex(ValueError, "OLD_RUNTIME_DISABLED"):
                main(["local", str(self.base / "batch")])
            execute.assert_not_called()




    def test_status_uses_the_frozen_independent_review(self):
        folder = self.base / "work/r1"
        report = folder / "report/draft/catalog_agent_qc.json"
        rt.save(report, {"status": "FAIL", "sentences": [{"status": "FAIL", "review": {"index": 2}}]})
        rt.save(folder / "done.json", {"record_id": "r1", "run_id": "run", "qc_reports": [{"report": str(report)}]})
        rt.save(folder / "eval/active_contract.json", {"runtime": {"package_sha256": "abc"}, "run_id": "run"})
        result = describe(self.base, "r1", "abc")
        self.assertEqual((result["qc"], result["qc_reason"], result["historical_qc"]),
                         ("UNCERTIFIED", "NO_CURRENT_REVIEW", "FAIL"))
        self.assertEqual(result["issues"][0]["index"], 2)
        with self.assertRaisesRegex(ValueError, "FROZEN_RUNTIME_DRIFT"):
            describe(self.base, "r1", "other")


if __name__ == "__main__":
    unittest.main()
