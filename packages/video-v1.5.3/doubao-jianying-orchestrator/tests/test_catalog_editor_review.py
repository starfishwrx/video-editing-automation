"""Regression coverage for duration-fitted catalog selection and preview status."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import ai_editor_contract as contract
from orchestrator.selection import ai_editor, catalog_editor, catalog_planning, catalog_review
from orchestrator.vision import window_catalog


class CatalogReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        video = self.root / "source.mp4"
        video.write_bytes(b"fixture")
        raw = {"sources": [str(video)],
               "shots": [{"shot_id": "s", "video": str(video), "source_start": 0, "source_end": 6}]}
        observation = {"facts": [{"first": 1, "last": 2, "view": "包装",
            "before": "包装在桌面", "action": "手抬起包装", "after": "包装离开桌面",
            "continuity": "可见", "limits": "", "label": "", "confidence": .9}], "unknown": ""}
        view = {"sheet": self.root / "fixture.jpg", "times": [1.5, 1.7, 2.1]}
        with mock.patch.object(window_catalog.evidence_store, "identity", side_effect=contract.file_sha256), \
                mock.patch.object(ai_editor, "_review_media", return_value=view), \
                mock.patch.object(ai_editor, "_call", return_value=observation):
            self.table = window_catalog.publish(raw, self.root / "ingest", {"product": "test"})
        self.manifest = {"product": "test", "delivery_mode": "preview", "tail_pad_s": 0,
            "segments": [{"text": "抬起包装并展示标识", "audio_duration_us": 1200000}]}

    def run_selection(self, relation, indices, omit_duration=False, reviewed_supports=None):
        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point",
                                   "claims": ["抬起包装", "展示标识"]}]}
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            option = next(o for o in payload["options"] if any(w[0] == 1 for w in o["full_windows"]))
            part = {"option_id": option["id"], "claim_indices": indices}
            if not omit_duration:
                part["audio_us"] = 1200000
            return {"rows": [{"index": 1, "kind": "selling_point", "relation": relation,
                    "reason": "镜头中手抬起包装", "context_evidence": [], "parts": [part]}]}
        supports = ["抬起包装"] if reviewed_supports is None else reviewed_supports
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={
                    1: {"supports": supports, "reason": "对照当前选中的画面"}}):
            return catalog_editor.match(self.manifest, self.table, self.root / "result")

    def test_one_supported_claim_keeps_partial_match_success(self):
        result = self.run_selection("partial", [1])
        self.assertTrue(result["ok"], result["pending_items"])
        row = result["review_rows"][0]
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["missing"], ["展示标识"])
        self.assertEqual([p["text"] for p in row["segment"]["uncovered_selling_points"]], ["展示标识"])
        self.assertTrue(contract.validate_segment_receipt(row["segment"], index=1,
                                                         manifest=result["manifest"])["ok"])

    def test_single_full_sentence_uses_audio_duration_when_omitted(self):
        result = self.run_selection("partial", [1], omit_duration=True)
        self.assertTrue(result["ok"], result["pending_items"])
        self.assertEqual(result["review_rows"][0]["segment"]["audio_duration_us"], 1200000)

    def test_rejected_proposed_claim_remains_picture_and_cannot_be_promoted(self):
        result = self.run_selection("partial", [1], reviewed_supports=[])
        self.assertFalse(result["ok"])
        row = result["review_rows"][0]
        self.assertEqual(row["status"], "illustration")
        self.assertEqual(row["missing"], ["抬起包装", "展示标识"])
        self.assertTrue(row["segment"]["preview_only"])
        self.assertIn("独立文字复核", row["reason"])

    def test_review_reduces_two_proposed_claims_without_losing_supported_one(self):
        result = self.run_selection("direct", [1, 2], reviewed_supports=["抬起包装"])
        self.assertTrue(result["ok"], result["pending_items"])
        row = result["review_rows"][0]
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["missing"], ["展示标识"])
        self.assertEqual(row["segment"]["ai_selection"]["supported_point_ids"], ["p1"])

    def test_review_cannot_add_an_unproposed_claim(self):
        result = self.run_selection("partial", [1], reviewed_supports=["抬起包装", "展示标识"])
        self.assertTrue(result["ok"], result["pending_items"])
        self.assertEqual(result["review_rows"][0]["missing"], ["展示标识"])

    def test_full_and_multi_part_feasibility_keeps_complete_fact(self):
        line = {"index": 1, "text": "抬起包装", "audio_us": 60000}
        self.assertEqual(catalog_planning.options([line], self.table, self.manifest)[1], [])
        line["audio_us"] = 8000000
        choices = catalog_planning.options([line], self.table, self.manifest)[1]
        self.assertTrue(choices)
        self.assertTrue(all(choice["full_window_us"] is None for choice in choices))
        self.assertTrue(all(choice["min_audio_us"] > 0 for choice in choices))

    def test_bad_option_only_repairs_its_own_row(self):
        self.manifest["segments"].append({"text": "继续展示", "audio_duration_us": 1000000})
        calls = []
        def model(prompt, path):
            calls.append(path.name)
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装"]},
                                  {"index": 2, "kind": "hook", "claims": []}]}
            if path.name == "plan-0.json":
                payload = json.loads(prompt.rsplit("\n", 1)[-1])
                option = next(o for o in payload["options"] if any(w[0] == 1 for w in o["full_windows"]))
                return {"rows": [
                    {"index": 1, "kind": "selling_point", "relation": "direct", "reason": "抬起",
                     "parts": [{"option_id": option["id"], "claim_indices": [1]}]},
                    {"index": 2, "kind": "hook", "relation": "direct", "reason": "展示",
                     "parts": [{"option_id": "not-available", "claim_indices": []}]}]}
            self.assertTrue(path.name.startswith("repair-2-"), path.name)
            self.assertIn("CATALOG_UNKNOWN_OPTION:2:not-available", prompt)
            self.assertIn("selected_neighbors", prompt)
            return {"rows": [{"index": 2, "kind": "hook", "relation": "gap",
                              "reason": "当前候选不适合", "parts": []}]}
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={
                    1: {"supports": ["抬起包装"], "reason": "确有抬起动作"}}):
            result = catalog_editor.match(self.manifest, self.table, self.root / "result")
        self.assertFalse(result["ok"])
        self.assertEqual([row["status"] for row in result["review_rows"]], ["selected", "gap"])
        self.assertEqual(len([name for name in calls if name.startswith("repair-")]), 1)

    def test_separated_observations_can_share_one_window_without_bridging(self):
        table = copy.deepcopy(self.table)
        first = table["shots"][0]["facts"][0]
        second = {**first, "start_us": 2200000, "last_frame_us": 2300000, "end_us": 2300001,
                  "action": "标称可见"}
        table["shots"][0]["facts"].append(second)
        line = {"index": 1, "text": "包装", "audio_us": 1200000}
        choices = catalog_planning.options([line], table, self.manifest)[1]
        combined = [choice for choice in choices if choice["facts"] == ["s/1", "s/2"]]
        self.assertTrue(combined)
        self.assertIsNotNone(combined[0]["full_window_us"])
        self.assertGreater(second["start_us"] - first["end_us"], 33333)

    def test_retrieval_retains_feasible_label_observations(self):
        inventory = [{"shot": "a", "facts": [{"id": "a/1", "label": ""},
                                               {"id": "a/2", "label": "规格"}]}]
        menu = [{**inventory[0], "facts": [inventory[0]["facts"][0]]}]
        retained = catalog_planning.preserve_labels(menu, inventory)
        self.assertEqual(catalog_planning.ids_in_menu(retained), {"a/1", "a/2"})

    def test_repeated_window_repairs_display_before_supported_and_cited_row(self):
        selected = {1: {"ai_selection": {"sentence_kind": "hook", "supported_point_ids": []}},
                    3: {"ai_selection": {"sentence_kind": "selling_point", "supported_point_ids": ["p1"]}},
                    4: {"ai_selection": {"context_evidence": [{"index": 3, "fact_ids": ["s/1"]}]}}}
        error = ["AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2"]
        self.assertEqual(catalog_editor._conflict_targets(error, selected, {}), {1})
        self.assertEqual(catalog_editor._conflict_targets(error, selected, {1: selected[1]}), {3})

    def test_pair_repair_offers_only_compatible_pairs_and_preserves_other_conflict(self):
        def segment(index, video, ids):
            return {"index": index, "text": str(index), "video": video,
                    "ai_selection": {"window_us": {"start": 0, "end": 1200000},
                                     "catalog_reference": {"facts": [{"id": fid} for fid in ids]}}}
        selected = {1: segment(1, "a.mp4", ["a/1"]), 2: segment(2, "a.mp4", ["a/2"]),
                    3: segment(3, "c.mp4", ["c/1"]), 4: segment(4, "c.mp4", ["c/2"])}
        evidence = {fid: ({"video": source}, {}) for fid, source in
                    [("a/1", "a.mp4"), ("a/2", "a.mp4"), ("b/1", "b.mp4")]}
        def option(option_id, shot, facts):
            return {"id": option_id, "shot": shot, "facts": facts, "min_audio_us": 100000,
                    "full_window_us": {"start": 0, "end": 1200000}}
        options = {1: [option("group", "a", ["a/1", "a/2"])],
                   2: [option("overlap", "a", ["a/2"]), option("other", "b", ["b/1"])]}
        lines = {index: ({"index": index, "text": str(index), "kind": "selling_point",
                          "claims": ["claim"], "audio_us": 1200000}, {}) for index in (1, 2)}
        after = {1: segment(1, "a.mp4", ["a/1", "a/2"]), 2: segment(2, "b.mp4", ["b/1"])}
        def sequence(segments, **kwargs):
            if len(catalog_editor._chosen_fact_ids(segments[0])) == 2:
                return ["AI_EDITOR_REPEATED_SOURCE_WINDOW:3:4"]
            return ["AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2", "AI_EDITOR_REPEATED_SOURCE_WINDOW:3:4"]
        def model(prompt, path):
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            self.assertEqual(payload["feasible_pairs"], [
                {"pair_id": "p1", "left_option_id": "group", "right_option_id": "other",
                 "left_facts_in_original_line": ["a/1"], "right_facts_in_original_line": []}])
            self.assertEqual(list(payload["facts"]), sorted(payload["facts"]))
            return {"pair_id": "p1", "rows": [
                {"index": 1, "claim_indices": [1], "reason": "合并"},
                {"index": 2, "claim_indices": [1], "reason": "另一个来源"}]}
        def assemble(raw, line, *_args):
            return raw, after[line["index"]], None
        with mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_editor, "_one_row", side_effect=assemble), \
                mock.patch.object(contract, "sequence_errors_all", side_effect=sequence), \
                mock.patch.object(contract, "validate_context_evidence", return_value={"ok": True, "reasons": []}):
            result = catalog_editor._repair_pair((1, 2), lines, options, evidence, selected,
                                                  {}, {}, self.root, {})
        self.assertIsNotNone(result)
        self.assertEqual(catalog_editor._chosen_fact_ids(result[1][1]), {"a/1", "a/2"})

    def test_legacy_shape_does_not_bypass_placed_review(self):
        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装"]}]}
            return {"rows": [{"index": 1, "kind": "selling_point", "reason": "抬起",
                    "missing": [], "parts": [{"facts": ["s/1"], "supports": ["抬起包装"],
                                               "audio_us": 1200000}]}]}
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={
                    1: {"supports": [], "reason": "看不到结果"}}):
            result = catalog_editor.match(self.manifest, self.table, self.root / "result")
        self.assertFalse(result["ok"])
        self.assertEqual(result["review_rows"][0]["status"], "illustration")

    def test_gap_repair_uses_available_picture_as_illustration(self):
        calls = []
        def model(prompt, path):
            calls.append(path.name)
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装"]}]}
            if path.name == "plan-0.json":
                return {"rows": [{"index": 1, "kind": "selling_point", "relation": "gap",
                                  "reason": "没有足够证据", "parts": []}]}
            self.assertTrue(path.name.startswith("repair-1-"))
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            choice = next(option for option in payload["options"] if option["full_window_us"])
            return {"rows": [{"index": 1, "kind": "selling_point", "relation": "illustration",
                    "reason": "可见包装", "parts": [{"option_id": choice["id"], "claim_indices": []}]}]}
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={}):
            result = catalog_editor.match(self.manifest, self.table, self.root / "result")
        self.assertFalse(result["ok"])
        self.assertEqual(result["review_rows"][0]["status"], "illustration")
        self.assertEqual(result["review_rows"][0]["missing"], ["抬起包装"])
        self.assertEqual(len([name for name in calls if name.startswith("repair-")]), 1)

    def test_multi_shot_preserves_both_windows_and_audio_allocation(self):
        table = copy.deepcopy(self.table)
        video = self.root / "second.mp4"
        video.write_bytes(b"second-fixture")
        second = copy.deepcopy(table["shots"][0])
        second.update(shot_id="t", video=str(video.resolve()), source_identity=contract.source_identity(str(video)),
                      source_sha256=contract.file_sha256(video))
        table["shots"].append(second)
        table["sources"].append(str(video.resolve()))
        table["catalog_id"] = contract.digest({k: v for k, v in table.items() if k != "catalog_id"})
        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装"]}]}
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            first = next(o for o in payload["options"] if o["shot"] == "s" and o["min_audio_us"] <= 600000)
            other = next(o for o in payload["options"] if o["shot"] == "t" and o["min_audio_us"] <= 600000)
            return {"rows": [{"index": 1, "kind": "selling_point", "relation": "direct",
                "reason": "两镜各自展示", "parts": [
                    {"option_id": first["id"], "claim_indices": [1], "audio_us": 600000},
                    {"option_id": other["id"], "claim_indices": [1], "audio_us": 600000}]}]}
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={
                    1: {"supports": ["抬起包装"], "reason": "两个切片可见"}}):
            result = catalog_editor.match(self.manifest, table, self.root / "result")
        self.assertTrue(result["ok"], result["pending_items"])
        segment = result["segments"][0]
        self.assertTrue(segment["multi_shot"])
        self.assertEqual(len(segment["span_parts"]), 2)
        self.assertEqual(sum(round(p["window_solution"]["segment_s"] * 1000000) for p in segment["span_parts"]), 1200000)

    def test_illustration_is_available_for_review_but_not_formal(self):
        result = self.run_selection("illustration", [])
        self.assertFalse(result["ok"])
        self.assertTrue(result["review_ready"])
        row = result["review_rows"][0]
        self.assertEqual(row["status"], "illustration")
        self.assertEqual(row["missing"], ["抬起包装", "展示标识"])
        self.assertTrue(row["segment"]["preview_only"])
        self.assertFalse(contract.validate_segment_receipt(row["segment"], index=1,
                                                          manifest=self.manifest)["ok"])


if __name__ == "__main__":
    unittest.main()
