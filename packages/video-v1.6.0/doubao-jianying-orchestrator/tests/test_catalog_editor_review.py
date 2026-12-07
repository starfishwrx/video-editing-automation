import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import ai_editor_contract as contract
from orchestrator.application.engine import Clip, OrchestrationEngine
from orchestrator.policy import catalog_points
from orchestrator.selection import ai_editor, catalog_editor, catalog_planning, catalog_review, timing_contract
from orchestrator.vision import window_catalog


class CatalogReviewTest(unittest.TestCase):
    def test_catalog_candidates_require_the_end_of_physical_actions(self):
        def fact(start, end, **observation):
            return {"start_us": start, "end_us": end, "last_frame_us": end - 1, **observation}

        facts = [
            fact(0, 400_000, action="捏住袋口，准备撕开", after="手还捏着封边，没有打开"),
            fact(450_000, 950_000, action="捏住封口后将外袋撕开", after="封边分开，白色内包装露出"),
            fact(1_100_000, 1_600_000, view="几片独立小包装的完整封边", action="静态展示"),
            fact(1_650_000, 1_900_000, action="开始把本体展开", action_complete=False),
        ]
        shot = {"shot_id": "package", "source_start": 0, "source_end": 2, "facts": facts}
        options = catalog_planning._shot_groups(shot, 33_333, 1_000_000)
        self.assertEqual([rows[0][0] for _, _, rows in options[0][1]], [2, 3])
        self.assertIsNone(catalog_planning.solve(shot, facts[:1], 700_000, {}, tail_pad_s=0))
        self.assertIn("individual_seal", catalog_points.fact_points(facts[2]))

    def test_unverified_generic_surface_estimate_is_not_a_closeup_target(self):
        fact = {"action": "抚摸面层", "view": "", "after": "",
                "time_basis": "historical_model_estimate_not_decoded_pts",
                "selling_point_tags": ["soft_surface"]}
        self.assertNotIn("soft_surface", catalog_points.fact_points(fact))
        self.assertIn("soft_surface", catalog_points.fact_points({**fact, "view": "白色巾体近景"}))
        self.assertIn("soft_surface", catalog_points.fact_points({
            "view": "裤型卫生巾", "action": "揉捏", "after": "产品被压缩成团"}))

    def test_repair_does_not_offer_a_reversed_adjacent_window_of_the_same_source(self):
        sha = "a" * 64
        evidence = {"s/1": ({"video": "same.mov", "source_sha256": sha}, {})}
        selected = {6: {"video": "same.mov", "ai_selection": {"time_sensitive": True,
                    "catalog_reference": {"source_sha256": sha},
                    "window_us": {"start": 3_000_000, "end": 4_000_000}}}}
        options = [
            {"id": "early", "facts": ["s/1"], "full_window_us": {"start": 1_000_000, "end": 2_000_000}},
            {"id": "later", "facts": ["s/1"], "full_window_us": {"start": 4_000_000, "end": 5_000_000}},
        ]
        available, _ = catalog_editor._repair_options(7, options, selected, evidence, {})
        self.assertEqual([option["id"] for option in available], ["later"])

    def test_waist_copy_separates_dimensions_and_continues_fit_group(self):
        copy = ("加高加宽的高弹力腰围", "160斤的肉肉公主也能放心穿", "一点也不勒腿",
                "不含荧光增白剂", "敏感肌姐妹也能放心用", "独立包装", "干净卫生")
        lines = [{"index": i, "text": text} for i, text in enumerate(copy, 1)]
        groups = catalog_points.set_visual_focus(lines, 5)
        self.assertEqual([group["indices"] for group in groups], [[1, 2]])
        self.assertEqual([line.get("visual_focus") for line in lines], [
            "waist_elasticity", "waist_elasticity", None, "fluorescence_test", "soft_surface",
            "individual_seal", "packaging_display"])
        self.assertEqual(catalog_points.literal_claims([copy[0], copy[1]]),
                         ["加高加宽", "高弹力腰围", copy[1]])

    def test_confirmed_display_retains_waist_focus_for_wearer_size_word_order(self):
        approval = {"mode": "display", "show": "拉开腰口并松手回弹"}
        copy = ("快看这5倍高弹力", "穿到170斤不成问题", "能吸很多", "肉肉也能穿",
                "新升级透气呼吸腰", "腿围也有弹力", "160斤", "量大的女生也可以用")
        lines = [{"index": i, "text": text} for i, text in enumerate(copy, 1)]
        lines[1]["approved_visual"] = approval
        groups = catalog_points.set_visual_focus(lines, 5)
        self.assertEqual([g["indices"] for g in groups], [[1, 2], [4, 5]])
        self.assertEqual([line.get("visual_focus") for line in lines], [
            "waist_elasticity", "waist_elasticity", None, "waist_elasticity", "waist_elasticity", None, None, None])
        self.assertIs(lines[1]["approved_visual"], approval)

    def test_catalog_focus_limits_waist_to_the_manual_category(self):
        choice = lambda name: {"id": name, "facts": [name], "full_window_us": {"start": 0, "end": 1_000_000}}
        evidence = {name: ({"video": name}, {"selling_point_tags": points, "confidence": confidence})
                    for name, points, confidence in (
                        ("elsewhere", ["waist_elasticity"], .97), ("manual", ["waist_elasticity"], .89),
                        ("display", [], .99))}
        table = {"selling_point_annotations": {"by_source": {"manual": {"manual_folders": ["腰腹卖点"]}}}}
        lines = [{"index": 1, "visual_focus": "waist_elasticity"}]
        options = {1: [choice(name) for name in ("elsewhere", "manual", "display")]}
        result = catalog_planning.focused_options(lines, options, evidence, table)
        self.assertEqual([o["id"] for o in result[1]], ["manual"])

    def test_waist_pair_binds_one_manual_take_and_refills_both_cues(self):
        def fact(phase, start, last):
            return {"waist_phase": phase, "start_us": start, "last_frame_us": last, "end_us": last + 1,
                    "verified_decoded_pts": True, "reviewed_visual_claims": ["waist_elasticity"],
                    "confidence": .95}

        shot = {"shot_id": "manual", "video": "manual.mov", "source_start": .4, "source_end": 5.8,
                "facts": [fact("stretch", 1_220_000, 1_850_000), fact("expanded", 3_050_000, 3_710_000)]}
        outside = {**shot, "shot_id": "outside", "video": "outside.mov"}
        table = {"shots": [outside, shot], "selling_point_annotations": {"by_source": {
            shot["video"]: {"manual_folders": ["腰腹卖点"]}}}}
        lines = [{"index": 1, "text": "加高加宽的高弹力腰围", "audio_us": 1_683_167},
                 {"index": 2, "text": "160斤的肉肉公主也能放心穿", "audio_us": 2_473_812}]
        groups = catalog_points.set_visual_focus(lines, 5)
        evidence = {f"{s['shot_id']}/{n}": (s, f) for s in table["shots"] for n, f in enumerate(s["facts"], 1)}
        options = {1: [], 2: [], 3: [{"facts": ["manual/1"]}, {"facts": ["outside/1"]}]}
        catalog_planning.focused_options(lines, options, evidence, table)
        manifest = {"tail_pad_s": .12}
        bound, = catalog_planning.bind_waist_groups(groups, lines, options, evidence, table, manifest)
        self.assertEqual(bound["source"], "manual.mov")
        windows = bound["windows"]
        self.assertEqual(windows[1]["end"], windows[2]["start"])
        self.assertEqual(windows[2]["end"] - windows[1]["start"], 4_396_979)
        self.assertEqual(options[3], [{"facts": ["outside/1"]}])
        for line, phase in zip(lines, shot["facts"]):
            index = line["index"]
            placed = catalog_planning.solve(shot, [phase], line["audio_us"], manifest, tail_pad_s=.12,
                                            source_window=windows[index])
            self.assertEqual(placed.source_start_us, windows[index]["start"])
            self.assertEqual(placed.source_end_us, windows[index]["end"])
        self.assertEqual(catalog_editor.expand_waist_refill_indices(lines, [2], table), [1, 2])
        lines[1]["approved_visual"] = {"mode": "display", "show": "能看到松手后的回弹"}
        self.assertIsNone(catalog_planning._waist_group_candidate(lines, shot, manifest))
        shot["facts"][1]["waist_phase"] = "release"
        self.assertIsNotNone(catalog_planning._waist_group_candidate(lines, shot, manifest))
        self.assertEqual(catalog_editor.expand_waist_refill_indices(lines, [2], table), [1, 2])
        missing, = catalog_planning.bind_waist_groups(groups, lines, options, evidence, table,
                                                        manifest, rejected={2: {"manual"}})
        self.assertIsNone(missing["source"])
        self.assertEqual([options[i] for i in (1, 2)], [[], []])

    def test_archive_action_window_keeps_evidence_on_reviewed_boundaries(self):
        shot = {"shot_id": "s_archive_x", "source_start": 2.2, "source_end": 4.25}
        fact = {"start_us": 2_200_000, "last_frame_us": 3_350_000, "end_us": 3_383_333}
        solved = catalog_planning.solve(shot, [fact], 1_350_000, {}, tail_pad_s=0)
        self.assertIsNotNone(solved)
        self.assertEqual(solved.source_start_us, fact["start_us"])
        self.assertGreaterEqual(solved.source_end_us, fact["end_us"])
        self.assertIsNone(catalog_planning.solve({**shot,"shot_id":"ordinary"}, [fact], 1_350_000, {}, tail_pad_s=0))

    def test_draft_timing_preserves_the_catalog_source_window(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = {"catalog_id": "catalog", "tail_pad_s": .12}
        clip = Clip(video="waist.mov", source_start=3.6, source_end=5.42, duration=1.82,
                    video_duration=12.0, raw_index=0, speed_range_override=[1., 1.], time_sensitive=True,
                    evidence_intervals=[{"start": 3.65, "end": 5.0}])
        receipt = {"basis": "catalog_window", "catalog_reference": {"catalog_id": "catalog"},
                   "window_us": {"start": 3_600_000, "end": 5_420_000}}
        engine._raw_segments = [{"ai_selection": receipt, "scene_source_start": 3.45, "scene_source_end": 8.14}]
        solution = timing_contract.solve_window(engine._timing_request(clip, 1_700_000))
        self.assertTrue(solution.ok, solution)
        self.assertEqual((solution.source_start_us, solution.source_end_us, solution.speed),
                         (3_600_000, 5_420_000, 1.))

        receipt["catalog_reference"] = {"catalog_id": "different"}
        self.assertFalse(timing_contract.solve_window(engine._timing_request(clip, 1_700_000)).ok)

    def test_chafe_uses_annotated_wrap_leg_openings(self):
        table = {"shots": [
            {"shot_id": "leg", "video": "leg.mov", "facts": [{"selling_point_tags": ["leg_edge"]}]},
            {"shot_id": "wrap", "video": "wrap.mov", "facts": [{}]},
            {"shot_id": "other", "video": "other.mov", "facts": [{}]}],
            "selling_point_annotations": {"by_source": {video: {"manual_folders": ["360°全包裹"]}
                for video in ("leg.mov", "wrap.mov")}}}
        lines = [{"index": 1, "text": "一点也不会磨腿"}, {"index": 2, "text": "面层软"}]
        choices = [{"shot": name, "facts": [f"{name}/1"], "full_window_us": {"start": 0, "end": 1200000}}
                   for name in ("leg", "wrap", "other")]
        result = catalog_planning.chafe_display_options(lines, {1: choices, 2: choices}, table)
        self.assertEqual(result[1], choices[:1])
        self.assertEqual(result[2], choices)
        self.assertIn("360°全包裹", lines[0]["visual_direction"])

    def test_timing_repair_drops_part_only_candidates_on_every_retry(self):
        line = {"index": 1, "kind": "selling_point", "text": "面层柔软", "claims": ["面层柔软"], "audio_us": 2000000}
        short = {"id": "short", "facts": ["s/1"], "shot": "s", "min_audio_us": 500000, "full_window_us": None}
        full = {"id": "full", "facts": ["f/1"], "shot": "f", "min_audio_us": 600000,
                "full_window_us": {"start": 200000, "end": 2200000}}
        other = {**full, "id": "ordinary", "facts": ["o/1"], "shot": "o"}
        previous = {"index": 1, "parts": [{"option_id": "short"}]}
        seen = []

        def build(raw, line, source, options, evidence, manifest, identity):
            if not seen:
                raise ValueError("CATALOG_EVIDENCE_DOES_NOT_FIT:1:s/1")
            if len(seen) == 1:
                raise ValueError("CATALOG_UNKNOWN_OPTION:1:short")
            return raw, {}, None

        def editor(prompt, path):
            data = json.loads(prompt.rsplit("\n", 1)[1])
            self.assertEqual([o["id"] for o in data["options"]], ["full"])
            self.assertNotIn("parts", data["previous"] or {})
            seen.append(path)
            return {"rows": [{"index": 1, "parts": [{"option_id": "full"}]}]}

        with mock.patch.object(catalog_editor, "_one_row", side_effect=build), \
                mock.patch.object(catalog_editor, "_repair_options", return_value=([short, other, full], [])), \
                mock.patch.object(contract, "sequence_errors_all", return_value=[]), \
                mock.patch.object(ai_editor, "_call", side_effect=editor):
            _, gaps, _ = catalog_editor._assemble_resilient({"rows": [previous]}, [line], [{}],
                {1: [short, other, full]}, {"o/1": ({}, {"selling_point_tags": ["soft_surface"]}),
                    "f/1": ({}, {"selling_point_tags": ["soft_surface"], "reviewed_visual_claims": ["soft_surface"]})},
                {}, {}, {}, self.root, {})
        self.assertEqual(len(seen), 2)
        self.assertEqual(gaps, [])

    def test_display_menu_spreads_sources_and_observed_times_without_dropping_proof(self):
        shots = [{"shot_id": f"{source}{i}", "video": f"root/产品展示/{source}.mov"}
                 for source in "abcde" for i in (1, 2)]
        proof = {"shot_id": "lab", "video": "root/吸水实验/lab.mov"}
        shots.insert(2, proof)
        sources = catalog_planning.display_sources(shots)
        history = {"a1": [{"start_us": 0, "end_us": 1000}]}

        def menu(record):
            task = {"record_id": record}
            ordered = catalog_planning.display_window_order(shots, sources, task, history)
            self.assertEqual(ordered[2], proof)
            choices = [{"id": f"{s['shot_id']}/{start}", "facts": [f"{s['shot_id']}/{start}"],
                        "shot": s["shot_id"], "full_window_us": {"start": start, "end": start + 100}}
                       for s in ordered for start in (0, 3000)]
            result = catalog_planning.spread_display_options({1: choices}, sources, task, history)[1]
            self.assertCountEqual(result, choices)
            self.assertEqual(result[4:6], choices[4:6])
            display = [item for item in result if item["shot"] in sources]
            first_sources = [sources[item["shot"]] for item in display[:5]]
            self.assertEqual(len(set(first_sources)), 5)
            self.assertEqual(first_sources[-1], sources["a1"])
            occupied = [item for item in display if item["shot"] == "a1"]
            self.assertEqual([item["full_window_us"]["start"] for item in occupied], [3000, 0])
            return tuple(item["id"] for item in display)

        self.assertEqual(menu("row-1"), menu("row-1"))
        self.assertGreater(len({menu(str(i))[0] for i in range(8)}), 1)

    def test_continuing_options_use_forward_windows_across_all_three_cues(self):
        def option(identifier, start, end, shot="waist"):
            return {"id": identifier, "shot": shot, "full_window_us": {"start": start, "end": end}}

        choices = {1: [option("stretch", 0, 1000)],
                   2: [option("replay", 300, 1300), option("wrong", 1000, 2000, "wrapper"),
                       option("dead-end", 1000, 1700), option("release", 1020, 2000)],
                   3: [option("hold", 2000, 3000)]}
        self.assertEqual(catalog_planning.continuing_options([1, 2, 3], choices, 20),
                         [["stretch", "release", "hold"]])
        self.assertEqual(catalog_planning.continuing_options([1, 2, 3], choices, 10), [])
        choices[2] = [option("wrong", 1000, 2000, "wrapper"), option("release", 1000, 2000, "next-window")]
        same_source = {"waist": "source-a", "next-window": "source-a", "wrapper": "source-b"}
        self.assertEqual(catalog_planning.continuing_options([1, 2, 3], choices, 0, same_source),
                         [["stretch", "release", "hold"]])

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

    def test_context_display_with_no_claim_keeps_the_picture_without_claim_evidence(self):
        self.manifest["segments"][0]["text"] = "干净卫生"

        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "product_intro", "claims": []}]}
            self.assertEqual(path.name, "plan-0.json")
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            option = next(o for o in payload["options"] if o["full_windows"])
            return {"rows": [{"index": 1, "kind": "product_intro", "relation": "context",
                              "context_evidence": [{"index": 2, "fact_ids": ["unbound"]}],
                              "reason": "承接口播",
                              "parts": [{"option_id": option["id"], "claim_indices": []}]}]}

        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model):
            result = catalog_editor.match(self.manifest, self.table, self.root / "result")
        self.assertTrue(result["ok"], result["pending_items"])
        receipt = result["segments"][0]["ai_selection"]
        self.assertEqual(receipt["supported_point_ids"], [])
        self.assertNotIn("context_evidence", receipt)

    def test_balance_during_repair_uses_catalog_picture_and_preserves_unverified_claim(self):
        claim = "柔软亲肤的棉柔面层"
        self.manifest.update(category="weipin", segments=[{"text": claim, "audio_duration_us": 1_200_000}])
        fact = self.table["shots"][0]["facts"][0]
        fact.update(selling_point_tags=["soft_surface"], reviewed_visual_claims=["soft_surface"],
                    action="用手抚摸面层")
        self.table.pop("catalog_id")
        self.table["catalog_id"] = contract.digest(self.table)
        failures = []

        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": [claim]}]}
            if path.name == "plan-0.json":
                return {"rows": [{"index": 1, "kind": "selling_point", "relation": "gap",
                                  "reason": "短窗放不下", "parts": []}]}
            failures.append(path.name)
            raise ValueError("AI_EDITOR_CALL_FAILED:vision request failed [BALANCE]")

        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model):
            result = catalog_editor.match(self.manifest, self.table, self.root / "result")
        self.assertFalse(result["ok"])
        row = result["review_rows"][0]
        self.assertEqual(row["status"], "illustration")
        self.assertEqual(row["missing"], [claim])
        self.assertIsNotNone(row["segment"])
        self.assertEqual(failures, ["repair-1-0.json"])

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

    def test_opt_in_preview_can_build_bound_illustration_with_evidence_gap(self):
        self.manifest["allow_partial_selling_points"] = True
        preview = self.run_selection("illustration", [])
        self.assertTrue(preview["ok"], preview["pending_items"])
        self.assertTrue(preview["preview_uncertified"])
        self.assertEqual(preview["pending_items"][0]["type"], "CATALOG_REVIEW_ILLUSTRATION")
        self.assertTrue(preview["manifest"]["segments"][0]["preview_only"])
        self.manifest["delivery_mode"] = "formal"
        formal = self.run_selection("illustration", [])
        self.assertFalse(formal["ok"])
        self.assertNotIn("preview_uncertified", formal)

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
            self.assertIn("CATALOG_UNKNOWN_OPTION:2", prompt)
            self.assertNotIn("not-available", prompt)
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

    def test_same_content_at_different_paths_is_an_overlapping_window(self):
        sha = "a" * 64
        def segment(index, path, start, end, digest=sha):
            return {"index": index, "video": path, "ai_selection": {
                "video": path, "window_us": {"start": start, "end": end}, "time_sensitive": True,
                "catalog_reference": {"source_sha256": digest}}}
        first = segment(1, "C:/pool/a.mov", 1000000, 2000000)
        alias = segment(2, "D:/copy/b.mov", 1500000, 2300000)
        self.assertIn("AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2",
                      contract.sequence_errors_all([first, alias]))
        next_phase = segment(2, "D:/copy/b.mov", 2000000, 2800000)
        self.assertEqual(contract.sequence_errors_all([first, next_phase]), [])
        unrelated = segment(2, "D:/copy/b.mov", 1500000, 2300000, "b" * 64)
        self.assertEqual(contract.sequence_errors_all([first, unrelated]), [])

    def test_repair_menu_rejects_overlapping_sha_alias_but_keeps_next_phase(self):
        sha = "a" * 64
        selected = {1: {"video": "C:/pool/a.mov", "ai_selection": {
            "window_us": {"start": 1000000, "end": 2000000},
            "catalog_reference": {"source_sha256": sha}}}}
        evidence = {"alias/1": ({"video": "D:/copy/b.mov", "source_sha256": sha}, {})}
        options = [{"id": "overlap", "facts": ["alias/1"], "full_window_us": {"start": 1500000, "end": 2300000}},
                   {"id": "next", "facts": ["alias/1"], "full_window_us": {"start": 2000000, "end": 2800000}}]
        accepted, occupied = catalog_editor._repair_options(2, options, selected, evidence, {})
        self.assertEqual([option["id"] for option in accepted], ["next"])
        self.assertEqual(occupied[0]["source_sha256"], sha)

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
        second["facts"][0].update(before="包装已被拿起", action="包装转向展示标识", after="标识可见")
        table["shots"].append(second)
        table["sources"].append(str(video.resolve()))
        table["catalog_id"] = contract.digest({k: v for k, v in table.items() if k != "catalog_id"})
        def model(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装", "展示标识"]}]}
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            if path.name == "whole-film-displays.json":
                self.assertEqual([cut["id"] for cut in payload], ["1.1", "1.2"])
                self.assertEqual([cut["source"] for cut in payload], ["s", "t"])
                self.assertEqual(payload[1]["facts"][0]["action"], "包装转向展示标识")
                return {"pairs": []}
            first = next(o for o in payload["options"] if o["shot"] == "s" and o["min_audio_us"] <= 600000)
            other = next(o for o in payload["options"] if o["shot"] == "t" and o["min_audio_us"] <= 600000)
            return {"rows": [{"index": 1, "kind": "selling_point", "relation": "direct",
                "reason": "两镜各自展示", "parts": [
                    {"option_id": first["id"], "claim_indices": [1], "audio_us": 600000},
                    {"option_id": other["id"], "claim_indices": [2], "audio_us": 600000}]}]}
        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={
                    1: {"supports": ["抬起包装", "展示标识"], "reason": "两个切片分别展示"}}):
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

    def _run_repetition_selection(self, *, replacement="u", first_review=None, second_review=None):
        table = copy.deepcopy(self.table)
        for shot_id, action in (("t", "另一角度手持包装"), ("u", "打开包装取出内包")):
            video = self.root / (shot_id + ".mp4")
            video.write_bytes(shot_id.encode())
            shot = copy.deepcopy(table["shots"][0])
            shot.update(shot_id=shot_id, video=str(video.resolve()),
                        source_identity=contract.source_identity(str(video)), source_sha256=contract.file_sha256(video))
            shot["facts"][0]["action"] = action
            table["shots"].append(shot)
            table["sources"].append(str(video.resolve()))
        table["catalog_id"] = contract.digest({k: v for k, v in table.items() if k != "catalog_id"})
        self.manifest["segments"] = [{"text": "看看这款", "audio_duration_us": 1200000},
                                     {"text": "继续看", "audio_duration_us": 1200000}]
        calls = []
        repeated = {"pairs": [{"keep": "1.1", "reconsider": "2.1", "reason": "两镜都手持包装"}]}

        def model(prompt, path):
            calls.append((path.parent.name, path.name))
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "hook", "claims": []},
                                  {"index": 2, "kind": "hook", "claims": []}]}
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            if path.name == "plan-0.json":
                def selection(index, shot):
                    option = next(o for o in payload["options"] if o["shot"] == shot
                                  and any(w[0] == index for w in o["full_windows"]))
                    return {"index": index, "kind": "hook", "relation": "direct", "reason": "商品展示",
                            "parts": [{"option_id": option["id"], "claim_indices": []}]}
                return {"rows": [selection(1, "s"), selection(2, "t")]}
            if path.name == "whole-film-displays.json":
                if path.parent.name == "after-replacement":
                    self.assertEqual([part["source"] for part in payload], ["s", replacement])
                    return {"pairs": []} if second_review is None else second_review
                self.assertEqual([part["source"] for part in payload], ["s", "t"])
                return repeated if first_review is None else first_review
            if path.name == "replace-display-2.json":
                self.assertEqual(payload["failure"]["visual_repetition"][0]["reconsider"], "2.1")
                self.assertEqual([row["index"] for row in payload["failure"]["placed_film"]], [1, 2])
                options = payload["options"]
                option_id = (next((o["id"] for o in options if o["shot"] == replacement and o["full_window_us"]),
                                  "not-an-option") if replacement != "unknown" else "not-an-option")
                return {"rows": [{"index": 2, "kind": "hook", "relation": "direct", "reason": "不同动作",
                                  "parts": [{"option_id": option_id, "claim_indices": []}]}]}
            self.fail("unexpected model call " + str(path))

        with mock.patch.object(ai_editor, "_editor_model", return_value="unit-test"), \
                mock.patch.object(ai_editor, "_call", side_effect=model), \
                mock.patch.object(catalog_review, "evaluate", return_value={}):
            result = catalog_editor.match(self.manifest, table, self.root / "repetition-result")
        return result, calls

    def test_repeated_display_is_replaced_once_then_reviewed_again(self):
        result, calls = self._run_repetition_selection()
        self.assertTrue(result["ok"], result["pending_items"])
        self.assertEqual([row["shot_id"] for row in result["segments"]], ["s", "u"])
        self.assertEqual(result["visual_repetition_review"], [])
        self.assertEqual(sum(name == "replace-display-2.json" for _, name in calls), 1)
        self.assertEqual(sum(name == "whole-film-displays.json" for _, name in calls), 2)
        self.assertIn(("after-replacement", "whole-film-displays.json"), calls)

    def test_bad_replacement_cannot_clear_original_repetition(self):
        result, calls = self._run_repetition_selection(replacement="unknown")
        self.assertFalse(result["ok"])
        self.assertIn("CATALOG_REPEATED_VISUAL_ACTION", [item["type"] for item in result["pending_items"]])
        self.assertEqual([row["segment"]["shot_id"] for row in result["review_rows"]], ["s", "t"])
        self.assertNotIn(("after-replacement", "whole-film-displays.json"), calls)

    def test_reselecting_the_identical_cut_cannot_clear_repetition(self):
        result, calls = self._run_repetition_selection(replacement="t")
        self.assertFalse(result["ok"])
        self.assertIn("CATALOG_REPEATED_VISUAL_ACTION", [item["type"] for item in result["pending_items"]])
        self.assertEqual([row["segment"]["shot_id"] for row in result["review_rows"]], ["s", "t"])
        self.assertNotIn(("after-replacement", "whole-film-displays.json"), calls)

    def test_invalid_first_and_second_reviews_block_selection(self):
        for kwargs in ({"first_review": {"pairs": None}}, {"second_review": {"pairs": None}}):
            with self.subTest(kwargs=kwargs):
                result, _ = self._run_repetition_selection(**kwargs)
                self.assertFalse(result["ok"])
                self.assertIn("CATALOG_VISUAL_REVIEW_UNAVAILABLE", [p["type"] for p in result["pending_items"]])
                self.assertEqual([row["segment"]["shot_id"] for row in result["review_rows"]], ["s", "t"])

    def test_replacement_with_no_improvement_keeps_original_and_pending_issue(self):
        unchanged = {"pairs": [{"keep": "1.1", "reconsider": "2.1", "reason": "仍然重复"}]}
        result, calls = self._run_repetition_selection(second_review=unchanged)
        self.assertFalse(result["ok"])
        self.assertEqual([row["segment"]["shot_id"] for row in result["review_rows"]], ["s", "t"])
        self.assertIn("CATALOG_REPEATED_VISUAL_ACTION", [p["type"] for p in result["pending_items"]])
        self.assertIn(("after-replacement", "whole-film-displays.json"), calls)

    def test_frozen_or_supported_rows_are_never_sent_for_replacement(self):
        rows = [{"index": 1, "segment": {"ai_selection": {"supported_point_ids": ["p1"]}}},
                {"index": 2, "segment": {"ai_selection": {"supported_point_ids": []}}}]
        repeats = [{"index": 1}, {"index": 2}]
        with mock.patch.object(catalog_editor, "_repair_options") as options, \
                mock.patch.object(ai_editor, "_call") as call:
            selected, changed = catalog_editor._replace_repeated_displays(
                rows, repeats, [{"index": 1}, {"index": 2}], [{}, {}], {}, {}, {}, {}, {2: rows[1]["segment"]},
                self.root, {})
        self.assertEqual(selected, {1: rows[0]["segment"], 2: rows[1]["segment"]})
        self.assertEqual(changed, {})
        options.assert_not_called()
        call.assert_not_called()

    def test_multi_part_repetition_stays_pending_without_losing_other_part(self):
        first = {"shot_id": "a", "source_start": 1, "source_end": 2,
                 "ai_selection": {"catalog_reference": {"facts": [{"action": "打开包装"}]}}}
        second = {"shot_id": "b", "source_start": 2, "source_end": 3,
                  "ai_selection": {"catalog_reference": {"facts": [{"action": "展示包装"}]}}}
        rows = [{"index": 1, "text": "开场", "audio_duration_us": 1000000,
                 "segment": {"multi_shot": True, "span_parts": [first, second],
                             "ai_selection": {"supported_point_ids": []}}},
                {"index": 2, "text": "展示", "audio_duration_us": 1000000, "segment": second}]
        answer = {"pairs": [{"keep": "2.1", "reconsider": "1.2", "reason": "两镜展示包装"}]}
        with mock.patch.object(ai_editor, "_call", return_value=answer):
            issues = catalog_review.repeated_displays(rows, self.root)
        with mock.patch.object(catalog_editor, "_repair_options") as options, \
                mock.patch.object(ai_editor, "_call") as call:
            selected, changed = catalog_editor._replace_repeated_displays(
                rows, issues, [{"index": 1}, {"index": 2}], [{}, {}], {}, {}, {}, {}, {}, self.root, {})
        self.assertEqual(issues[0]["reconsider"], "1.2")
        self.assertEqual(selected[1]["span_parts"], [first, second])
        self.assertEqual(changed, {})
        options.assert_not_called()
        call.assert_not_called()

    def test_replacement_cannot_promote_claim_or_break_windows_or_context(self):
        rows = [{"index": 1, "text": "一", "audio_duration_us": 1000000,
                 "segment": {"shot_id": "a", "video": "a.mp4", "ai_selection": {"supported_point_ids": [],
                             "window_us": {"start": 0, "end": 1000000}}}},
                {"index": 2, "text": "二", "audio_duration_us": 1000000,
                 "segment": {"shot_id": "b", "video": "b.mp4", "ai_selection": {"supported_point_ids": [],
                             "window_us": {"start": 0, "end": 1000000}}}}]
        issues = [{"index": 2, "reconsider": "2.1", "keep": "1.1", "message": "重复"}]
        for support, sequence, context in [(["p1"], [], True), ([], ["OVERLAP"], True), ([], [], False)]:
            with self.subTest(support=support, sequence=sequence, context=context):
                candidate = {"shot_id": "c", "video": "c.mp4", "ai_selection": {"supported_point_ids": support,
                             "window_us": {"start": 0, "end": 1000000}}}
                decision = {"index": 2}
                with mock.patch.object(catalog_editor, "_repair_options", return_value=([{"id": "new", "facts": ["c/1"]}], [])), \
                        mock.patch.object(catalog_editor, "_repair_prompt", return_value="test"), \
                        mock.patch.object(ai_editor, "_call", return_value={"rows": [{"index": 2}]}), \
                        mock.patch.object(catalog_editor, "_one_row", return_value=(decision, candidate, None)), \
                        mock.patch.object(contract, "sequence_errors_all", return_value=sequence) as check_windows, \
                        mock.patch.object(contract, "validate_context_evidence", return_value={"ok": context}) as check_context:
                    selected, changed = catalog_editor._replace_repeated_displays(
                        rows, issues, [{"index": 1}, {"index": 2}], [{}, {}], {}, {}, {}, {}, {}, self.root, {})
                self.assertEqual(selected[2], rows[1]["segment"])
                self.assertEqual(changed, {})
                self.assertEqual(check_windows.call_count, 0 if support else 1)
                self.assertEqual(check_context.call_count, 0 if support or sequence else 1)

    def test_new_fact_set_over_same_physical_window_is_not_a_replacement(self):
        window = {"start": 1000000, "end": 2000000}
        original = {"shot_id": "a", "video": "a.mp4", "source_start": 1, "source_end": 2,
                    "ai_selection": {"supported_point_ids": [], "window_us": window,
                                     "catalog_reference": {"facts": [{"id": "a/1"}]}}}
        candidate = {"shot_id": "a", "video": "a.mp4", "source_start": 1, "source_end": 2,
                     "ai_selection": {"supported_point_ids": [], "window_us": dict(window),
                                      "catalog_reference": {"facts": [{"id": "a/1"}, {"id": "a/2"}]}}}
        rows = [{"index": 1, "text": "展示", "audio_duration_us": 1000000, "segment": original}]
        with mock.patch.object(catalog_editor, "_repair_options",
                               return_value=([{"id": "combined", "facts": ["a/1", "a/2"]}], [])), \
                mock.patch.object(catalog_editor, "_repair_prompt", return_value="test"), \
                mock.patch.object(ai_editor, "_call", return_value={"rows": [{"index": 1}]}), \
                mock.patch.object(catalog_editor, "_one_row", return_value=({"index": 1}, candidate, None)), \
                mock.patch.object(contract, "sequence_errors_all") as check_windows:
            selected, changed = catalog_editor._replace_repeated_displays(
                rows, [{"index": 1}], [{"index": 1}], [{}], {}, {}, {}, {}, {}, self.root, {})
        self.assertEqual(selected[1], original)
        self.assertEqual(changed, {})
        check_windows.assert_not_called()


class CatalogWholeFilmReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    @staticmethod
    def part(shot, action, before="原状", after="动作结束"):
        return {"shot_id": shot, "source_start": 1.0, "source_end": 2.0,
                "ai_selection": {"catalog_reference": {"facts": [
                    {"id": shot + "/1", "view": "实拍", "before": before,
                     "action": action, "after": after}]}}}

    @staticmethod
    def row(index, text, *parts):
        return {"index": index, "text": text, "audio_duration_us": 1000000,
                "status": "selected", "segment": parts[0] if len(parts) == 1 else {"span_parts": list(parts)}}

    def test_distant_different_sources_are_compared_by_visible_action(self):
        rows = [self.row(1, "开场", self.part("a", "手持单包正面")),
                self.row(2, "取用", self.part("b", "抽出内包")),
                self.row(5, "结尾", self.part("c", "另一角度手持单包正面"))]
        def model(prompt, path):
            self.assertEqual(path, self.directory / "whole-film-displays.json")
            cuts = json.loads(prompt.rsplit("\n", 1)[-1])
            self.assertEqual([(cut["id"], cut["source"]) for cut in cuts],
                             [("1.1", "a"), ("2.1", "b"), ("5.1", "c")])
            self.assertEqual(cuts[-1]["facts"][0]["action"], "另一角度手持单包正面")
            self.assertIn("换角度", prompt)
            return {"pairs": [{"keep": "1.1", "reconsider": "5.1", "reason": "均为手持单包正面"}]}
        with mock.patch.object(ai_editor, "_call", side_effect=model):
            issues = catalog_review.repeated_displays(rows, self.directory)
        self.assertEqual(issues, [{"type": "CATALOG_REPEATED_VISUAL_ACTION", "keep": "1.1",
                                  "reconsider": "5.1", "index": 5, "message": "均为手持单包正面"}])

    def test_each_part_of_one_sentence_is_compared(self):
        rows = [self.row(3, "产品展示", self.part("a", "手指单包正面"),
                         self.part("b", "另一角度手指单包正面"))]
        def model(prompt, path):
            cuts = json.loads(prompt.rsplit("\n", 1)[-1])
            self.assertEqual([cut["id"] for cut in cuts], ["3.1", "3.2"])
            self.assertEqual([cut["facts"][0]["id"] for cut in cuts], ["a/1", "b/1"])
            return {"pairs": [{"keep": "3.1", "reconsider": "3.2", "reason": "重复指向正面"}]}
        with mock.patch.object(ai_editor, "_call", side_effect=model):
            issues = catalog_review.repeated_displays(rows, self.directory)
        self.assertEqual([(issue["index"], issue["reconsider"]) for issue in issues], [(3, "3.2")])

    def test_distinct_progressive_steps_and_label_can_be_kept(self):
        rows = [self.row(1, "打开", self.part("a", "撕开封口", "封口完整", "封口打开")),
                self.row(2, "取用", self.part("b", "抽出内包", "包装已打开", "内包可见")),
                self.row(3, "规格", self.part("c", "展示规格标称", "包装正面", "80PCS可读"))]
        def model(prompt, path):
            cuts = json.loads(prompt.rsplit("\n", 1)[-1])
            self.assertEqual([cut["facts"][0]["action"] for cut in cuts], ["撕开封口", "抽出内包", "展示规格标称"])
            self.assertIn("有进展的拆取过程", prompt)
            self.assertIn("具体规格读字", prompt)
            return {"pairs": []}
        with mock.patch.object(ai_editor, "_call", side_effect=model):
            self.assertEqual(catalog_review.repeated_displays(rows, self.directory), [])

    def test_invalid_model_results_cannot_be_treated_as_clear(self):
        rows = [self.row(1, "一", self.part("a", "拿起")), self.row(2, "二", self.part("b", "拿起"))]
        invalid = [None, {}, {"pairs": None}, {"pairs": [None]},
                   {"pairs": [{"keep": "1.1", "reconsider": "1.1", "reason": "重复"}]},
                   {"pairs": [{"keep": "1.1", "reconsider": "9.1", "reason": "重复"}]},
                   {"pairs": [{"keep": "1.1", "reconsider": "2.1", "reason": "   "}]},
                   {"pairs": [{"keep": "1.1", "reconsider": "2.1", "reason": True}]}]
        for answer in invalid:
            with self.subTest(answer=answer), mock.patch.object(ai_editor, "_call", return_value=answer):
                with self.assertRaisesRegex(ValueError, "CATALOG_VISUAL_REVIEW_INVALID"):
                    catalog_review.repeated_displays(rows, self.directory)

    def test_single_placed_cut_needs_no_model_review(self):
        with mock.patch.object(ai_editor, "_call") as call:
            self.assertEqual(catalog_review.repeated_displays(
                [self.row(1, "一", self.part("a", "拿起"))], self.directory), [])
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
