import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import ai_editor_contract as contract
from orchestrator.policy import catalog_points, continuity
from orchestrator.selection import ai_editor, catalog_editor, catalog_experiments
from orchestrator.vision import window_catalog


class CatalogExperimentTest(unittest.TestCase):
    def test_plain_display_excludes_unselected_experiment_sources_and_their_copies(self):
        group_source = self.table["shots"][0]
        alias = self.root / "ordinary-folder-copy.mp4"
        alias.write_bytes(Path(group_source["video"]).read_bytes())
        plain = self.root / "plain.mp4"
        plain.write_bytes(b"independent display")
        supplement = self.root / "extra.mp4"
        supplement.write_bytes(b"experiment supplementary shot")
        self.table["experiment_groups"][0]["related_sources"] = [str(supplement)]
        for path in (alias, plain, supplement):
            self.table["sources"].append(str(path))
            self.table["shots"].append({
                **group_source, "video": str(path), "source_sha256": contract.file_sha256(path),
                "source_identity": contract.source_identity(path), "shot_id": path.stem,
                "facts": [{"start_us": 1_000_000, "last_frame_us": 1_400_000, "end_us": 1_400_001,
                           "view": "包装", "before": "包装合拢", "action": "手持商品展示",
                           "after": "仍在画面内", "continuity": "", "label": "", "limits": "", "confidence": .95}],
            })
        self.table.pop("catalog_id")
        self.table["catalog_id"] = contract.digest(self.table)
        self.manifest.update(segments=[{"text": "这是新包装"}], material_sources=self.table["sources"])

        def editor(prompt, path):
            if path.name == "script.json":
                return {"lines": [{"index": 1, "kind": "product_intro", "claims": []}]}
            self.assertEqual(path.name, "plan-0.json")
            payload = json.loads(prompt.rsplit("\n", 1)[-1])
            options = payload["options"]
            self.assertEqual({option["shot"] for option in options}, {"plain"})
            return {"rows": [{"index": 1, "kind": "product_intro", "relation": "direct", "reason": "展示包装",
                              "parts": [{"option_id": options[0]["id"], "claim_indices": []}]}]}

        with patch.object(ai_editor, "_call", side_effect=editor), \
                patch.object(ai_editor, "_editor_model", return_value="unit-test"):
            result = catalog_editor.match(self.manifest, self.table, self.root / "report",
                {"rows": [{"audio_duration_us": 1_300_000}]}, frozen={1: {"video": str(alias)}})
        self.assertTrue(result["ok"], result["pending_items"])
        self.assertEqual(result["review_rows"][0]["segment"]["video"], str(plain))

    def test_experiment_keeps_a_bridge_when_the_next_line_continues_the_test(self):
        copy = ("吸收力真的很牛", "像平时量大的", "你看洪水量倒入", "吸得多干的也很快",
                "还特别透气", "结尾")
        rows = [{"index": i, "text": text, "claims": [text]} for i,text in enumerate(copy,1)]
        runs = list(catalog_points.experiment_runs(rows))
        self.assertEqual([m["index"] for m in runs[0]], [1,2,3,4])
        self.assertEqual([m["experiment_role"] for m in runs[0]], ["absorption","bridge","absorption","followup"])
        interrupted = list(catalog_points.experiment_runs([*rows[:2], rows[4]]))
        self.assertEqual([m["index"] for m in interrupted[0]], [1])

    def test_write_and_qc_gate_keeps_product_reassurance_outside_the_experiment(self):
        result = self.run_match()
        self.assertTrue(result["ok"], result["pending_items"])
        original = result["segments"]
        extra = [{"text": "全方位防侧漏的设计"}, {"text": "量大的姐妹也不用担心"},
                 {"text": "一整晚都能安心睡觉"}, {"text": "吸收量大的芯体"}]
        self.assertEqual(contract.unverified_absorption_indices(result["manifest"], [*original, *extra]), [7])
        self.assertEqual(contract.unverified_absorption_indices(
            {"category": "weipin"}, [{"text": "量大的姐妹也不用担心"}]), [1])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.copy = ["吸收能力超强", "还不会反渗", "吸收完很干爽"]
        self.table = {"schema": window_catalog.SCHEMA, "ok": True, "pending_items": [],
                      "product": {"product": "Sample"}, "shots": [], "sources": [], "experiment_groups": [],
                      "selling_point_annotations": {"schema": "selling-point-annotations-v1"}}
        self.add_group("set-A", 1)
        self.add_group("set-B", 2)
        self.manifest = {"product": "Sample", "category": "weipin",
                         "material_sources": [shot["video"] for shot in self.table["shots"]],
                         "segments": [{"text": text} for text in self.copy], "tail_pad_s": 0}

    def add_group(self, label, scale):
        recordings = [self.root / f"{label}-{name}.mp4" for name in ("pour", "paper-test")]
        sources = []
        for file in recordings:
            file.write_bytes(file.name.encode())
            row = {"video": str(file), "source_sha256": contract.file_sha256(file),
                   "source_identity": contract.source_identity(file), "shot_id": file.stem,
                   "source_start": 0, "source_end": 10 * scale, "status": "ready_for_matching",
                   "facts": [], "unknown": ["其他动作未知"], "overview": ""}
            sources.append(row)
            self.table["shots"].append(row)
            self.table["sources"].append(str(file))
        members = [(0,1,3,"从杯口向巾体中央倒液。"), (0,3,5,"蓝液扩散后变浅。"),
                   (1,1,2,"纸巾被手按压在巾体上。"), (1,2,3,"纸巾被提起，离开巾体。"),
                   (1,3,7,"白纸巾保持白色。")]
        phases = [{"phase": phase, "source_path": sources[owner]["video"],
                   "source_sha256": sources[owner]["source_sha256"],
                   "start_us": a * 1_000_000 * scale, "end_us": b * 1_000_000 * scale, "observation": obs}
                  for phase, (owner,a,b,obs) in zip(catalog_points.PHASES, members)]
        self.table["experiment_groups"].append({"id": label, "kind": "absorb_rewet", "status": "verified",
            "product": "Sample", "phases": phases, "selling_points": ["absorption", "rewet", "dry_surface"],
            "verification_note": "相同的布景、湿区和样品，观察到接触和提起。"})
        self.table.pop("catalog_id", None)
        self.table["catalog_id"] = contract.digest(self.table)

    def run_match(self, *, replace=(), timings=None):
        def editor(prompt, path, *args):
            if path.name == "script.json":
                return {"lines": [{"index": i, "kind": "selling_point", "claims": [text]}
                                  for i, text in enumerate(self.copy, 1)],
                        "groups": [{"indices": [1], "action": "bad singleton"}]}
            if path.name == "whole-film-displays.json":
                return {"pairs": []}
            self.fail(f"Unexpected independent experiment selection request: {path.name}")

        with patch.object(ai_editor, "_call", side_effect=editor), \
                patch.object(ai_editor, "_editor_model", return_value="unit-test"):
            return catalog_editor.match(self.manifest, self.table, self.root/"report",
                {"rows": [{"audio_duration_us": d} for d in (timings or (1_100_000, 1_000_000, 2_000_000))]},
                replaced_groups=replace)

    def test_normal_match_takes_one_catalog_group_and_refill_replans_group(self):
        result = self.run_match()
        self.assertTrue(result["ok"], result["pending_items"])
        rows = result["segments"]
        self.assertEqual(catalog_experiments.expand_refill_indices(rows, [2]), [1, 2, 3])
        first = rows[0]["continuity_group"]
        self.assertEqual(first["input"]["catalog_experiment_id"], "set-A")
        self.assertTrue(all(row["continuity_group"] == first for row in rows))
        self.assertTrue(all(contract.validate_segment_receipt(row, manifest=result["manifest"], verify_source=True)["ok"]
                            for row in rows))
        self.assertEqual(contract.sequence_errors_all(rows, manifest=result["manifest"]), [])
        self.assertIn("result", [part["playback_observation"]["phase"] for part in rows[1]["span_parts"]])
        next_result = self.run_match(replace=("set-A",))
        self.assertTrue(next_result["ok"])
        self.assertEqual({row["continuity_group"]["input"]["catalog_experiment_id"]
                          for row in next_result["segments"]}, {"set-B"})

    def test_later_explicit_pour_cue_keeps_the_middle_of_the_pour_visible(self):
        texts = ("吸收力超强", "吸收量真的大", "你看洪水量倒入", "吸得多干的也很快")
        durations = (1_100_000, 1_300_000, 1_300_000, 1_400_000)
        self.copy[:] = texts
        self.manifest["segments"] = [{"text": text} for text in texts]
        result = self.run_match(timings=durations)
        self.assertTrue(result["ok"], result["pending_items"])
        rows = result["segments"]
        parts = rows[2]["span_parts"]
        self.assertEqual([part["playback_observation"]["phase"] for part in parts], ["pour", "absorb"])
        group = rows[2]["continuity_group"]["input"]
        cue_parts = group["members"][2]["parts"]
        self.assertEqual(cue_parts[0]["start_us"], 4_400_000)
        self.assertGreaterEqual(cue_parts[0]["target_us"], 800_000)
        self.assertEqual(contract.sequence_errors_all(rows, manifest=result["manifest"]), [])

    def test_missing_tactile_claim_and_too_short_copy_keep_review_blocked(self):
        self.copy.append("也不会黏腻")
        self.manifest["segments"].append({"text": self.copy[-1]})
        result = self.run_match(timings=(1_100_000, 1_000_000, 1_500_000, 700_000))
        self.assertFalse(result["ok"])
        row = result["review_rows"][-1]
        self.assertEqual(row["missing"], ["也不会黏腻"])
        self.assertIsNotNone(row["segment"])
        result = self.run_match(timings=(120_000, 130_000, 150_000, 120_000))
        self.assertEqual([row["status"] for row in result["review_rows"]], ["gap"] * 4)

    def test_catalog_rejects_cross_scope_phase_and_preserved_cut_reference_changes(self):
        result = self.run_match()
        part = result["segments"][1]["span_parts"][0]
        candidates = {s["shot_id"]: s for s in catalog_experiments.phase_shots(self.table)}
        self.assertTrue(contract.catalog_cut_matches(part, candidates[part["shot_id"]], self.table["catalog_id"]))
        altered = copy.deepcopy(part)
        altered["ai_selection"]["catalog_reference"]["source_sha256"] = "0" * 64
        self.assertFalse(contract.validate_segment_receipt(altered, manifest=result["manifest"])["ok"])
        bogus = self.table["experiment_groups"][0]["phases"][-1]
        bogus["end_us"] = 25_000_000
        self.table.pop("catalog_id")
        self.table["catalog_id"] = contract.digest(self.table)
        with self.assertRaisesRegex(ValueError, "CATALOG_EXPERIMENT_PHASE_OUTSIDE_SOURCE"):
            window_catalog.validate(self.table)

    def test_ordinary_intake_only_reuses_annotated_catalog_for_the_same_pool(self):
        folder = self.root / "products" / self.manifest["product"]
        folder.mkdir(parents=True)
        digest = self.table["catalog_id"]
        (folder / f"{digest}.json").write_text(json.dumps(self.table), encoding="utf-8")
        (folder / "current.json").write_text(json.dumps({"file":f"{digest}.json","catalog_id":digest}), encoding="utf-8")
        with patch.object(window_catalog.source_library, "root", return_value=self.root):
            loaded = window_catalog.reviewed_product(self.manifest, self.root)
            self.assertEqual(loaded["catalog_id"], digest)
            scope = {**self.manifest, "material_sources": self.manifest["material_sources"][:2]}
            self.assertIsNone(window_catalog.reviewed_product(scope, self.root))


if __name__ == "__main__":
    unittest.main()
