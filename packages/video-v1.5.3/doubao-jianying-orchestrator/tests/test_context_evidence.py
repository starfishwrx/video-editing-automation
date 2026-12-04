import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import ai_editor_contract as contract
from orchestrator.vision import window_catalog


class ContextEvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = {"product": "测试商品", "delivery_mode": "preview"}
        self.shots = []
        for n in (1, 2, 3):
            source = self.root / f"source{n}.mp4"
            source.write_bytes(f"media-{n}".encode())
            fact = {"view": "桌面上的盒子", "before": "盒子静置", "action": "展示盒子",
                    "after": "盒子仍可见", "continuity": "同一盒子", "limits": "",
                    "label": "", "confidence": .9, "start_us": 600000,
                    "last_frame_us": 900000, "end_us": 900001}
            other = {**fact, "action": "展示标签", "start_us": 1000000,
                     "last_frame_us": 1100000, "end_us": 1100001}
            source_identity = contract.source_identity(source)
            self.shots.append({"shot_id": f"s{n}", "video": source_identity["path"],
                "source_identity": source_identity, "source_sha256": contract.file_sha256(source),
                "source_start": 0, "source_end": 4, "status": "ready_for_matching",
                "overview": "测试画面", "facts": [fact, other], "unknown": []})
        self.table = {"schema": window_catalog.SCHEMA, "ok": True, "pending_items": [],
                      "product": {"product": "测试商品"}, "sources": [s["video"] for s in self.shots],
                      "shots": self.shots}
        self.table["catalog_id"] = contract.digest(self.table)
        self.segments = [self.segment(n, self.shots[n-1]) for n in (1, 2, 3)]

    def segment(self, index, shot):
        item = {"index": index, "text": f"观察第{index}段", "video": shot["video"],
                "shot_id": shot["shot_id"], "temporary_shot_id": shot["shot_id"],
                "source_start": .4, "source_end": 1.4, "duration": 1.0,
                "segment_us": 1000000, "video_speed": 1.0, "speed_range_override": [1.0, 1.0],
                "preferred_speed": 1.0, "sentence_kind": "product_intro", "selling_points": [],
                "uncovered_selling_points": [], "selection_mode": "ai_editor"}
        sentence = {"kind": "product_intro", "selling_points": []}
        observation = {"basis": "catalog_window", "observation": "桌面显示一个盒子", "reason": "观察到盒子",
                       "confidence": .9, "time_sensitive": True,
                       "evidence_intervals_us": [{"start": 600000, "end": 933333}]}
        identity = {"model": "fixture", "catalog_id": self.table["catalog_id"],
                    "editorial_rules": contract.rules_identity(self.manifest)}
        item["ai_selection"] = contract.make_receipt(item, index=index, sentence=sentence,
            observation=observation, source_identity=shot["source_identity"], identity=identity)
        item["ai_selection"]["catalog_reference"] = {"catalog_id": self.table["catalog_id"],
            "source_sha256": shot["source_sha256"], "facts": [{"id": shot["shot_id"] + "/1", **shot["facts"][0]}]}
        assert contract.validate_segment_receipt(item, index=index, manifest=self.manifest)["ok"]
        return item

    def check(self, segments=None, table=None, **kwargs):
        return contract.validate_context_evidence(self.segments if segments is None else segments,
            self.table if table is None else table, manifest=kwargs.pop("manifest", self.manifest), **kwargs)

    def reference(self, owner=2, neighbor=1, ids=None):
        self.segments[owner-1]["ai_selection"]["context_evidence"] = [
            {"index": neighbor, "fact_ids": ids or [f"s{neighbor}/1"]}]

    def test_real_adjacent_selected_display_fact_is_accepted(self):
        self.reference()
        self.segments[1]["ai_selection"]["support_type"] = "context"
        self.assertTrue(self.check()["ok"])

    def test_unselected_fact_in_same_visible_window_is_not_a_dependency(self):
        self.reference(ids=["s1/2"])
        self.assertIn("CONTEXT_EVIDENCE_FACT_NOT_SELECTED:2:1", self.check()["reasons"])

    def test_dependency_may_use_a_selected_part_of_a_multi_shot_neighbor(self):
        first = copy.deepcopy(self.segments[0])
        second = self.segment(1, self.shots[2])
        self.segments[0]["multi_shot"] = True
        self.segments[0]["span_parts"] = [first, second]
        self.reference(ids=["s3/1"])
        self.assertTrue(self.check()["ok"])

    def test_unknown_nonadjacent_missing_and_noninteger_targets_are_rejected(self):
        self.reference(owner=1, neighbor=3)
        self.assertIn("CONTEXT_EVIDENCE_NOT_ADJACENT:1:3", self.check()["reasons"])
        self.reference(owner=1, neighbor=2)
        self.assertIn("CONTEXT_EVIDENCE_TARGET_INVALID:1:2", self.check([self.segments[0], self.segments[2]])["reasons"])
        self.segments[0]["ai_selection"]["context_evidence"] = [{"index": True, "fact_ids": ["s2/1"]}]
        self.assertIn("CONTEXT_EVIDENCE_FORMAT_INVALID:1", self.check()["reasons"])

    def test_replaced_neighbor_or_changed_fact_does_not_preserve_reference(self):
        self.reference()
        changed = copy.deepcopy(self.segments)
        changed[0] = self.segment(1, self.shots[2])
        self.assertIn("CONTEXT_EVIDENCE_FACT_NOT_SELECTED:2:1", self.check(changed)["reasons"])
        changed = copy.deepcopy(self.segments)
        changed[0]["ai_selection"]["catalog_reference"]["facts"][0]["action"] = "伪造动作"
        self.assertIn("CONTEXT_EVIDENCE_TARGET_INVALID:2:1", self.check(changed)["reasons"])

    def test_catalog_identity_window_and_final_placement_are_bound(self):
        self.reference()
        altered = copy.deepcopy(self.table)
        altered["shots"][0]["facts"][0]["action"] = "已被修改"
        self.assertIn("CONTEXT_EVIDENCE_CATALOG_INVALID", self.check(table=altered)["reasons"])
        changed = copy.deepcopy(self.segments)
        changed[0]["source_start"] = .8
        self.assertIn("CONTEXT_EVIDENCE_TARGET_INVALID:2:1", self.check(changed)["reasons"])
        cuts = {n: [{"shot_id": f"s{n}", "video": self.shots[n-1]["video"],
                     "start_us": 400000, "end_us": 1400000}] for n in (1, 2, 3)}
        self.assertTrue(self.check(placed_cuts=cuts)["ok"])
        cuts[1][0]["start_us"] = 700000
        self.assertIn("CONTEXT_EVIDENCE_FACT_NOT_SELECTED:2:1", self.check(placed_cuts=cuts)["reasons"])

    def test_final_guard_only_requires_the_borrowed_fact_to_survive(self):
        target = self.segments[0]
        target["ai_selection"]["catalog_reference"]["facts"].append({"id": "s1/2", **self.shots[0]["facts"][1]})
        target["ai_selection"]["evidence_intervals_us"].append({"start": 1000000, "end": 1133333})
        self.reference(ids=["s1/2"])
        cuts = {n: [{"shot_id": f"s{n}", "video": self.shots[n-1]["video"],
                     "start_us": 400000, "end_us": 1400000}] for n in (1, 2, 3)}
        cuts[1][0]["start_us"] = 950000
        self.assertTrue(self.check(placed_cuts=cuts)["ok"])

    def test_sparse_indices_do_not_turn_missing_sentence_into_neighbor(self):
        self.reference(owner=1, neighbor=2)
        self.assertFalse(self.check([self.segments[0], self.segments[2]])["ok"])
        self.assertFalse(self.check([self.segments[0], {"index": 2}, self.segments[2]])["ok"])

    def test_legacy_without_context_does_not_require_a_catalog(self):
        self.assertTrue(contract.validate_context_evidence([{"text": "旧稿"}], None)["ok"])

    def test_context_support_requires_a_reference_before_normal_or_recovery_write(self):
        from orchestrator.application.engine import OrchestrationEngine
        archived = self.root / window_catalog.FILENAME
        archived.write_text(json.dumps(self.table, ensure_ascii=False), encoding="utf-8")
        for stage in (None, "draft_write"):
            for refs in (None, []):
                with self.subTest(stage=stage, refs=refs):
                    segments = copy.deepcopy(self.segments)
                    receipt = segments[1]["ai_selection"]
                    receipt["support_type"] = "context"
                    if refs is not None:
                        receipt["context_evidence"] = refs
                    self.assertTrue(contract.validate_segment_receipt(
                        segments[1], index=2, manifest=self.manifest)["ok"])
                    self.assertTrue(contract.has_context_evidence(segments))
                    self.assertEqual(contract.validate_context_evidence(segments, None)["reasons"],
                                     ["CONTEXT_EVIDENCE_REQUIRED:2"])
                    engine = object.__new__(OrchestrationEngine)
                    engine.m = {**self.manifest, "segments": segments, "recovery_stage": stage}
                    engine.report_dir = self.root
                    engine.base_dir = self.root
                    result = engine.write_draft([], None)
                    self.assertEqual(result["status"], "CONTEXT_EVIDENCE_INVALID")
                    self.assertEqual(result["reasons"], ["CONTEXT_EVIDENCE_REQUIRED:2"])
        legacy = object.__new__(OrchestrationEngine)
        legacy.m = {**self.manifest, "segments": self.segments}
        legacy.report_dir = self.root / "no-table"
        legacy.base_dir = self.root
        self.assertIsNone(legacy._context_evidence_gate())

    def test_preview_illustration_can_supply_visible_fact_but_never_formal_proof(self):
        target = self.segments[0]
        points = [{"id": "p1", "text": target["text"]}]
        target.update(sentence_kind="selling_point", selling_points=points,
                      uncovered_selling_points=points, visual_role="illustration", preview_only=True)
        target["ai_selection"].update(judgment="illustration", sentence_kind="selling_point",
                                      selling_points=points, supported_point_ids=[])
        self.reference()
        self.assertTrue(self.check()["ok"])
        self.assertFalse(contract.validate_segment_receipt(target, index=1, manifest=self.manifest)["ok"])
        self.assertTrue(contract.validate_preview_illustration_receipt(
            target, index=1, manifest=self.manifest, verify_source=True)["ok"])
        self.assertFalse(self.check(manifest={**self.manifest, "delivery_mode": "formal"})["ok"])
        target["ai_selection"]["supported_point_ids"] = ["p1"]
        self.assertFalse(self.check()["ok"])
        self.assertFalse(contract.validate_preview_illustration_receipt(target, index=1, manifest=self.manifest)["ok"])
        target["ai_selection"]["supported_point_ids"] = []
        Path(target["video"]).write_bytes(b"changed-fixture-media")
        check = contract.validate_preview_illustration_receipt(target, index=1, manifest=self.manifest, verify_source=True)
        self.assertIn("CATALOG_SOURCE_CONTENT_CHANGED", check["reasons"])

    def test_engine_rechecks_archived_catalog_before_write_and_after_placement(self):
        from orchestrator.application.engine import OrchestrationEngine
        self.reference()
        archived = self.root / window_catalog.FILENAME
        archived.write_text(json.dumps(self.table, ensure_ascii=False), encoding="utf-8")
        engine = object.__new__(OrchestrationEngine)
        engine.m = {**self.manifest, "segments": self.segments, "recovery_stage": "draft_write"}
        engine.report_dir = self.root
        engine.base_dir = self.root
        self.assertIsNone(engine._context_evidence_gate())
        clips = [SimpleNamespace(raw_index=n-1, visual_missing=False, source_start=.4, duration=1.,
                 video_speed=1., temporary_shot_id=f"s{n}", video=self.shots[n-1]["video"]) for n in (1, 2, 3)]
        self.assertIsNone(engine._context_evidence_gate(clips))
        clips[0].source_start = .8
        self.assertIn("CONTEXT_EVIDENCE_FACT_NOT_SELECTED:2:1", engine._context_evidence_gate(clips)["reasons"])
        self.assertEqual(engine.write_draft(clips, None)["status"], "CONTEXT_EVIDENCE_INVALID")
        engine.m["material_catalog_file"] = str(archived)
        engine.report_dir = self.root / "another_run"
        self.assertIn("CONTEXT_EVIDENCE_CATALOG_REQUIRED", engine._context_evidence_gate()["reasons"])
        engine.m.pop("recovery_stage")
        self.assertIsNone(engine._context_evidence_gate())
        engine.report_dir = self.root
        archived.write_text("{}", encoding="utf-8")
        self.assertIn("CONTEXT_EVIDENCE_CATALOG_INVALID", engine._context_evidence_gate()["reasons"])


if __name__ == "__main__":
    unittest.main()
