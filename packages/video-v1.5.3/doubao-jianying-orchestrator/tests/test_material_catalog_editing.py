import json
import os
from unittest import mock

from test_material_preparation_recovery import _ProductBase, material_cache, shot_analyzer, vision
from orchestrator.selection import ai_editor, edit_history, usage_ledger
from orchestrator.vision import material_catalog


class CatalogTests(_ProductBase):
    def test_two_scripts_share_empty_scene_and_incomplete_action(self):
        first = material_catalog.inputs({**self.manifest, "full_script": "first private script"})
        second = material_catalog.inputs({**self.manifest, "full_script": "second private script"})
        self.assertEqual(first, second)
        def observe(sheet, prompt, output, **kwargs):
            self.assertNotIn("private script", prompt)
            self.assertNotIn("action_complete", prompt)
            rows = [{"shot_id": f"source_{i:03}_shot_001", "description": desc, "visual_tags": [desc],
                     "confidence": 0.8, "action_segments": [], "result": None}
                    for i, desc in enumerate(["空椅", "手刚碰到封口，结果看不清"], 1)
                    if f"source_{i:03}_shot_001" in prompt]
            response = {"shots": rows}
            kwargs["validator"](response)
            return True, json.dumps(response)
        with mock.patch.object(shot_analyzer, "analyze_manifest", side_effect=self.raw), \
                mock.patch.object(vision, "_sample_frames", return_value=[
                    {"path": str(self.frame), "timestamp": 1.0, "suffix": "t1"}]), \
                mock.patch.object(vision, "_orientation", return_value="portrait"), \
                mock.patch.object(vision, "_write_sheet", return_value=True), \
                mock.patch.object(vision, "_run_vision_with_retry", side_effect=observe) as call:
            cold = material_cache.analyze_product(first, self.root, self.root / "cold")
            call.reset_mock()
            warm = material_cache.analyze_product(second, self.root, self.root / "warm")
            call.assert_not_called()
        for report in (cold, warm):
            self.assertTrue(report["ok"], report.get("pending_items"))
            self.assertEqual(len(report["shots"]), 2)
            for shot in report["shots"]:
                self.assertFalse(vision.needs_vision(shot))
                self.assertNotIn("action_complete", shot)
                self.assertNotIn("role", shot)

    def test_only_visible_history_and_actual_overlap_reaches_editor(self):
        self.stack.enter_context(mock.patch.dict(os.environ, {"JY_WORK_ROOT": str(self.root)}))
        manifest = {**self.manifest, "batch_id": "A", "record_id": "one",
                    "usage_ledger_path": str(self.root / ".cache" / "pool.json")}
        video = str(self.videos[0])
        cut = {"video": video, "source_start": 1, "source_end": 2}
        def record(draft, **kw):
            usage_ledger.record({**manifest, "draft_name": draft, **kw}, [], placed_cuts=[cut])
        record("delivered", batch_id="old")
        receipt = self.root / "one" / "done.json"
        receipt.parent.mkdir()
        receipt.write_text(json.dumps({"distribution_status": "VERIFIED",
            "distribution_receipts": [{"draft_name":"delivered", "distribution_verified":True}]}))
        record("other same batch", record_id="two")
        record("old preview", batch_id="old")
        record("current")
        usage_ledger.record({**manifest, "draft_name":"reserved"}, [cut], reserved=True)
        query = {**manifest, "draft_name":"current", "usage_ledger_path":str(self.root / ".cache" / "newpool.json")}
        shots = [{"video":video, "shot_id":s, "source_start":a, "source_end":b}
                 for s,a,b in [("overlap",0,2), ("other",2,4)]]
        used = edit_history.candidate_history(query, shots)
        self.assertEqual(used, {"overlap":[{"start_us":1000000, "end_us":2000000,
                                           "opening":2, "batch_drafts":1, "delivered":1}]})
        usage_ledger.record({**manifest, "draft_name":"other same batch"}, [], placed_cuts=[])
        self.assertNotIn("batch_drafts", edit_history.candidate_history(query, shots)["overlap"][0])

    def test_requested_review_uses_only_the_named_source_window(self):
        shot = {"video": str(self.videos[0]), "source_start": 3.0, "source_end": 9.0}
        known = {"one": shot, "two": shot}
        result = ai_editor._requested_displays([
            {"shot_id": "unknown"}, {"shot_id": "two", "start_us": 0, "end_us": 4_000_000},
            {"shot_id": "one", "start_us": 5_000_000, "end_us": 7_500_000}], known)
        self.assertEqual(result, {"one": {**shot, "source_start": 5.0, "source_end": 7.5}})
        self.assertEqual(shot["source_start"], 3.0)

    def test_delivered_legacy_windows_survive_a_material_pool_change(self):
        self.stack.enter_context(mock.patch.dict(os.environ, {"JY_WORK_ROOT": str(self.root)}))
        folder = self.root / ".cache"
        folder.mkdir()
        record = self.root / "earlier"
        record.mkdir()
        (record / "task.json").write_text(json.dumps({"manifest": self.manifest}))
        (record / "done.json").write_text(json.dumps({"distribution_status": "VERIFIED",
            "distribution_receipts": [{"draft_name": "earlier draft", "distribution_verified": True}]}))
        window = {"video": str(self.videos[0]), "start_us": 200_000, "end_us": 800_000}
        (folder / "shot_usage_oldpool.json").write_text(json.dumps({"shots": {"scene": [
            {"task": "earlier", "draft": "earlier draft", "windows": [window]}]}}))
        manifest = {**self.manifest, "usage_ledger_path": str(folder / "shot_usage_newpool.json")}
        shots = [{"shot_id": "s1", "video": window["video"], "source_start": 0, "source_end": 2}]
        self.assertEqual(edit_history.candidate_history(manifest, shots),
                         {"s1": [{"start_us": 200_000, "end_us": 800_000, "delivered": 1}]})
        self.assertEqual(edit_history.candidate_history({**manifest, "product_id":"other"}, shots), {})
