import copy
import json
import os
import sys
import tempfile
import unittest
from itertools import combinations
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import ai_editor_contract as contract
from orchestrator.application import cli
from orchestrator.selection import ai_editor, catalog_editor
from orchestrator.vision import source_library, window_catalog


class WindowCatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / "source.mp4"
        self.video.write_bytes(b"isolated-media-fixture")
        self.shot = {"shot_id": "s", "video": str(self.video), "source_start": 0, "source_end": 6}
        self.raw = {"sources": [str(self.video)], "shots": [self.shot]}
        self.manifest = {"product": "test", "segments": [{"text": "抬起包装", "audio_duration_us": 1200000}]}
        self.fact = {"first": 1, "last": 2, "view": "正面包装", "before": "手放在桌上",
                     "action": "手抬起包装", "after": "包装离开桌面", "continuity": "包装持续可见",
                     "limits": "", "label": "", "confidence": .9}
        self.decision = {"rows": [{"index": 1, "kind": "selling_point", "reason": "看到包装离开桌面",
                                  "missing": [], "parts": [{"audio_us": 1200000, "facts": ["s/1"], "supports": ["抬起包装"]}]}]}
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"JY_VISION_CACHE_DIR": str(self.root/"cache")}).start()
        mock.patch.object(ai_editor, "_editor_model", return_value="unit-test").start()
        mock.patch.object(window_catalog.evidence_store, "identity", side_effect=contract.file_sha256).start()

    def ingest(self, *, unknown=False):
        data = {"facts": [] if unknown else [self.fact], "unknown": "遮挡" if unknown else ""}
        view = {"sheet": self.root/"fixture.jpg", "times": [1.5, 1.7, 2.1]}
        with mock.patch.object(ai_editor, "_review_media", return_value=view) as media, \
                mock.patch.object(ai_editor, "_call", return_value=data) as calls:
            table = window_catalog.publish(self.raw, self.root/"one", {"product": "test"})
            again = window_catalog.publish(self.raw, self.root/"two", {"product": "test"})
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(media.call_count, 1)
        self.assertNotIn("抬起包装", calls.call_args.args[0])
        self.assertEqual(table, again)
        return table

    def select(self, table, decision):
        def respond(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "selling_point", "claims": ["抬起包装"]}]}
            if path.name.startswith("placed-review-"):
                payload = json.loads(prompt.rsplit("\n", 1)[-1])
                return {"checks": [{"id": target["id"], "unseen": [], "supported": True,
                                    "why": "事实完整可见"} for target in payload["targets"]]}
            return decision
        with mock.patch.object(ai_editor, "_review_media", side_effect=AssertionError), \
                mock.patch.object(ai_editor, "_call", side_effect=respond) as model:
            result = catalog_editor.match(self.manifest, table, self.root/"edit")
        self.assertTrue(all(len(call.args) == 2 for call in model.call_args_list))
        return result

    def test_brief_repairs_only_invalid_line_and_keeps_literal_claims(self):
        lines = [{"index": 1, "text": "先开箱"},
                 {"index": 2, "text": "这是100%纯棉的超薄产品"},
                 {"index": 3, "text": "现在看一看"}]
        brief = {"lines": [{"index": 1, "kind": "hook", "claims": []},
                 {"index": 2, "kind": "hook", "claims": ["100%纯棉", "超薄"]},
                 {"index": 3, "kind": "hook", "claims": []}]}
        repaired = {"lines": [{"index": 2, "kind": "selling_point", "claims": ["100%纯棉", "超薄"],
                               "claim_judgments": [{"index": 1, "type": "objective", "reason": "材料规格"},
                                                   {"index": 2, "type": "objective", "reason": "产品特性"}]}]}
        calls = self.root / "brief"; calls.mkdir()
        with mock.patch.object(ai_editor, "_call", return_value=repaired) as model:
            result = catalog_editor._brief_lines(brief, lines, calls)
        model.assert_called_once()
        self.assertEqual(model.call_args.args[1].name, "script-repair-1.json")
        self.assertEqual(result, [brief["lines"][0], repaired["lines"][0], brief["lines"][2]])
        self.assertEqual(json.loads((calls / "script-resolved.json").read_text(encoding="utf-8"))["repaired_indices"], [2])
        prompt = model.call_args.args[0]
        self.assertIn('"previous_literal_claims":["100%纯棉","超薄"]', prompt)
        self.assertIn("其他句已有合法结果", prompt)

    def test_intro_with_verbatim_claims_upgrades_without_model_call(self):
        lines = [{"index": 1, "text": "这是100%纯棉的超薄产品"}]
        original = {"index": 1, "kind": "product_intro", "claims": ["100%纯棉", "超薄"]}
        with mock.patch.object(ai_editor, "_call", side_effect=AssertionError("unexpected model call")):
            result = catalog_editor._brief_lines({"lines": [original]}, lines, self.root)
        self.assertEqual(result[0]["kind"], "selling_point")
        self.assertEqual(result[0]["claims"], original["claims"])
        self.assertEqual(original["kind"], "product_intro")
        audit = json.loads((self.root / "script-resolved.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["normalized"][0]["original_kind"], "product_intro")
        self.assertEqual(audit["normalized"][0]["new_kind"], "selling_point")
        self.assertEqual(audit["repaired_indices"], [])

    def test_hook_context_may_be_removed_only_with_an_audited_reason(self):
        lines = [{"index": 1, "text": "我总会提醒大家备着"}]
        prior = {"index": 1, "kind": "hook", "claims": ["提醒大家备着"]}
        repaired = {"index": 1, "kind": "hook", "claims": [],
                    "claim_judgments": [{"index": 1, "type": "context", "reason": "普通号召"}]}
        with mock.patch.object(ai_editor, "_call", return_value={"lines": [repaired]}) as model:
            result = catalog_editor._brief_lines({"lines": [prior]}, lines, self.root)
        self.assertEqual(result, [repaired]); model.assert_called_once()
        audit = json.loads((self.root / "script-resolved.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["repair_inputs"][0]["previous"], [prior])
        self.assertEqual(audit["lines"][0]["claim_judgments"][0]["reason"], "普通号召")

    def test_top_level_judgments_bind_to_only_unambiguous_prior_claim(self):
        lines = [{"index": 1, "text": "这款产品"}, {"index": 2, "text": "请记得准备"},
                 {"index": 3, "text": "家人曾经用过"}]
        brief = {"lines": [{"index": 1, "kind": "product_intro", "claims": ["这款产品"]},
                           {"index": 2, "kind": "hook", "claims": ["请记得准备"]},
                           {"index": 3, "kind": "hook", "claims": ["家人曾经用过"]}]}
        answer = {"lines": [{"index": 2, "kind": "hook", "claims": []},
                            {"index": 3, "kind": "hook", "claims": []}],
                  "claim_judgments": [{"index": 2, "type": "context", "reason": "号召"},
                                      {"index": 3, "type": "context", "reason": "背景"}]}
        with mock.patch.object(ai_editor, "_call", return_value=answer) as model:
            result = catalog_editor._brief_lines(brief, lines, self.root)
        self.assertEqual(result[0]["kind"], "selling_point")
        self.assertEqual(result[1]["claim_judgments"][0]["reason"], "号召")
        self.assertEqual(result[2]["claim_judgments"][0]["reason"], "背景")
        model.assert_called_once()
        audit = json.loads((self.root / "script-resolved.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["repair_response"], answer)
        ambiguous = {**answer, "claim_judgments": [{"index": 999, "type": "context", "reason": "背景"}]}
        with mock.patch.object(ai_editor, "_call", return_value=ambiguous), self.assertRaisesRegex(
                ValueError, "CATALOG_BRIEF_INVALID_AFTER_REPAIR"):
            catalog_editor._brief_lines(brief, lines, self.root)

    def test_brief_repair_cannot_drop_existing_claim_or_retry_twice(self):
        lines = [{"index": 1, "text": "100%纯棉的超薄产品"}]
        brief = {"lines": [{"index": 1, "kind": "hook", "claims": ["100%纯棉", "超薄"]}]}
        for broken in ({"lines": [{"index": 1, "kind": "hook", "claims": []}]},
                       {"lines": [{"index": 1, "kind": "selling_point", "claims": ["100%纯棉"],
                                   "claim_judgments": [{"index": 1, "type": "objective", "reason": "规格"},
                                                       {"index": 2, "type": "objective", "reason": "特性"}]}]},
                       {"lines": [{"index": 1, "kind": "selling_point", "claims": ["100%纯棉", "虚构"]}]},
                       {"lines": [{"index": 2, "kind": "hook", "claims": []}]}):
            with self.subTest(broken=broken), mock.patch.object(ai_editor, "_call", return_value=broken) as model:
                with self.assertRaisesRegex(ValueError, "CATALOG_BRIEF_INVALID_AFTER_REPAIR"):
                    catalog_editor._brief_lines(brief, lines, self.root)
                model.assert_called_once()

    def test_brief_repair_handles_missing_duplicate_and_unhashable_rows(self):
        lines = [{"index": 1, "text": "第一句"}, {"index": 2, "text": "第二句"}]
        for brief in ({"lines": [{"index": 1, "kind": "hook", "claims": []}]},
                      {"lines": [{"index": 1, "kind": "hook", "claims": []},
                                 {"index": 2, "kind": ["bad"], "claims": [{}]}]},
                      {"lines": [{"index": 1, "kind": "hook", "claims": []},
                                 {"index": 2, "kind": "hook", "claims": []},
                                 {"index": 2, "kind": "hook", "claims": []}]}):
            answer = {"lines": [{"index": 2, "kind": "hook", "claims": []}]}
            with self.subTest(brief=brief), mock.patch.object(ai_editor, "_call", return_value=answer) as model:
                result = catalog_editor._brief_lines(brief, lines, self.root)
                self.assertEqual(result, [brief["lines"][0], answer["lines"][0]])
                model.assert_called_once()

    def test_cross_job_source_library_reuses_equal_bytes_without_vision(self):
        table = self.ingest()
        sha = contract.file_sha256(self.video)
        library = self.root / "library"
        source_library.save(library, sha, 6_000_000, table["shots"])
        renamed = self.root / "renamed.mp4"
        renamed.write_bytes(self.video.read_bytes())
        shot = {**self.shot, "video": str(renamed), "shot_id": "new-window"}
        with mock.patch.dict(os.environ, {"JY_SOURCE_LIBRARY": str(library)}), \
                mock.patch.object(ai_editor, "_review_media", side_effect=AssertionError), \
                mock.patch.object(ai_editor, "_call", side_effect=AssertionError):
            row = window_catalog._observe(shot, self.root / "other-job-cache", {})
            self.assertEqual(row["facts"], table["shots"][0]["facts"])
            self.assertEqual(row["shot_id"], "new-window")
            self.assertEqual(row["video"], str(renamed.resolve()))
            self.assertIsNone(source_library.lookup(sha, 0, 6_000_001))
            self.assertIsNone(source_library.lookup("0" * 64, 0, 1))
            location = library / "sources" / sha[:2] / (sha + ".json")
            corrupt = json.loads(location.read_text(encoding="utf-8"))
            corrupt["shots"][0]["facts"][0]["action"] = "different"
            location.write_text(json.dumps(corrupt), encoding="utf-8")
            self.assertIsNone(source_library.lookup(sha, 0, 6_000_000))

    def test_new_ingest_observes_only_unseen_files(self):
        from orchestrator.vision import material_cache, material_catalog
        table = self.ingest()
        sha = contract.file_sha256(self.video)
        library = self.root / "library"
        source_library.save(library, sha, 6_000_000, table["shots"])
        extra = self.root / "different.mp4"
        extra.write_bytes(b"different video content")
        inputs = {"material_protocol":material_catalog.PROTOCOL, "product":"test", "material_sources":[str(self.video)]}
        dest = self.root / "repeat"
        dest.mkdir()
        with mock.patch.dict(os.environ, {"JY_SOURCE_LIBRARY":str(library)}), \
                mock.patch.object(material_cache, "analyze_product") as analyze, \
                mock.patch.object(cli, "environment_report") as env:
            result = cli._analyze_material_sources(inputs, self.root, dest, vision=True)
            window_catalog.validate(result)
            self.assertEqual(result["reused_source_count"], 1)
            analyze.assert_not_called()
            env.assert_not_called()
            analyze.return_value = {"shots":[]}
            pending = {"shots":[],"pending_items":[{"type":"CATALOG_INGEST_PENDING"}],"ok":False,"sources":[str(extra)]}
            with mock.patch.object(window_catalog, "publish", return_value=pending):
                mixed = cli._analyze_material_sources({**inputs,"material_sources":[str(self.video),str(extra)]},
                                                      self.root, dest, vision=True)
            self.assertEqual(analyze.call_args.args[0]["material_sources"], [str(extra.resolve())])
            self.assertFalse(mixed["ok"])
            self.assertEqual(len(mixed["shots"]), 1)

    def test_equal_content_at_two_new_paths_is_analyzed_once(self):
        from orchestrator.vision import material_cache, material_catalog
        initial = self.ingest()
        alias = self.root / "same-footage.mp4"
        alias.write_bytes(self.video.read_bytes())
        inputs = {"material_protocol": material_catalog.PROTOCOL, "material_sources":[str(self.video), str(alias)]}
        dest = self.root / "alias-report"
        dest.mkdir()
        with mock.patch.dict(os.environ, {"JY_SOURCE_LIBRARY":str(self.root / "empty-library")}), \
                mock.patch.object(cli, "environment_report"), \
                mock.patch.object(material_cache, "analyze_product") as analyze, \
                mock.patch.object(window_catalog, "publish", return_value=initial):
            result = cli._analyze_material_sources(inputs, self.root, dest, vision=True)
        self.assertEqual(analyze.call_args.args[0]["material_sources"], [str(self.video.resolve())])
        self.assertEqual({s["video"] for s in result["shots"]}, {str(self.video.resolve()),str(alias.resolve())})
        window_catalog.validate(result)

    def test_match_offline_uses_true_frame_observations_without_source_media(self):
        table = self.ingest()
        self.video.unlink()
        with mock.patch.object(cli, "environment_report", side_effect=AssertionError):
            manifest = {**self.manifest, "material_catalog_file": str(self.root/"one"/window_catalog.FILENAME)}
            loaded = cli._run_shot_analysis(manifest, self.root/"manifest.json", self.root/"edit")
        result = self.select(loaded, self.decision)
        self.assertTrue(result["ok"], result["pending_items"])
        segment = result["segments"][0]
        ref = segment["ai_selection"]["catalog_reference"]
        self.assertEqual(ref["facts"][0]["last_frame_us"], 1700000)
        self.assertTrue(contract.catalog_cut_matches(segment, table["shots"][0], table["catalog_id"]))
        self.assertTrue(contract.validate_segment_receipt(segment, index=1, manifest=result["manifest"])["ok"])
        ref["facts"][0]["action"] = "倒水"
        self.assertFalse(contract.catalog_cut_matches(segment, table["shots"][0], table["catalog_id"]))

    def test_timing_cannot_trim_away_result(self):
        table = self.ingest()
        self.manifest["segments"][0]["audio_duration_us"] = 60000
        self.decision["rows"][0]["parts"][0]["audio_us"] = 60000
        self.manifest["tail_pad_s"] = 0
        result = self.select(table, self.decision)
        self.assertFalse(result["ok"])
        self.assertIn("CATALOG_EVIDENCE_DOES_NOT_FIT", result["pending_items"][0]["message"])

    def test_unknown_retained_and_gap_is_explicit(self):
        table = self.ingest(unknown=True)
        self.assertEqual(len(table["shots"]), 1)
        self.assertEqual(table["shots"][0]["facts"], [])
        self.decision["rows"][0].update(reason="手被遮挡", parts=[])
        result = self.select(table, self.decision)
        self.assertEqual(result["material_gaps"][0]["message"], "手被遮挡")
        self.assertFalse(result["ok"])

    def test_unknown_ids_cross_scope_and_modified_table_rejected(self):
        table = self.ingest()
        self.decision["rows"][0]["parts"][0]["facts"] = ["s/99"]
        self.assertIn("CATALOG_UNKNOWN_FACT", self.select(table, self.decision)["pending_items"][0]["message"])
        self.manifest["product"] = "another"
        self.assertIn("CATALOG_PRODUCT_MISMATCH", self.select(table, self.decision)["pending_items"][0]["message"])
        changed = copy.deepcopy(table)
        changed["shots"][0]["facts"][0]["after"] = "商品未变形"
        self.assertIn("CATALOG_CHANGED", self.select(changed, self.decision)["pending_items"][0]["message"])


    def test_cannot_reclassify_specific_claim_as_hook(self):
        table = self.ingest()
        self.decision["rows"][0]["kind"] = "hook"
        self.decision["rows"][0]["parts"][0]["supports"] = []
        self.assertIn("CATALOG_SCRIPT_KIND_CHANGED", self.select(table, self.decision)["pending_items"][0]["message"])

    def test_wrong_source_list_and_same_size_replaced_file_blocked(self):
        table = self.ingest()
        self.manifest["material_sources"] = [str(self.root/"other.mp4")]
        self.assertIn("CATALOG_SOURCE_SCOPE_MISMATCH", self.select(table, self.decision)["pending_items"][0]["message"])
        self.manifest["material_sources"] = [str(self.video)]
        result = self.select(table, self.decision)
        self.assertTrue(result["ok"], result["pending_items"])
        before = self.video.stat()
        self.video.write_bytes(b"X" * before.st_size)
        os.utime(self.video, ns=(before.st_atime_ns, before.st_mtime_ns))
        check = contract.validate_segment_receipt(result["segments"][0], index=1, verify_source=True, manifest=result["manifest"])
        self.assertIn("CATALOG_SOURCE_CONTENT_CHANGED", check["reasons"])

    def test_zoom_supersedes_unresolved_coarse_claim_and_label_requires_same_frame(self):
        self.shot["text_agreed"] = ["十包"]
        def frames(shot, *_args, **_kwargs):
            times = [1., 2., 3.] if shot["source_start"] == 0 else [1., 1.5, 2.]
            return {"times": times, "sheet": self.root/"sheet.jpg", "frames": [{"path": str(self.root/f"{t}.jpg")} for t in times]}
        def answer(prompt, path, sheet):
            if path.name.startswith("label-"):
                self.assertEqual(sheet.name, "1.5.jpg")
                return {"text": []}
            if "detail" in path.name:
                return {"facts": [{**self.fact, "action": "手抚平纸面", "label": "十包"}], "unknown": "施力不清"}
            return {"facts": [self.fact], "unknown": "", "inspect": [{"first": 1, "last": 2}]}
        with mock.patch.object(ai_editor, "_review_media", side_effect=frames), mock.patch.object(ai_editor, "_call", side_effect=answer):
            table = window_catalog.publish(self.raw, self.root/"zoom", {"product": "test"})
        window_catalog.validate(table)
        self.assertEqual([(f["action"], f["label"]) for f in table["shots"][0]["facts"]], [("手抚平纸面", "")])
        self.assertTrue(table["shots"][0]["unknown"])


    def test_catalog_admission_requires_only_the_configured_text_route(self):
        from orchestrator.runtime import vision_config
        with mock.patch.dict(os.environ, {"JY_VISION_TRANSPORT": "volc_glm", "JY_AI_EDITOR_QWEN": "1",
                "JY_VISION_TEXT_BASE_URL": "https://example.test", "JY_VISION_TEXT_MODEL": "text",
                "JY_VISION_TEXT_API_KEY": "unit-fixture"}, clear=True):
            self.assertEqual(vision_config.missing_required({"material_catalog_file": "catalog.json"}), [])
            self.assertIn("ARK_API_KEY (or JY_VOLC_API_KEY)", vision_config.missing_required({}))

    def test_match_command_uses_frozen_timing_for_the_same_script(self):
        from types import SimpleNamespace
        table = self.ingest()
        job = self.root / "job.json"
        timing = self.root / "voice.json"
        job.write_text(json.dumps({**self.manifest, "narration_timing_file": timing.name}), encoding="utf-8")
        args = SimpleNamespace(input=job, report_dir=self.root / "edit", analysis=self.root / "one"/window_catalog.FILENAME)
        with mock.patch.object(catalog_editor, "match", return_value={"ok": False}) as match, \
                mock.patch.object(cli, "_emit", side_effect=lambda value, code: code):
            row = {"text": "抬起包装", "audio_duration_us": 953200, "timing_certainty": "audio"}
            timing.write_text(json.dumps({"rows": [row]}), encoding="utf-8")
            cli.cmd_match_shots(args)
            self.assertEqual(match.call_args.args[1]["catalog_id"], table["catalog_id"])
            self.assertEqual(match.call_args.kwargs["timing"]["rows"], [row])
            timing.write_text(json.dumps({"rows": [{**row, "text": "换过文案"}]}), encoding="utf-8")
            self.assertEqual(cli.cmd_match_shots(args), 1)
            match.assert_called_once()

    def test_placement_options_change_with_the_narration_without_shortening_the_action(self):
        from orchestrator.selection import catalog_planning
        shot = {"shot_id": "drawer", "source_start": 0.0, "source_end": 6.0, "facts": [
            {"start_us": 1500000, "last_frame_us": 1500000, "end_us": 1500001},
            {"start_us": 2000000, "last_frame_us": 3200000, "end_us": 3200001},
        ]}
        lines = [{"index": 1, "audio_us": 500000}, {"index": 2, "audio_us": 1800000}]
        options = catalog_planning.options(lines, {"shots": [shot]}, {"fps": 30, "tail_pad_s": 0})
        self.assertIn(["drawer/1"], [o["facts"] for o in options[1]])
        self.assertFalse(any("drawer/2" in o["facts"] for o in options[1]))
        full = next(o["full_window_us"] for o in options[2] if o["facts"] == ["drawer/2"])
        self.assertLessEqual(full["start"], 2000000)
        self.assertGreaterEqual(full["end"], 3233333)

    def test_equal_span_candidates_keep_fact_ids_and_evenly_spaced_groups(self):
        from orchestrator.selection import catalog_planning

        fact = {"start_us": 1000000, "last_frame_us": 1100000, "end_us": 1100001}
        shot = {"shot_id": "s", "source_start": 0., "source_end": 5.,
                "facts": [dict(fact) for _ in range(16)]}
        lines = [{"index": index, "audio_us": duration}
                 for index, duration in enumerate((500000, 900000, 500000), 1)]
        options = catalog_planning.options(lines, {"shots": [shot]}, {"fps": 30, "tail_pad_s": 0})
        ids = [f"s/{i}" for i in range(1, 17)]
        expected = [[fid] for fid in ids]
        for count, limit in ((2, 96), (3, 48)):
            candidates = list(combinations(ids, count))
            expected.extend(list(candidates[round(n * (len(candidates) - 1) / (limit - 1))])
                            for n in range(limit))
        for index, choices in options.items():
            self.assertEqual([item["facts"] for item in choices], expected)
            self.assertEqual([item["id"] for item in choices],
                             [f"{index}:{n}" for n in range(1, len(expected) + 1)])
        self.assertEqual([item["full_window_us"] for item in options[1]],
                         [item["full_window_us"] for item in options[3]])

    def test_review_reads_placed_neighbor_and_rejects_an_invented_point(self):
        from orchestrator.selection import catalog_review
        rows = []
        for index, text in enumerate(("打开抽屉", "卡扣合上"), 1):
            segment = {"shot_id": str(index), "source_start": 1, "source_end": 2,
                       "ai_selection": {"selling_points": [{"id": "p1", "text": text}],
                                        "supported_point_ids": ["p1"], "catalog_reference": {
                                            "facts": [{"id": f"{index}/1", "action": text}]}}}
            rows.append({"index": index, "text": text, "status": "selected", "segment": segment,
                         "audio_duration_us": 1000000})
        rows[1]["segment"]["ai_selection"]["context_evidence"] = [{"index": 1, "fact_ids": ["1/1"]}]
        with mock.patch.object(ai_editor, "_call", return_value={"checks": [
                {"id": "1/invented", "supported": True, "unseen": [], "why": "未知"},
                {"id": "2/p1", "supported": True, "unseen": [], "why": "先展示抽屉，再看卡扣闭合"}]}) as call:
            result = catalog_review.evaluate(rows, self.root)
        self.assertEqual(result[1]["supports"], [])
        self.assertEqual(result[2]["supports"], ["卡扣合上"])
        payload = json.loads(call.call_args.args[0].splitlines()[-1])
        self.assertEqual(payload["placed"][1]["context_evidence"][0]["fact_ids"], ["1/1"])
        self.assertEqual(payload["placed"][0]["cuts"][0]["facts"][0]["action"], "打开抽屉")
        with mock.patch.object(ai_editor, "_call", return_value={"checks": [
                {"id": "2/p1", "supported": True, "unseen": ["闭合后的状态"], "why": "只看见手靠近卡扣"}]}):
            self.assertEqual(catalog_review.evaluate(rows, self.root)[2]["supports"], [])
