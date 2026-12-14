import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import ai_editor_contract as contract, visual_qc_contract
from orchestrator.application import cli
from orchestrator.selection import ai_editor as editor
from orchestrator.runtime.task_log import result_contract


class SelectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = {"category": "weipin", "selection_mode": "ai_editor", "head_trim_s": 0,
            "tail_trim_s": 0, "tail_pad_s": 0, "segments": [
                {"text": "柔软的表层", "audio_duration_us": 1_000_000},
                {"text": "面层纹路很细腻", "audio_duration_us": 1_000_000}]}
        self.shots, self.sentences, self.reviews, self.rows = [], [], {}, []
        for i, text in enumerate(self.manifest["segments"], 1):
            video = self.root / f"source{i}.mp4"
            video.write_bytes(b"synthetic source")
            sid = f"shot{i}"
            self.shots.append({"shot_id": sid, "video": str(video), "source_start": 0,
                "source_end": 10, "duration": 10, "status": "ready_for_matching"})
            self.sentences.append({"index": i, "text": text["text"], "kind": "selling_point",
                "selling_points": [{"id": "p1", "text": text["text"]}], "candidate_ids": [sid], "scene_ids": []})
            self.reviews[str(i)] = [{"shot_id": sid, "verdict": "matched", "same_product": True,
                "basis": "visible_result", "observation": "合成夹具的可见特点", "reason": "对应当前具体卖点",
                "confidence": .9, "supported_point_ids": ["p1"], "time_sensitive": False,
                "scene_ids": [], "source_identity": contract.source_identity(video),
                "evidence_intervals_us": [{"start": 2_000_000, "end": 2_500_000}]}]
            self.rows.append({"index": i, "parts": [{"shot_id": sid, "audio_duration_us": 1_000_000,
                                                    "source_start_us": 2_000_000}]})
        self.analysis = {"shots": self.shots}

    def plan(self):
        return {"schema": contract.PLAN_SCHEMA, "policy_version": contract.POLICY_VERSION,
            "sentences": copy.deepcopy(self.sentences), "reviews": copy.deepcopy(self.reviews),
            "display_reviews": [], "rows": copy.deepcopy(self.rows), "coverage": {},
            "identity": {"model": "offline", "manifest_sha256": contract.digest(self.manifest),
                "timing_sha256": contract.digest(None), "analysis_sha256": contract.digest(self.analysis),
                "editorial_rules": contract.rules_identity(self.manifest)}}

    def test_continuation_inpoint_cannot_reopen_unreviewed_source_prefix(self):
        self.manifest["segments"][1]["audio_duration_us"] = 4_000_000
        self.shots[1].update(source_end=20, material_duration_us=20_000_000)
        plan = self.plan()
        plan["rows"][1]["parts"][0].update(audio_duration_us=4_000_000, source_start_us=0)
        plan["reviews"]["2"][0].update(review_window_us={"start": 8_500_000, "end": 10_500_000},
            evidence_intervals_us=[{"start": 9_000_000, "end": 10_000_000}])
        with self.assertRaisesRegex(ValueError, "SOURCE_TOO_SHORT"):
            editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)

    def broken_window(self):
        plan = self.plan()
        plan["reviews"]["2"][0]["evidence_intervals_us"] = [{"start": 1_000_000, "end": 8_000_000}]
        plan["rows"][1]["parts"][0]["source_start_us"] = 6_000_000
        return plan

    def test_completed_scarce_reuse_expansion_survives_next_sentence_interruption(self):
        plan = self.plan()
        for row in plan["rows"]:
            row["scarce_reuse_reason"] = "only one initial candidate"
        pending = {"checked": 0, "total": 1, "exhausted": False,
                   "feasible": True, "failed_calls": 0, "uncertain": 0}
        plan["coverage"] = {"1": dict(pending), "2": dict(pending)}
        completed = {**pending, "checked": 1, "exhausted": True}
        reviews = copy.deepcopy(self.reviews["1"])
        with patch.object(editor, "_call", return_value={"rows": copy.deepcopy(plan["rows"])}), \
                patch.object(editor, "_review_pool", side_effect=[(reviews, completed), TimeoutError("interrupted")]):
            with self.assertRaisesRegex(TimeoutError, "interrupted"):
                editor._edit_plan(self.manifest, self.analysis, plan, self.root)

        saved = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["reviews"]["1"], reviews)
        self.assertEqual(saved["coverage"]["1"], completed)
        self.assertEqual(saved["coverage"]["2"], pending)
        self.assertFalse(saved.get("ok", False))
        saved["_resume_rows"] = True
        with patch.object(editor, "_call", side_effect=AssertionError("editor request repeated")), \
                patch.object(editor, "_review_pool", side_effect=TimeoutError("second sentence")) as review:
            with self.assertRaisesRegex(TimeoutError, "second sentence"):
                editor._edit_plan(self.manifest, self.analysis, saved, self.root)
        self.assertEqual(review.call_count, 1)
        self.assertEqual(review.call_args.args[1]["index"], 2)

    def test_interrupted_expansion_still_requires_editor_to_see_full_inventory(self):
        plan = self.plan()
        for row in plan["rows"]:
            row["scarce_reuse_reason"] = "only one initial candidate"
        pending = {"checked": 0, "total": 1, "exhausted": False,
                   "feasible": True, "failed_calls": 0, "uncertain": 0}
        complete = {**pending, "checked": 1, "exhausted": True}
        plan["coverage"] = {"1": dict(pending), "2": dict(pending)}
        with patch.object(editor, "_call", side_effect=[{"rows": copy.deepcopy(plan["rows"])},
                                                       RuntimeError("before second edit")]), \
                patch.object(editor, "_review_pool", side_effect=[
                    (copy.deepcopy(self.reviews["1"]), complete),
                    (copy.deepcopy(self.reviews["2"]), complete)]):
            with self.assertRaisesRegex(RuntimeError, "before second edit"):
                editor._edit_plan(self.manifest, self.analysis, plan, self.root)

        saved = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["scarce_reuse_expansion_pending"])
        self.assertTrue(saved["coverage"]["1"]["exhausted"])
        self.assertTrue(saved["coverage"]["2"]["exhausted"])
        saved["_resume_rows"] = True
        refreshed_rows = copy.deepcopy(self.rows)
        with patch.object(editor, "_call", return_value={"rows": refreshed_rows}) as call, \
                patch.object(editor, "_review_pool", side_effect=AssertionError("expansion repeated")), \
                patch.object(editor, "_repair_reviewed_rows", side_effect=RuntimeError("after second edit")):
            with self.assertRaisesRegex(RuntimeError, "after second edit"):
                editor._edit_plan(self.manifest, self.analysis, saved, self.root)
        self.assertEqual(call.call_count, 1)
        persisted = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        self.assertNotIn("scarce_reuse_expansion_pending", persisted)
        self.assertEqual(persisted["rows"], refreshed_rows)
        persisted["_resume_rows"] = True
        with patch.object(editor, "_call", side_effect=AssertionError("second edit repeated")), \
                patch.object(editor, "_repair_reviewed_rows", side_effect=RuntimeError("resumed after edit")):
            with self.assertRaisesRegex(RuntimeError, "resumed after edit"):
                editor._edit_plan(self.manifest, self.analysis, persisted, self.root)

    def test_prepare_restores_pending_second_edit_for_same_inputs(self):
        plan = self.plan()
        identity = {"model": "offline", "manifest_sha256": contract.digest(self.manifest),
                    "timing_sha256": contract.digest(None), "analysis_sha256": editor._analysis_digest(self.analysis),
                    "presentation_policy_version": contract.presentation.VERSION,
                    "policy_version": contract.POLICY_VERSION,
                    "editorial_rules": contract.rules_identity(self.manifest)}
        plan["identity"] = identity
        plan["resume_identity"] = {**identity, "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}
        plan["presentation_policy_version"] = contract.presentation.VERSION
        plan["scarce_reuse_expansion_pending"] = True
        folder = self.root / "ai_editor"
        folder.mkdir()
        editor._save(folder / "plan.json", plan)
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_cached_row_feasible", return_value=True), \
                patch.object(editor, "_prepare_presentations"), \
                patch.object(editor, "_edit_with_review_fallback", side_effect=ValueError("stop after restore")) as edit:
            result = editor.prepare(self.manifest, self.analysis, self.root)
        self.assertTrue(result["ai_editor_plan"]["scarce_reuse_expansion_pending"])
        self.assertTrue(edit.call_args.args[2]["scarce_reuse_expansion_pending"])

    def test_short_alternative_returns_to_placement_before_reading_rest_of_pool(self):
        sentence = copy.deepcopy(self.sentences[0])
        shots = {f"s{i}":{**self.shots[0], "shot_id":f"s{i}"} for i in range(24)}
        sentence["candidate_ids"] = list(shots)
        def reviewed(_manifest, _sentence, shot, _directory, **kwargs):
            return {**copy.deepcopy(self.reviews["1"][0]),"shot_id":shot["shot_id"]}
        def serial(ids, _shots, _directory, call, **kwargs):
            return ((sid,call(sid)) for sid in ids)
        with patch.object(editor,"_review",side_effect=reviewed), patch.object(editor,"_iter_review_round",side_effect=serial), \
             patch.object(editor,"_cached_reviews_feasible",side_effect=lambda m,s,shots,rows,a:bool(rows)):
            reviews, coverage = editor._review_pool(self.manifest,sentence,shots,self.root,{},
                                                    exhaustive=True,stop_at_short_alternative=True)
        self.assertEqual(len(reviews),editor.ROUND_SIZE)
        self.assertTrue(coverage["feasible"])
        self.assertFalse(coverage["exhausted"])

    def test_matched_infeasible_evidence_stops_before_full_pool(self):
        sentence = copy.deepcopy(self.sentences[0])
        shots = {}
        for i in range(24):
            sid = f'candidate{i}'
            shots[sid] = {**self.shots[0], 'shot_id': sid}
        sentence['candidate_ids'] = list(shots)
        def reviewed(_manifest, _sentence, shot, _directory, **kwargs):
            return {**copy.deepcopy(self.reviews['1'][0]), 'shot_id': shot['shot_id'],
                    'evidence_intervals_us': [{'start': 1_000_000, 'end': 8_000_000}]}
        def serial(ids, _shots, _directory, call, **kwargs):
            return ((sid, call(sid)) for sid in ids)
        with patch.object(editor, '_review', side_effect=reviewed), patch.object(editor, '_iter_review_round', side_effect=serial):
            reviews, coverage = editor._review_pool(self.manifest, sentence, shots, self.root, {}, early_window_repair=True)
            self.assertEqual((len(reviews), coverage['checked'], coverage['total']), (8, 8, 24))
            self.assertFalse(coverage['exhausted'])
            self.assertFalse(coverage['feasible'])
            self.assertTrue(coverage['evidence_found'])
            self.assertEqual(coverage['reason'], 'KNOWN_WINDOWS_INFEASIBLE')
            full, full_coverage = editor._review_pool(self.manifest, sentence, shots, self.root, {},
                                                      exhaustive=True, existing_reviews=reviews)
        self.assertEqual(len(full), 24)
        self.assertTrue(full_coverage['exhausted'])
        self.assertFalse(full_coverage['feasible'])

    def test_placement_failure_exhausts_only_failed_sentence_then_retries(self):
        plan = self.plan()
        plan['coverage'] = {'1': {'reason': 'KNOWN_WINDOWS_INFEASIBLE', 'exhausted': False,
                                  'evidence_found': True},
                            '2': {'reason': 'READY', 'exhausted': False}}
        failure = editor.WindowFailure(1, 'shot1', 'EVIDENCE_SPAN_TOO_LONG')
        full = {'checked': 24, 'total': 24, 'exhausted': True, 'feasible': True, 'reason': 'READY',
                'evidence_found': True}
        before = copy.deepcopy(plan['reviews']['2'])
        with patch.object(editor, '_edit_plan', side_effect=[failure, None]) as edit, \
             patch.object(editor, '_review_pool', return_value=(copy.deepcopy(self.reviews['1']), full)) as review:
            editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        self.assertEqual(edit.call_count, 2)
        self.assertEqual(review.call_count, 1)
        self.assertTrue(review.call_args.kwargs['exhaustive'])
        self.assertEqual(review.call_args.args[1]['index'], 1)
        self.assertEqual(plan['reviews']['2'], before)
        self.assertEqual(plan['review_expansions'][0]['index'], 1)
        self.assertTrue(plan['_resume_rows'])

    def test_prepare_continues_an_interrupted_selling_point_fallback_before_editing(self):
        from orchestrator.vision import vision_analyzer

        failure = editor.WindowFailure(1, "shot1", "EVIDENCE_SPAN_TOO_LONG")
        steps = []
        interrupt = False

        def review(_manifest, sentence, shots, directory, timing, **kwargs):
            index = sentence["index"]
            exhaustive = kwargs.get("exhaustive", False)
            steps.append(("review", index, exhaustive, kwargs.get("stop_at_short_alternative")))
            if exhaustive and interrupt:
                raise KeyboardInterrupt
            feasible = index == 2 or exhaustive
            coverage = {"checked": 1, "exhausted": False, "feasible": feasible, "uncertain": 0,
                        "reason": "READY" if feasible else "KNOWN_WINDOWS_INFEASIBLE"}
            return copy.deepcopy(self.reviews[str(index)]), coverage

        def edit(_manifest, _analysis, plan, directory, timing):
            steps.append(("edit",))
            plan["ok"] = False
            plan["rows"] = copy.deepcopy(self.rows)
            if not plan["coverage"]["1"]["feasible"]:
                raise failure
            plan.update(ok=True, phase="selection_complete")

        def prepare(root):
            return editor.prepare(self.manifest, self.analysis, root)["ai_editor_plan"]

        with (patch.object(vision_analyzer, "needs_vision", return_value=False),
              patch.object(editor, "_inventory", return_value=copy.deepcopy(self.sentences)),
              patch.object(editor, "_review_pool", side_effect=review),
              patch.object(editor, "_edit_plan", side_effect=edit)):
            expected = prepare(self.root / "uninterrupted")
            steps.clear()
            interrupt = True
            with self.assertRaises(KeyboardInterrupt):
                prepare(self.root / "interrupted")
            saved = json.loads((self.root / "interrupted/ai_editor/plan.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["pending_selling_point_review"]["index"], 1)
            self.assertFalse(saved["ok"])

            steps.clear()
            interrupt = False
            actual = prepare(self.root / "interrupted")
            self.assertEqual(steps, [("review", 1, True, True), ("edit",)])
            for field in ("ok", "phase", "rows", "reviews", "coverage", "review_expansions"):
                self.assertEqual(actual[field], expected[field], field)

            saved["rows"][0]["parts"][0]["source_start_us"] += 1
            state = self.root / "interrupted/ai_editor/plan.json"
            state.write_text(json.dumps(saved), encoding="utf-8")
            steps.clear()
            prepare(self.root / "interrupted")
            self.assertNotEqual(steps[:1], [("review", 1, True, True)])

    def nested_short_window_plan(self):
        plan = self.plan()
        plan['sentences'][0].update(audio_durations_us=[1_000_000], experiment_role='other')
        plan['coverage'] = {'1': {'reason': 'KNOWN_WINDOWS_INFEASIBLE', 'exhausted': False,
                                  'evidence_found': True}}
        old = plan['reviews']['1'][0]
        old.update(evidence_intervals_us=[{'start': 2_000_000, 'end': 5_000_000},
                                          {'start': 2_000_000, 'end': 2_800_000}],
                   claim_checks=[{'id': 'p1', 'action_us': 2_000_000, 'result_us': 2_700_000}])
        fresh = {**copy.deepcopy(old), 'evidence_intervals_us': [{'start': 2_000_000, 'end': 2_800_000}],
                 'review_window_us': {'start': 1_500_000, 'end': 3_500_000},
                 'observation': '重新复看短窗口后的实际画面'}
        return plan, copy.deepcopy(old), fresh

    def test_nested_window_is_reobserved_before_expanding_the_pool(self):
        plan, old, fresh = self.nested_short_window_plan()
        failure = editor.WindowFailure(1, 'shot1', 'EVIDENCE_SPAN_TOO_LONG')
        other_sentence = copy.deepcopy(plan['reviews']['2'])
        with patch.object(editor, '_edit_plan', side_effect=[failure, None]) as edit, \
             patch.object(editor, '_locate_window', return_value=fresh) as locate, \
             patch.object(editor, '_review_pool') as pool:
            editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        self.assertEqual(edit.call_count, 2)
        pool.assert_not_called()
        self.assertEqual(locate.call_count, 1)
        self.assertEqual(locate.call_args.args[1]['candidate_windows'],
                         [{'shot_id': 'shot1', 'start': 2.0, 'end': 2.8}])
        self.assertEqual(plan['reviews']['1'][0]['observation'], fresh['observation'])
        self.assertNotEqual(plan['reviews']['1'][0]['observation'], old['observation'])
        self.assertEqual(plan['reviews']['2'], other_sentence)
        self.assertEqual(plan['short_window_relooks']['1']['status'], 'done')
        self.assertTrue(plan['short_window_relooks']['1']['accepted'])

    def test_unconfirmed_short_window_retains_original_and_uses_existing_fallback(self):
        plan, old, _ = self.nested_short_window_plan()
        failure = editor.WindowFailure(1, 'shot1', 'EVIDENCE_SPAN_TOO_LONG')
        full = {'checked': 1, 'total': 1, 'exhausted': True, 'feasible': False,
                'reason': 'KNOWN_WINDOWS_INFEASIBLE', 'evidence_found': True}
        with patch.object(editor, '_edit_plan', side_effect=[failure, failure]), \
             patch.object(editor, '_locate_window', return_value=None), \
             patch.object(editor, '_review_pool', return_value=([old], full)) as pool:
            with self.assertRaises(editor.WindowFailure):
                editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        pool.assert_called_once()
        self.assertEqual(plan['reviews']['1'][0], old)
        self.assertFalse(plan['short_window_relooks']['1']['accepted'])
        shots = {row['shot_id']: row for row in self.analysis['shots']}
        with patch.object(editor, '_locate_window') as locate:
            self.assertFalse(editor._short_window_relook(
                self.manifest, plan['sentences'][0], shots, plan, self.root, None))
        locate.assert_not_called()  # A second stage attempt cannot reset this budget.

    def test_interrupted_relook_reuses_frozen_target_and_refuses_changed_source(self):
        plan, old, fresh = self.nested_short_window_plan()
        failure = editor.WindowFailure(1, 'shot1', 'EVIDENCE_SPAN_TOO_LONG')
        with patch.object(editor, '_edit_plan', side_effect=failure), \
             patch.object(editor, '_locate_window', side_effect=ValueError('AI_EDITOR_CALL_FAILED:NETWORK_ERROR')):
            with self.assertRaisesRegex(ValueError, 'AI_EDITOR_CALL_FAILED'):
                editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        persisted = json.loads((self.root / 'plan.json').read_text(encoding='utf-8'))
        self.assertEqual(persisted['short_window_relooks']['1']['status'], 'planned')
        self.assertEqual(persisted['reviews']['1'][0], old)
        with patch.object(editor, '_edit_plan', side_effect=[failure, None]), \
             patch.object(editor, '_locate_window', return_value=fresh) as locate:
            editor._edit_with_review_fallback(self.manifest, self.analysis, persisted, self.root, None)
        self.assertEqual(locate.call_args.args[1]['candidate_windows'],
                         [{'shot_id': 'shot1', 'start': 2.0, 'end': 2.8}])
        invalid_plan = self.nested_short_window_plan()[0]
        invalid_plan['short_window_relooks'] = {'1': {**persisted['short_window_relooks']['1'],
                                                       'status': 'planned', 'start_us': 2_000_001}}
        with patch.object(editor, '_edit_plan', side_effect=failure), \
             patch.object(editor, '_locate_window') as locate:
            with self.assertRaisesRegex(ValueError, 'AI_EDITOR_SHORT_WINDOW_IDENTITY_CHANGED'):
                editor._edit_with_review_fallback(self.manifest, self.analysis, invalid_plan, self.root, None)
        locate.assert_not_called()
        changed_plan = self.nested_short_window_plan()[0]
        changed_plan['short_window_relooks'] = {'1': {**persisted['short_window_relooks']['1'], 'status': 'planned'}}
        Path(self.shots[0]['video']).write_bytes(b'changed source')
        with patch.object(editor, '_edit_plan', side_effect=failure), \
             patch.object(editor, '_locate_window') as locate:
            with self.assertRaisesRegex(ValueError, 'AI_EDITOR_SHORT_WINDOW_IDENTITY_CHANGED'):
                editor._edit_with_review_fallback(self.manifest, self.analysis, changed_plan, self.root, None)
        locate.assert_not_called()

    def test_absorption_group_never_uses_single_sentence_relook(self):
        plan, _, _ = self.nested_short_window_plan()
        plan['sentences'][0]['experiment_role'] = 'absorption'
        shots = {row['shot_id']: row for row in self.analysis['shots']}
        with patch.object(editor, '_locate_window') as locate:
            self.assertFalse(editor._short_window_relook(
                self.manifest, plan['sentences'][0], shots, plan, self.root, None))
        locate.assert_not_called()

    def test_existing_continuity_group_never_uses_single_sentence_relook(self):
        plan, _, _ = self.nested_short_window_plan()
        plan['rows'][0]['continuity_key'] = 'group-a'
        shots = {row['shot_id']: row for row in self.analysis['shots']}
        with patch.object(editor, '_locate_window') as locate:
            self.assertFalse(editor._short_window_relook(
                self.manifest, plan['sentences'][0], shots, plan, self.root, None))
        locate.assert_not_called()

    def test_mismatches_keep_searching_until_feasible_match(self):
        sentence = copy.deepcopy(self.sentences[0])
        shots = {f'candidate{i}': {**self.shots[0], 'shot_id': f'candidate{i}'} for i in range(24)}
        sentence['candidate_ids'] = list(shots)
        def reviewed(_manifest, _sentence, shot, _directory, **kwargs):
            if shot['shot_id'] == 'candidate15':
                return {'shot_id': shot['shot_id'], 'verdict': 'uncertain',
                        'error': 'AI_EDITOR_CALL_FAILED:REQUEST_TIMEOUT'}
            if shot['shot_id'] == 'candidate16':
                return {**copy.deepcopy(self.reviews['1'][0]), 'shot_id': shot['shot_id']}
            return {'shot_id': shot['shot_id'], 'verdict': 'mismatch', 'reason': 'not the selling point'}
        def serial(ids, _shots, _directory, call, **kwargs):
            return ((sid, call(sid)) for sid in ids)
        with patch.object(editor, '_review', side_effect=reviewed), \
             patch.object(editor, '_iter_review_round', side_effect=serial):
            reviews, coverage = editor._review_pool(self.manifest, sentence, shots, self.root, {}, early_window_repair=True)
        self.assertTrue(coverage['feasible'])
        self.assertTrue(coverage['evidence_found'])
        self.assertIn('candidate16', {r['shot_id'] for r in reviews})
        self.assertEqual(coverage['checked'], 24)

    def test_placement_failure_remains_failure_after_full_pool(self):
        plan = self.plan()
        plan['coverage'] = {'1': {'reason': 'KNOWN_WINDOWS_INFEASIBLE', 'exhausted': False,
                                  'evidence_found': True}}
        failure = editor.WindowFailure(1, 'shot1', 'EVIDENCE_SPAN_TOO_LONG')
        full = {'checked': 24, 'total': 24, 'exhausted': True, 'feasible': False,
                'reason': 'KNOWN_WINDOWS_INFEASIBLE', 'evidence_found': True}
        with patch.object(editor, '_edit_plan', side_effect=[failure, failure]), \
             patch.object(editor, '_review_pool', return_value=(copy.deepcopy(self.reviews['1']), full)) as review:
            with self.assertRaises(editor.WindowFailure):
                editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        self.assertEqual(review.call_count, 1)

    def test_long_matched_evidence_seeds_placement_without_more_reviews(self):
        plan = self.plan()
        plan['rows'][0] = {'index': 1, 'parts': [], 'reason': 'no short window yet'}
        plan['reviews']['1'][0]['evidence_intervals_us'] = [{'start': 1_000_000, 'end': 8_000_000}]
        failure = ValueError('AI_EDITOR_NO_SELECTION:1')
        self.assertTrue(editor._retrieve_empty_selection(
            self.manifest, self.analysis, plan, failure, None))
        self.assertEqual(plan['rows'][0]['parts'][0]['shot_id'], 'shot1')
        self.assertIn('window or continuity repair', plan['rows'][0]['reason'])

    def test_out_of_range_matched_evidence_seeds_guarded_start_for_placement(self):
        plan = self.plan()
        plan['rows'][0] = {'index': 1, 'parts': [], 'reason': 'no short window yet'}
        self.manifest['head_trim_s'] = 0.3
        plan['reviews']['1'][0]['evidence_intervals_us'] = [{'start': 0, 'end': 2_133_333}]
        self.analysis['shots'][0].update(source_end=2.133333, duration=2.133333,
                                         material_duration_us=2_133_333)
        failure = ValueError('AI_EDITOR_NO_SELECTION:1')
        self.assertTrue(editor._retrieve_empty_selection(
            self.manifest, self.analysis, plan, failure, None))
        part = plan['rows'][0]['parts'][0]
        self.assertEqual(part['shot_id'], 'shot1')
        self.assertEqual(part['source_start_us'], 300_000)

    def test_empty_out_of_range_places_before_earlier_span_repair(self):
        plan = self.plan()
        self.manifest['head_trim_s'] = 0.3
        plan['reviews']['1'][0]['evidence_intervals_us'] = [{'start': 1_000_000, 'end': 8_000_000}]
        plan['rows'][0]['parts'][0]['source_start_us'] = 1_000_000
        plan['rows'][1] = {'index': 2, 'parts': [], 'reason': 'model left empty for out-of-range'}
        plan['reviews']['2'][0]['evidence_intervals_us'] = [{'start': 0, 'end': 2_133_333}]
        self.analysis['shots'][1].update(source_end=2.133333, duration=2.133333,
                                         material_duration_us=2_133_333)
        placed = {**copy.deepcopy(plan['reviews']['2'][0]), 'placement_review': True,
                  'placement_verdict': 'suitable', 'verdict': 'matched',
                  'review_window_us': {'start': 300_000, 'end': 2_133_333},
                  'evidence_intervals_us': [{'start': 400_000, 'end': 1_200_000}]}
        order = []

        def place(manifest, sentence, shot, directory, parent=None):
            order.append(sentence['index'])
            return {**placed, 'shot_id': shot['shot_id'],
                    'review_window_us': {'start': round(shot['source_start'] * 1e6),
                                        'end': round(shot['source_end'] * 1e6)},
                    'evidence_intervals_us': [
                        {'start': round(shot['source_start'] * 1e6) + 100_000,
                         'end': round(shot['source_start'] * 1e6) + 900_000}]}

        with patch.object(editor, '_review_placement_window', side_effect=place) as review:
            self.assertTrue(editor._place_empty_matched_evidence(
                self.manifest, self.analysis, plan, self.root, None))
        self.assertEqual(order, [2])
        self.assertEqual(review.call_count, 1)
        self.assertEqual(plan['rows'][1]['parts'][0]['shot_id'], 'shot2')
        self.assertIn('window_review_key', plan['rows'][1]['parts'][0])

    def test_retryable_failed_placement_attempt_can_rerun(self):
        plan = self.plan()
        shot = self.analysis['shots'][0]
        window = (2_000_000, 4_000_000)
        key = contract.digest([
            'placement', plan['sentences'][0], shot['shot_id'],
            contract.source_identity(shot['video']), window,
            plan['reviews']['1'][0].get('evidence_intervals_us')])[:24]
        plan['window_repair_attempts'] = {
            key: {'index': 1, 'shot_id': 'shot1',
                  'window_us': {'start': window[0], 'end': window[1]},
                  'status': 'failed',
                  'reason': 'AI_EDITOR_CALL_FAILED:vision request failed [DEADLINE_EXCEEDED]',
                  'mode': 'placement'}}
        reviewed = {**copy.deepcopy(plan['reviews']['1'][0]), 'placement_review': True,
                    'placement_verdict': 'suitable', 'verdict': 'matched',
                    'review_window_us': {'start': window[0], 'end': window[1]},
                    'evidence_intervals_us': [{'start': 2_100_000, 'end': 3_000_000}]}
        with patch.object(editor, '_review_placement_window', return_value=reviewed) as review:
            got = editor._review_proposed_window(
                self.manifest, plan, self.root, plan['sentences'][0], shot, window)
        self.assertEqual(got, key)
        self.assertEqual(review.call_count, 1)
        self.assertEqual(plan['window_repair_attempts'][key]['status'], 'reviewed')

    def test_interrupted_placement_resumes_same_window_at_budget_limit(self):
        plan = self.plan()
        sentence, shot = plan["sentences"][0], self.analysis["shots"][0]
        window = (2_000_000, 4_000_000)
        bounds = {"start": window[0], "end": window[1]}
        plan["window_repair_attempts"] = {
            key: {"index": 1, "status": "rejected"} for key in ("first", "second")}

        with patch.object(editor, "_review_placement_window", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            editor._review_proposed_window(self.manifest, plan, self.root, sentence, shot, window,
                                           attempt_metadata={"original_source_start_us": window[0]})

        interrupted = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        attempts = interrupted["window_repair_attempts"]
        key = next(k for k, attempt in attempts.items() if attempt["status"] == "reviewing")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[key]["window_us"], bounds)

        damaged = copy.deepcopy(interrupted)
        damaged["window_repair_attempts"][key]["window_us"]["end"] += 1
        with patch.object(editor, "_review_placement_window") as review:
            self.assertIsNone(editor._review_proposed_window(
                self.manifest, damaged, self.root, sentence, shot, window))
        review.assert_not_called()

        parent = interrupted["reviews"]["1"][0]
        reviewed = {**parent, "placement_review": True, "placement_verdict": "suitable",
                    "review_window_us": bounds,
                    "evidence_intervals_us": [{"start": 2_100_000, "end": 3_000_000}]}
        with patch.object(editor, "_review_placement_window", return_value=reviewed) as review:
            self.assertEqual(editor._review_proposed_window(
                self.manifest, interrupted, self.root, sentence, shot, window), key)
        self.assertEqual(review.call_args.args[2]["source_start"], 2.0)
        self.assertEqual(review.call_args.args[2]["source_end"], 4.0)
        review.assert_called_once()
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[key]["status"], "reviewed")
        self.assertEqual(attempts[key]["original_source_start_us"], window[0])
        self.assertEqual(interrupted["window_reviews"][key]["evidence_intervals_us"],
                         reviewed["evidence_intervals_us"])

    def test_invalid_inapplicable_taxonomy_is_recorded_without_granting_support(self):
        model = {"sentences": [{**s, "scene_ids": ["absorb_rewet"]} for s in self.sentences], "display_pool_ids": []}
        with patch.object(editor, "_call", return_value=copy.deepcopy(model)):
            result = editor._inventory(self.manifest, self.shots, self.root)
        self.assertEqual(result[0]["scene_ids"], [])
        self.assertEqual(result[0]["inventory_ignored_scene_ids"], ["absorb_rewet"])
        with patch.object(editor, "_call", return_value=model), self.assertRaisesRegex(ValueError, "SCENE_INVALID"):
            editor._inventory({**self.manifest, "category": "zhipin"}, self.shots, self.root)

    def test_suitable_short_window_speeds_up_inside_two_x_when_evidence_is_longer(self):
        plan = self.plan()
        review = {**copy.deepcopy(self.reviews["1"][0]), "placement_review": True,
                  "placement_verdict": "suitable", "sentence_index": 1,
                  "review_window_us": {"start": 2_000_000, "end": 4_000_000},
                  "evidence_intervals_us": [{"start": 2_000_000, "end": 3_500_000}]}
        key = "placement-fit"
        plan["window_reviews"] = {key: review}
        plan["rows"][0]["parts"][0].update(window_review_key=key, source_start_us=2_000_000)
        output = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        segment = output["segments"][0]
        self.assertGreater(segment["video_speed"], 1)
        self.assertLessEqual(segment["video_speed"], 2)
        self.assertEqual(segment["playback_observation"]["kind"], "placement_fit")
        self.assertTrue(contract.validate_segment_receipt(segment, index=1, manifest=self.manifest)["ok"])
        too_long = {**review, "evidence_intervals_us": [{"start": 2_000_000, "end": 4_600_000}],
                    "review_window_us": {"start": 2_000_000, "end": 5_000_000}}
        plan["window_reviews"] = {key: too_long}
        with self.assertRaises(editor.WindowFailure) as caught:
            editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        self.assertEqual(caught.exception.reason, "EVIDENCE_SPAN_TOO_LONG")

    def test_matched_evidence_within_two_x_speeds_up_without_another_look(self):
        plan = self.plan()
        audio = 1_197_812
        evidence = {"start": 4_567_000, "end": 6_851_000}
        self.manifest["segments"][0]["audio_duration_us"] = audio
        plan["sentences"][0]["audio_durations_us"] = [audio]
        plan["rows"][0]["parts"][0]["audio_duration_us"] = audio
        plan["reviews"]["1"][0]["evidence_intervals_us"] = [evidence]
        failure = editor.WindowFailure(1, "shot1", "EVIDENCE_SPAN_TOO_LONG")
        self.assertTrue(editor._speed_fit_reviewed_evidence(
            self.manifest, self.analysis, plan, self.root, failure))
        output = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        segment = output["segments"][0]
        self.assertGreater(segment["video_speed"], 1)
        self.assertLessEqual(segment["video_speed"], 2)
        self.assertLessEqual(segment["source_start"] * 1e6, evidence["start"])
        self.assertGreaterEqual(segment["source_end"] * 1e6, evidence["end"])
        self.assertTrue(contract.validate_segment_receipt(segment, index=1, manifest=self.manifest)["ok"])

    def test_explicit_refill_reuses_speed_fit_for_complete_reviewed_evidence(self):
        self.manifest['segments'][1]['audio_duration_us'] = 1_197_812
        baseline = self.plan()
        baseline['rows'][1]['parts'][0]['audio_duration_us'] = 1_197_812
        matched = editor._assemble(self.manifest, self.analysis, baseline, narration_timing=None, verify_sources=True)
        first = copy.deepcopy(matched['segments'][0])
        review = {**copy.deepcopy(self.reviews['2'][0]),
                  'evidence_intervals_us': [{'start': 4_567_000, 'end': 6_851_000}]}
        request = {**self.manifest, 'ai_refill_indices': [2], 'delivery_mode': 'formal'}
        with patch.object(editor, '_review_pool', return_value=([review],
                {'feasible': False, 'reason': 'KNOWN_WINDOWS_INFEASIBLE'})), \
                patch.object(editor, '_repair_selected_window', return_value=False), \
                patch.object(editor.sentence_continuity, 'repair', return_value=False):
            result = editor.refill_indices(request, self.analysis, matched, [2], self.root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['segments'][0], first)
        self.assertGreater(result['segments'][1]['video_speed'], 1)
        self.assertLessEqual(result['segments'][1]['video_speed'], 2)

    def test_first_tts_match_then_refill_keeps_all_frozen_audio_bindings(self):
        baseline = editor._assemble(self.manifest, self.analysis, self.plan(), narration_timing=None, verify_sources=True)
        self.assertTrue(all(not row.get('audio') for row in baseline['segments']))
        before = copy.deepcopy(baseline['segments'][0])
        audio_files = []
        segments = copy.deepcopy(self.manifest['segments'])
        for index, segment in enumerate(segments, 1):
            audio = self.root / f'frozen-{index}.wav'
            audio.write_bytes(b'fixture')
            audio_files.append(audio)
            segment['audio'] = str(audio)
            segment['timing_certainty'] = 'audio'
        request = {**self.manifest, 'segments': segments, 'ai_refill_indices': [2], 'delivery_mode': 'formal'}
        (self.root / 'shot_match_report.json').write_text(json.dumps(baseline, ensure_ascii=False), encoding='utf-8')
        with patch.object(cli, '_run_shot_analysis', return_value=self.analysis), \
                patch('orchestrator.material_corrections.apply', side_effect=lambda _m, a, _r: a), \
                patch.object(editor, '_review_pool', return_value=(copy.deepcopy(self.reviews['2']), {'feasible': True})):
            result, blocker = cli._temporary_match(request, self.root / 'input.json', self.root)
        self.assertIsNone(blocker, blocker)
        self.assertEqual([str(Path(row['audio']).resolve()) for row in result['segments']],
                         [str(path.resolve()) for path in audio_files])
        preserved = dict(result['segments'][0])
        preserved.pop('audio')
        self.assertEqual(preserved.pop('timing_certainty'), 'audio')
        before.pop('timing_certainty', None)
        self.assertEqual(preserved, before)

    def test_placement_keeps_action_and_result_frames_when_model_shortens_evidence(self):
        shot = {**self.shots[1], "source_start": 3., "source_end": 9.}
        parent = {**self.reviews["2"][0], "claim_checks": [{"id": "p1", "action_us": 4000000,
            "result_us": 8000000}], "supported_point_ids": ["p1"]}
        media = {"start": 3., "end": 9., "before": contract.source_identity(shot["video"]),
                 "times": [3., 4., 5., 6., 7., 8.], "sheet": self.root / "screen.jpg"}
        response = {"verdict": "suitable", "same_product": True, "confidence": .95,
                    "observation": "动作连续", "reason": "可看清动作",
                    "evidence_intervals_us": [{"start": 5000000, "end": 6000000}]}
        sentence = {"index": 2, "text": "演示", "kind": "selling_point", "selling_points": [{"id": "p1"}]}
        with patch.object(editor, "_review_media", return_value=media), patch.object(editor, "_call", return_value=response), \
                patch.object(editor, "_source_frame_us", return_value=33333):
            revised = editor._review_placement_window(self.manifest, sentence, shot, self.root, parent=parent)
        self.assertIn({"start": 4000000, "end": 8033333}, revised["evidence_intervals_us"])
        self.assertEqual(revised["claim_checks"], parent["claim_checks"])

    def test_result_anchor_must_survive_output_fps_and_actual_speed(self):
        plan = self.plan()
        base = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        segment = base["segments"][1]
        end = round(segment["source_end"] * 1e6)
        reviewed = plan["reviews"]["2"][0]
        reviewed["claim_checks"] = [{"id": reviewed["supported_point_ids"][0],
            "action_us": round(segment["source_start"] * 1e6), "result_us": end - 1000}]
        for fps in (30, None, 0, -30):
            with self.subTest(fps=fps), self.assertRaisesRegex(editor.WindowFailure, "RESULT_FRAME_OUTSIDE_CUT"):
                editor._assemble({**self.manifest, "fps": fps}, self.analysis, plan,
                                 narration_timing=None, verify_sources=True)

    def test_failed_window_is_bound_to_source_and_frame_rounded_endpoints(self):
        source = {"path": "video", "size": 100, "mtime_ns": 1}
        feedback = {"failed_windows": [{"source_identity": source, "start_us": 1000000, "end_us": 3000000}]}
        part = {"ai_selection": {"source_identity": source}, "source_start": 1.01, "source_end": 3.01}
        with patch.object(editor, "_source_frame_us", return_value=33333):
            self.assertTrue(editor._repeats_failed_cut(part, feedback))
            self.assertFalse(editor._repeats_failed_cut({**part, "source_start": 1.2}, feedback))
            self.assertFalse(editor._repeats_failed_cut({**part, "source_end": 3.4}, feedback))
            self.assertFalse(editor._repeats_failed_cut({**part, "ai_selection": {"source_identity": {
                **source, "mtime_ns": 2}}}, feedback))

    def test_confirmed_recut_is_retained_when_alternative_pool_has_no_match(self):
        baseline = editor._assemble(self.manifest, self.analysis, self.plan(), narration_timing=None, verify_sources=True)
        self.shots[1].update(source_end=100, action_segments=[{"start": 90, "end": 91}])
        path = self.root / "third.mp4"
        path.write_bytes(b"different alternative")
        self.shots.append({**self.shots[1], "shot_id": "third", "video": str(path)})
        review = {**self.reviews["2"][0], "evidence_intervals_us": [{"start": 90_200_000, "end": 90_700_000}]}
        request = {**self.manifest, "ai_refill_indices": [2], "ai_refill_feedback": {"2": {
            "claim": self.manifest["segments"][1]["text"], "observed": "omitted result", "reason": "incomplete",
            "prior_shot_ids": ["shot2"], "same_shot_recut": {"shot_id": "shot2", "start": 90, "end": 91}}}}
        def observe(_manifest, sentence, *args, **kwargs):
            if sentence["candidate_ids"] == ["shot2"]:
                return [review], {"feasible": False, "reason": "KNOWN_WINDOWS_INFEASIBLE"}
            return [], {"feasible": False, "reason": "NO_SUPPORT_AFTER_REVIEW"}
        with patch.object(editor, "_review_pool", side_effect=observe) as observed:
            result = editor.refill_indices(request, self.analysis, baseline, [2], self.root)
        self.assertEqual(observed.call_count, 1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["segments"][1]["shot_id"], "shot2")

    def test_same_shot_recut_is_targeted_before_retrieval_or_alternatives(self):
        baseline = editor._assemble(self.manifest, self.analysis, self.plan(), narration_timing=None, verify_sources=True)
        self.shots[1].update(source_end=100, action_segments=[{"start": 90, "end": 91}])
        request = {**self.manifest, "ai_refill_indices": [2], "ai_refill_feedback": {"2": {
            "claim": self.manifest["segments"][1]["text"], "observed": "result beyond old cut", "reason": "incomplete",
            "prior_shot_ids": ["shot2"], "same_shot_recut": {"shot_id": "shot2", "start": 90, "end": 91}}}}
        def review(_manifest, sentence, shots, _directory, _audio, **kwargs):
            self.assertEqual(sentence["candidate_ids"], ["shot2"])
            self.assertEqual(shots["shot2"]["_review_focus_window"], [90, 91])
            self.assertLessEqual(shots["shot2"]["source_start"], 90)
            self.assertGreaterEqual(shots["shot2"]["source_end"], 91)
            self.assertGreaterEqual(shots["shot2"]["source_end"], 91.5)
            self.assertLessEqual(shots["shot2"]["source_end"], 100)
            raise ValueError("focused pixels still unconfirmed")
        with patch.object(editor, "_inventory", side_effect=AssertionError("unnecessary inventory call")), \
             patch.object(editor, "_review_pool", side_effect=review) as observed:
            result = editor.refill_indices(request, self.analysis, baseline, [2], self.root)
        self.assertEqual(observed.call_count, 1)
        self.assertFalse(result["ok"])

    def test_confirmed_action_correction_is_placed_before_easier_alternative(self):
        baseline = editor._assemble(self.manifest, self.analysis, self.plan(), narration_timing=None, verify_sources=True)
        self.shots[1].update(source_end=100, action_segments=[{'start': 90, 'end': 91}])
        path = self.root / 'easier.mp4'
        path.write_bytes(b'different easier display')
        alternative = {**self.shots[1], 'shot_id': 'easier', 'video': str(path)}
        self.shots.append(alternative)
        correction = {**self.reviews['2'][0], 'confidence': .8,
            'evidence_intervals_us': [{'start': 90_200_000, 'end': 91_500_000}]}
        easier = {**self.reviews['2'][0], 'shot_id': 'easier', 'confidence': 1.,
            'source_identity': contract.source_identity(path),
            'evidence_intervals_us': [{'start': 1_000_000, 'end': 1_500_000}]}
        request = {**self.manifest, 'ai_refill_indices': [2], 'ai_refill_feedback': {'2': {
            'claim': self.manifest['segments'][1]['text'], 'observed': 'result omitted', 'reason': 'incomplete',
            'prior_shot_ids': ['shot2'], 'same_shot_recut': {'shot_id': 'shot2', 'start': 90, 'end': 91}}}}
        def observe(_manifest, sentence, *args, **kwargs):
            return ([correction], {'feasible': False, 'reason': 'KNOWN_WINDOWS_INFEASIBLE'}) if sentence['candidate_ids'] == ['shot2'] else (
                [easier], {'feasible': True, 'reason': 'READY'})
        def media(shot, *_args, **_kwargs):
            a, b = shot['source_start'], shot['source_end']
            return dict(start=a, end=b, before=contract.source_identity(path if shot['shot_id']=='easier' else self.shots[1]['video']),
                        times=[a, (a+b)/2, b-.04], sheet=Path('synthetic-pixels.jpg'))
        placed = dict(verdict='suitable', same_product=True, observation='合成完整动作及结果',
                      reason='新像素校验的完整紧凑窗口', confidence=.9, evidence_intervals_us=correction['evidence_intervals_us'])
        with patch.object(editor, '_review_pool', side_effect=observe), \
                patch.object(editor, '_review_media', side_effect=media), \
                patch.object(editor, '_call', return_value=placed):
            result = editor.refill_indices(request, self.analysis, baseline, [2], self.root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['segments'][1]['shot_id'], 'shot2')
        self.assertGreater(result['segments'][1]['video_speed'], 1)
        receipt = json.loads((self.root/'ai_editor_refill/refill_02.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['shot_ids'], ['shot2'])
        self.assertEqual(result['segments'][0], baseline['segments'][0])

    def test_refill_uses_qc_gap_tail_window_and_current_draft_through_writer(self):
        from orchestrator.application import engine, headless_production
        self.manifest['head_trim_s'] = .3
        self.manifest['segments'][1]['audio_duration_us'] = 1_279_000
        original_plan = self.plan()
        original_plan['rows'][1]['parts'][0]['audio_duration_us'] = 1_279_000
        baseline = editor._assemble(self.manifest, self.analysis, original_plan, narration_timing=None, verify_sources=True)
        baseline['manifest'].update(draft_name='old-a1', force_overwrite=True, parent_run_id='old-run')
        preserved = copy.deepcopy(baseline['segments'][0])
        segments = copy.deepcopy(self.manifest['segments'])
        for index, segment in enumerate(segments, 1):
            audio = self.root / f'fixed-{index}.wav'
            audio.write_bytes(b'fixed recording')
            segment.update(audio=str(audio), timing_certainty='audio')
        alternative_path = self.root / 'alternative.mp4'
        alternative_path.write_bytes(b'distinct source')
        alternative = {**self.shots[1], 'shot_id': 'direct-action', 'video': str(alternative_path),
                       'source_end': 6.333, 'duration': 6.333, 'material_duration_us': 6_333_000,
                       'visual_description': 'early action then later action',
                       'action_segments': [{'start': 0, 'end': 3, 'action': 'early action'},
                                           {'start': 5.7, 'end': 6.18, 'action': 'later action'}]}
        analysis = {'shots': [*self.shots, alternative]}
        review = {**copy.deepcopy(self.reviews['2'][0]), 'shot_id': 'direct-action',
                  'source_identity': contract.source_identity(alternative_path),
                  'evidence_intervals_us': [{'start': 5_700_000, 'end': 6_180_000}]}
        feedback = {'claim': segments[1]['text'], 'observed': 'only a static display',
                    'reason': 'the actual action is not visible', 'match_level': 'ACCEPTABLE_DEGRADED',
                    'prior_shot_ids': ['shot2']}
        request = {**self.manifest, 'segments': segments, 'delivery_mode': 'formal', 'draft_name': 'new-a2',
                   'force_overwrite': False, 'parent_run_id': 'new-run', 'ai_refill_indices': [2],
                   'ai_refill_feedback': {'2': feedback}}
        (self.root / 'shot_match_report.json').write_text(json.dumps(baseline, ensure_ascii=False), encoding='utf-8')
        def inventory(m, shots, directory):
            self.assertIn('actual action is not visible', m['revision_feedback'])
            return [{'candidate_ids': ['direct-action', 'shot2'], 'candidate_windows': [
                {'shot_id': 'direct-action', 'start': 5.7, 'end': 6.18}]}]
        def review_pool(_m, sentence, shots, _directory, _audio, **_kwargs):
            self.assertEqual(sentence['qc_feedback'], feedback)
            self.assertEqual(sentence['candidate_ids'][0], 'direct-action')
            self.assertIn('shot2', sentence['candidate_ids'])
            def media(shot, _directory, **_kwargs):
                self.assertLessEqual(shot['source_start'], 5.7)
                self.assertGreaterEqual(shot['source_end'], 6.18)
                self.assertGreaterEqual(shot['source_end'] - shot['source_start'], 1.279 + .3 - 0.00001)
                return {'start': shot['source_start'], 'end': shot['source_end'],
                        'before': contract.source_identity(shot['video']),
                        'times': [5.7, 6.0, 6.1, 6.18], 'sheet': self.root / 'synthetic.jpg'}
            def call(prompt, _path, _sheet=None):
                self.assertIn('the actual action is not visible', prompt)
                self.assertIn('反馈与规则冲突时不得把反馈中的额外要求变成新规则', prompt)
                return {**copy.deepcopy(review), "claim_checks": [{"id": "p1", "object_matches": True,
                    "action_seen": True, "result_seen": True, "action_us": 5700000, "result_us": 6100000,
                    "result_observed": "visible result"}]}
            with patch.object(editor, '_review_media', side_effect=media), patch.object(editor, '_call', side_effect=call):
                observed = editor._review(_m, sentence, shots['direct-action'], _directory)
            return [observed], {'feasible': True}
        with patch.object(cli, '_run_shot_analysis', return_value=analysis), \
                patch('orchestrator.material_corrections.apply', side_effect=lambda _m, a, _r: a), \
                patch.object(editor, '_inventory', side_effect=inventory), \
                patch.object(editor, '_review_pool', side_effect=review_pool):
            result, blocker = cli._temporary_match(request, self.root / 'input.json', self.root)
        self.assertIsNone(blocker, blocker)
        self.assertEqual(result['draft_name'], 'new-a2')
        self.assertFalse(result['force_overwrite'])
        self.assertEqual(result['parent_run_id'], 'new-run')
        self.assertEqual(result['segments'][1]['shot_id'], 'direct-action')
        retained = dict(result['segments'][0]); retained.pop('audio'); retained.pop('timing_certainty')
        preserved.pop('timing_certainty', None)
        self.assertEqual(retained, preserved)
        self.assertEqual([r['audio'] for r in result['segments']], [s['audio'] for s in segments])
        drafts = self.root / 'drafts'; drafts.mkdir()
        old = drafts / 'old-a1'; old.mkdir(); (old / 'sentinel').write_text('keep')
        obj = engine.OrchestrationEngine.__new__(engine.OrchestrationEngine)
        obj.m = result
        def writer(instance, clips, bgm):
            target = drafts / instance.m['draft_name']
            target.mkdir(exist_ok=False)
            return {'status': 'SUCCESS', 'draft_name': target.name}
        with patch.dict('os.environ', {'JY_DRAFT_BACKEND': 'headless'}), \
                patch.object(obj, '_playback_gate', return_value=None), \
                patch.object(headless_production, 'write_draft', side_effect=writer):
            answer = obj.write_draft([], None)
        self.assertEqual(answer['draft_name'], 'new-a2')
        self.assertEqual((old / 'sentinel').read_text(), 'keep')
        self.assertTrue((drafts / 'new-a2').is_dir())

    def test_rejected_joint_group_still_allows_independent_two_x(self):
        plan = self.plan()
        audio = 1_197_812
        self.manifest['segments'][0]['audio_duration_us'] = audio
        plan['sentences'][0]['audio_durations_us'] = [audio]
        plan['rows'][0]['parts'][0]['audio_duration_us'] = audio
        plan['reviews']['1'][0]['evidence_intervals_us'] = [{'start': 4_567_000, 'end': 6_851_000}]
        plan['continuity_attempts'] = {'other-point': {'index': 1, 'status': 'rejected', 'reason': 'different benefit'}}
        neighbor = copy.deepcopy(plan['rows'][1])
        with patch.object(editor, '_repair_selected_window', return_value=False), \
                patch.object(editor.sentence_continuity, 'repair', return_value=False):
            result = editor._repair_reviewed_rows(self.manifest, self.analysis, plan, self.root, None, set())
        self.assertTrue(result['ok'], result)
        self.assertGreater(result['segments'][0]['video_speed'], 1)
        self.assertLessEqual(result['segments'][0]['video_speed'], 2)
        self.assertEqual(plan['rows'][1], neighbor)

    def test_matched_evidence_over_two_x_is_not_sped_up(self):
        plan = self.plan()
        plan["reviews"]["1"][0]["evidence_intervals_us"] = [{"start": 1_000_000, "end": 4_000_000}]
        failure = editor.WindowFailure(1, "shot1", "EVIDENCE_SPAN_TOO_LONG")
        self.assertFalse(editor._speed_fit_reviewed_evidence(
            self.manifest, self.analysis, plan, self.root, failure))
        plan["reviews"]["1"][0]["time_sensitive"] = True
        plan["reviews"]["1"][0]["evidence_intervals_us"] = [{"start": 2_000_000, "end": 3_500_000}]
        self.assertFalse(editor._speed_fit_reviewed_evidence(
            self.manifest, self.analysis, plan, self.root, failure))

    def test_requested_small_window_is_reobserved_and_other_sentence_is_unchanged(self):
        plan = self.broken_window()
        preserved = copy.deepcopy(plan["rows"][0])
        reviewed = {**self.reviews["2"][0], "placement_review": True,
                    "review_window_us": {"start": 6_000_000, "end": 8_000_000},
                    "evidence_intervals_us": [{"start": 6_100_000, "end": 7_000_000}]}
        with patch.object(editor, "_call", return_value={"rows": copy.deepcopy(plan["rows"])}) as edit, \
                patch.object(editor, "_review_placement_window", return_value=reviewed) as review:
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["rows"][0], preserved)
        self.assertEqual(edit.call_count, 1)
        self.assertEqual(review.call_count, 1)
        self.assertEqual((review.call_args.args[2]["source_start"], review.call_args.args[2]["source_end"]), (6, 8))
        output = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        receipt = output["segments"][1]["ai_selection"]
        self.assertEqual(receipt["evidence_intervals_us"], reviewed["evidence_intervals_us"])
        self.assertTrue(contract.validate_segment_receipt(output["segments"][1], index=2, manifest=self.manifest)["ok"])

    def test_rejected_window_is_not_clipped_into_evidence_or_retried_forever(self):
        plan = self.broken_window()
        original = copy.deepcopy(plan["rows"])
        def proposal(*args):
            rows = copy.deepcopy(original)
            rows[0]["parts"][0]["source_start_us"] = 9_000_000 if len(plan.get("repair_history", [])) else 2_000_000
            return {"rows": rows}
        with patch.object(editor, "_call", side_effect=proposal) as edit, \
                patch.object(editor, "_review_placement_window",
                             return_value={"verdict": "mismatch", "reason": "没拍到完整结果",
                                           "same_product": True, "supported_point_ids": ["p1"],
                                           "source_identity": plan["reviews"]["2"][0]["source_identity"],
                                           "review_window_us": {"start": 0, "end": 1}}) as review, \
                self.assertRaisesRegex(ValueError, "EVIDENCE_OUT_OF_RANGE"):
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["rows"][0], original[0])
        self.assertEqual(edit.call_count, 3)
        self.assertEqual(review.call_count, 1)
        self.assertFalse(plan.get("window_reviews"))

    def test_rounded_source_end_gets_fresh_review_before_inpoint_moves(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["segments"][0]["audio_duration_us"] = 2_139_479
        analysis, plan = copy.deepcopy(self.analysis), self.plan()
        analysis["shots"][0].update(source_end=4.167, material_duration_us=4_166_667)
        part = plan["rows"][0]["parts"][0]
        part.update(source_start_us=2_027_521, audio_duration_us=2_139_479)
        old_review = plan["reviews"]["1"][0]
        old_review["evidence_intervals_us"] = [{"start": 2_358_000, "end": 4_167_000}]
        saved_review, saved_other = copy.deepcopy(old_review), copy.deepcopy(plan["rows"][1])
        reviewed = {**copy.deepcopy(old_review), "placement_review": True,
                    "review_window_us": {"start": 2_027_188, "end": 4_166_667},
                    "evidence_intervals_us": [{"start": 2_200_000, "end": 3_900_000}]}
        failure = editor.WindowFailure(1, "shot1", "EVIDENCE_OUT_OF_RANGE")
        with patch.object(editor, "_review_placement_window", return_value=reviewed) as review:
            self.assertTrue(editor._repair_selected_window(manifest, analysis, plan, self.root, failure))
        self.assertEqual((review.call_args.args[2]["source_start"], review.call_args.args[2]["source_end"]),
                         (2.027188, 4.166667))
        self.assertIs(review.call_args.kwargs["parent"], plan["reviews"]["1"][0])
        self.assertEqual(plan["reviews"]["1"][0], saved_review)
        self.assertEqual(plan["rows"][1], saved_other)
        self.assertEqual(part["source_start_us"], 2_027_188)
        self.assertEqual(plan["window_repair_attempts"][part["window_review_key"]]["original_source_start_us"], 2_027_521)
        output = editor._assemble(manifest, analysis, plan, narration_timing=None, verify_sources=True)
        self.assertLessEqual(round(output["segments"][0]["source_end"] * 1e6), 4_166_667)
        self.assertEqual(output["segments"][0]["ai_selection"]["evidence_intervals_us"], reviewed["evidence_intervals_us"])

    def test_rejected_boundary_review_does_not_move_inpoint_or_change_evidence(self):
        analysis, plan = copy.deepcopy(self.analysis), self.plan()
        analysis["shots"][0].update(source_end=4.167, material_duration_us=4_166_667)
        part = plan["rows"][0]["parts"][0]
        part.update(source_start_us=2_027_521, audio_duration_us=2_139_479)
        plan["reviews"]["1"][0]["evidence_intervals_us"] = [{"start": 2_358_000, "end": 4_167_000}]
        old_review = copy.deepcopy(plan["reviews"]["1"][0])
        with patch.object(editor, "_review_placement_window",
                          return_value={"verdict": "mismatch", "reason": "切在动作中途", "same_product": True,
                                        "supported_point_ids": ["p1"], "source_identity": old_review["source_identity"],
                                        "review_window_us": {"start": 0, "end": 1}}):
            self.assertFalse(editor._repair_selected_window(self.manifest, analysis, plan, self.root,
                editor.WindowFailure(1, "shot1", "EVIDENCE_OUT_OF_RANGE")))
        self.assertEqual(part["source_start_us"], 2_027_521)
        self.assertEqual(plan["reviews"]["1"][0], old_review)
        self.assertFalse(plan.get("window_reviews"))

    def test_repair_targets_failing_part_when_one_shot_is_used_twice(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["segments"][0]["audio_duration_us"] = 2_000_000
        analysis, plan = copy.deepcopy(self.analysis), self.plan()
        analysis["shots"][0].update(source_end=4.167, material_duration_us=4_166_667)
        original = plan["reviews"]["1"][0]
        original["evidence_intervals_us"] = [{"start": 2_358_000, "end": 4_167_000}]
        first_review = {**copy.deepcopy(original), "sentence_index": 1,
            "review_window_us": {"start": 0, "end": 1_500_000},
            "evidence_intervals_us": [{"start": 200_000, "end": 800_000}]}
        plan["window_reviews"] = {"first": first_review}
        plan["rows"][0]["parts"] = [
            {"shot_id": "shot1", "source_start_us": 0, "audio_duration_us": 1_000_000,
             "window_review_key": "first"},
            {"shot_id": "shot1", "source_start_us": 3_166_800, "audio_duration_us": 1_000_000}]
        first_part = copy.deepcopy(plan["rows"][0]["parts"][0])
        with self.assertRaises(editor.WindowFailure) as caught:
            editor._assemble(manifest, analysis, plan, narration_timing=None, verify_sources=True)
        self.assertEqual(caught.exception.part_index, 1)
        reviewed = {**copy.deepcopy(original), "placement_review": True,
                    "review_window_us": {"start": 3_166_667, "end": 4_166_667},
                    "evidence_intervals_us": [{"start": 3_300_000, "end": 4_000_000}]}
        with patch.object(editor, "_review_placement_window", return_value=reviewed):
            self.assertTrue(editor._repair_selected_window(manifest, analysis, plan, self.root, caught.exception))
        self.assertEqual(plan["rows"][0]["parts"][0], first_part)
        self.assertEqual(plan["window_reviews"]["first"], first_review)
        self.assertEqual(plan["rows"][0]["parts"][1]["source_start_us"], 3_166_667)
        self.assertFalse(editor._repair_selected_window(manifest, analysis, plan, self.root,
                         editor.WindowFailure(1, "shot1", "EVIDENCE_OUT_OF_RANGE")))

    def test_interrupted_window_review_reattaches_only_failing_part_without_model(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["segments"][0]["audio_duration_us"] = 2_000_000
        analysis, plan = copy.deepcopy(self.analysis), self.plan()
        shot = analysis["shots"][0]
        shot.update(source_end=4.167, material_duration_us=4_166_667)
        original = plan["reviews"]["1"][0]
        original["evidence_intervals_us"] = [{"start": 2_358_000, "end": 4_167_000}]
        first_review = {**copy.deepcopy(original), "sentence_index": 1,
            "review_window_us": {"start": 0, "end": 1_500_000},
            "evidence_intervals_us": [{"start": 200_000, "end": 800_000}]}
        plan["window_reviews"] = {"first": first_review}
        plan["rows"][0]["parts"] = [
            {"shot_id": "shot1", "source_start_us": 0, "audio_duration_us": 1_000_000,
             "window_review_key": "first"},
            {"shot_id": "shot1", "source_start_us": 3_166_800, "audio_duration_us": 1_000_000}]
        first_part = copy.deepcopy(plan["rows"][0]["parts"][0])
        window = (3_166_667, 4_166_667)
        reviewed = {**copy.deepcopy(original), "review_window_us": {"start": window[0], "end": window[1]},
                    "evidence_intervals_us": [{"start": 3_300_000, "end": 4_000_000}]}
        reviewed = {**reviewed, "placement_review": True}
        with patch.object(editor, "_review_placement_window", return_value=reviewed) as review:
            key = editor._review_proposed_window(manifest, plan, self.root, plan["sentences"][0], shot, window,
                                                  attempt_metadata={"original_source_start_us": 3_166_800})
        review.assert_called_once()
        interrupted = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        self.assertNotIn("window_review_key", interrupted["rows"][0]["parts"][1])
        with patch.object(editor, "_review_placement_window", side_effect=AssertionError("repeat model call")):
            fixed = editor._repair_selected_window(manifest, analysis, interrupted, self.root,
                editor.WindowFailure(1, "shot1", "EVIDENCE_OUT_OF_RANGE", part_index=1))
        self.assertTrue(fixed)
        self.assertEqual(interrupted["rows"][0]["parts"][0], first_part)
        self.assertEqual(interrupted["rows"][0]["parts"][1]["window_review_key"], key)
        self.assertEqual(interrupted["rows"][0]["parts"][1]["source_start_us"], window[0])
        self.assertTrue(editor._assemble(manifest, analysis, interrupted, narration_timing=None, verify_sources=True)["ok"])
        interrupted["window_reviews"][key]["evidence_intervals_us"][0]["end"] = window[1] + 1
        with patch.object(editor, "_review_placement_window") as review:
            self.assertIsNone(editor._review_proposed_window(manifest, interrupted, self.root,
                              interrupted["sentences"][0], shot, window))
        review.assert_not_called()

    def test_duration_only_migration_reuses_rows_and_original_observations(self):
        old = copy.deepcopy(self.analysis)
        old["shots"][0]["material_duration_us"] = 10_000_000
        plan = self.plan()
        plan["short_window_relooks"] = {"1": {"status": "planned", "shot_id": "shot1",
            "start_us": 2_000_000, "end_us": 2_500_000,
            "source_identity": contract.source_identity(self.shots[0]["video"])}}
        plan["identity"].update(analysis_sha256=contract.digest(old), policy_version=contract.POLICY_VERSION)
        plan["resume_identity"] = {**plan["identity"], "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}
        folder = self.root / "ai_editor"
        folder.mkdir()
        editor._save(folder / "plan.json", plan)
        editor.snapshot_previous_analysis(old, self.root)
        new = copy.deepcopy(old)
        new["shots"][0]["material_duration_us"] = 9_999_667
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory", side_effect=AssertionError("inventory rerun")), \
                patch.object(editor, "_call", side_effect=AssertionError("model call")), \
                patch.object(editor, "_review_pool", side_effect=AssertionError("full review rerun")), \
                patch.object(editor, "_restore_interrupted_groups", side_effect=AssertionError("stale group restored")):
            result = editor.prepare(self.manifest, new, self.root)
        resumed = result["ai_editor_plan"]
        self.assertTrue(resumed["ok"], resumed.get("issues"))
        self.assertEqual(resumed["reviews"], plan["reviews"])
        self.assertEqual(resumed["short_window_relooks"], plan["short_window_relooks"])
        self.assertEqual(resumed["rows"], plan["rows"])
        self.assertEqual(resumed["duration_migration"]["previous_analysis_sha256"], contract.digest(old))
        self.assertTrue(editor.match_manifest(self.manifest, result)["ok"])
        first_snapshot = folder / resumed["duration_migration"]["snapshot"]
        self.assertEqual(contract.digest(json.loads(first_snapshot.read_text(encoding="utf-8"))), contract.digest(old))
        editor.snapshot_previous_analysis(new, self.root)
        newest = copy.deepcopy(new)
        newest["shots"][0]["material_duration_us"] = 9_999_334
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory", side_effect=AssertionError("inventory rerun")), \
                patch.object(editor, "_call", side_effect=AssertionError("model call")), \
                patch.object(editor, "_review_pool", side_effect=AssertionError("full review rerun")):
            second = editor.prepare(self.manifest, newest, self.root)["ai_editor_plan"]
            third = editor.prepare(self.manifest, newest, self.root)["ai_editor_plan"]
        self.assertTrue(second["ok"] and third["ok"])
        self.assertEqual(len(second["duration_migrations"]), 2)
        self.assertEqual(third["duration_migrations"], second["duration_migrations"])
        self.assertEqual(contract.digest(json.loads(first_snapshot.read_text(encoding="utf-8"))), contract.digest(old))
        self.assertNotEqual(second["duration_migrations"][0]["snapshot"], second["duration_migrations"][1]["snapshot"])

    def test_duration_migration_rejects_changed_observation_or_snapshot(self):
        old = copy.deepcopy(self.analysis)
        old["shots"][0]["material_duration_us"] = 10_000_000
        plan = self.plan()
        plan["identity"].update(analysis_sha256=contract.digest(old), policy_version=contract.POLICY_VERSION)
        plan["resume_identity"] = {**plan["identity"], "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}
        folder = self.root / "ai_editor"
        folder.mkdir()
        editor._save(folder / "plan.json", plan)
        editor.snapshot_previous_analysis(old, self.root)
        new = copy.deepcopy(old)
        new["shots"][0].update(material_duration_us=9_999_667, description="different observed action")
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory", side_effect=ValueError("changed observation")) as inventory:
            result = editor.prepare(self.manifest, new, self.root)
        inventory.assert_called_once()
        self.assertFalse(result["ai_editor_plan"]["ok"])
        self.assertNotIn("duration_migration", result["ai_editor_plan"])

    def test_migration_rejects_tampered_snapshot_and_out_of_bounds_review(self):
        old = copy.deepcopy(self.analysis)
        old["shots"][0]["material_duration_us"] = 10_000_000
        plan = self.plan()
        plan["identity"].update(analysis_sha256=contract.digest(old), policy_version=contract.POLICY_VERSION)
        plan["resume_identity"] = {**plan["identity"], "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}
        folder = self.root / "ai_editor"
        folder.mkdir()
        editor._save(folder / "plan.json", plan)
        editor.snapshot_previous_analysis(old, self.root)
        new = copy.deepcopy(old)
        new["shots"][0]["material_duration_us"] = 9_999_667
        identity = {**plan["resume_identity"], "analysis_sha256": contract.digest(new)}
        plan["rows"][0]["parts"][0]["window_review_key"] = "wide"
        plan["window_reviews"] = {"wide": {"review_window_us": {"start": 0, "end": 10_000_000}}}
        self.assertFalse(editor._duration_resume_safe(plan, identity, new, folder))
        plan["rows"][0]["parts"][0].pop("window_review_key")
        path = folder / f"previous_analysis_{contract.digest(old)}.json"
        path.write_text('{"tampered": true}', encoding="utf-8")
        editor.snapshot_previous_analysis(old, self.root)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"tampered": True})
        self.assertFalse(editor._duration_resume_safe(plan, identity, new, folder))

    def test_duration_migration_checks_legacy_and_current_analysis_digests(self):
        old = copy.deepcopy(self.analysis)
        old["shots"][0]["material_duration_us"] = 10_000_000
        old["vision_analysis"] = {"model": "offline", "cache_wait_s": 0.1, "cache_hits": 2,
                                  "cache_path": "old/material_vision.json"}
        new = copy.deepcopy(old)
        new["shots"][0]["material_duration_us"] = 9_999_667
        new["vision_analysis"].update(cache_wait_s=3.2, cache_path="new/material_vision.json")
        previous_states = (("raw", contract.digest(old)),
                           ("cache_path", editor._analysis_digest(old, legacy_cache_path=True)),
                           ("current", editor._analysis_digest(old)))
        for mode, old_digest in previous_states:
            with self.subTest(mode=mode):
                root = self.root / mode
                folder = root / "ai_editor"
                folder.mkdir(parents=True)
                plan = self.plan()
                plan["identity"].update(analysis_sha256=old_digest, policy_version=contract.POLICY_VERSION)
                plan["resume_identity"] = {**plan["identity"], "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}
                editor._save(folder / "plan.json", plan)
                editor.snapshot_previous_analysis(old, root)
                identity = {**plan["resume_identity"], "analysis_sha256": editor._analysis_digest(new)}
                self.assertTrue(editor._duration_resume_safe(plan, identity, new, folder))
                changed = copy.deepcopy(new)
                changed["vision_analysis"]["cache_hits"] += 1
                self.assertFalse(editor._duration_resume_safe(plan, identity, changed, folder))
                inconsistent = copy.deepcopy(plan)
                inconsistent["identity"]["analysis_sha256"] = "0" * 64
                self.assertFalse(editor._duration_resume_safe(inconsistent, identity, new, folder))

    def test_proposed_window_never_reviews_past_physical_end(self):
        shot = {**self.shots[0], "source_end": 4.167, "material_duration_us": 4_166_667}
        with patch.object(editor, "_review") as review, \
                patch.object(editor, "_review_placement_window") as placement:
            result = editor._review_proposed_window(self.manifest, self.plan(), self.root,
                                                    self.sentences[0], shot, (2_027_521, 4_167_000))
        self.assertIsNone(result)
        review.assert_not_called()
        placement.assert_not_called()

    def test_placement_window_inherits_selling_point_and_only_judges_cut(self):
        plan = self.plan()
        parent = plan["reviews"]["1"][0]
        shot = self.analysis["shots"][0]
        window = (300_000, 1_823_166)
        model = {"verdict": "suitable", "same_product": True, "confidence": 0.92,
                 "observation": "裁切内可见完整检测读数片段", "reason": "未拦腰切断",
                 "evidence_intervals_us": [{"start": 300_000, "end": 1_061_583}],
                 "supported_point_ids": [], "basis": "product_display", "time_sensitive": True}
        with patch.object(editor, "_review_media", return_value={
                "start": 0.3, "end": 1.823166, "before": parent["source_identity"],
                "times": [0.3, 1.0, 1.8], "sheet": self.root / "sheet.jpg"}), \
                patch.object(editor, "_call", return_value=model) as call, \
                patch.object(editor, "_review", side_effect=AssertionError("semantic re-review")):
            key = editor._review_proposed_window(
                self.manifest, plan, self.root, plan["sentences"][0], shot, window)
        self.assertIsNotNone(key)
        self.assertIn("放置短窗复核", call.call_args.args[0])
        self.assertIn("不要重新判定卖点是否成立", call.call_args.args[0])
        saved = plan["window_reviews"][key]
        self.assertTrue(saved["placement_review"])
        self.assertEqual(saved["verdict"], "matched")
        self.assertEqual(saved["supported_point_ids"], parent["supported_point_ids"])
        self.assertEqual(saved["basis"], parent["basis"])
        self.assertEqual(saved["time_sensitive"], parent["time_sensitive"])
        self.assertEqual(saved["evidence_intervals_us"], model["evidence_intervals_us"])

    def test_inventory_length_failure_splits_once_and_preserves_indices(self):
        calls = []
        def call(prompt, path):
            calls.append(path.name)
            if path.name == "inventory.json":
                raise ValueError("AI_EDITOR_CALL_FAILED:vision request failed [OUTPUT_TRUNCATED]")
            index = 1 if "left" in path.name else 2
            return {"sentences": [copy.deepcopy(self.sentences[index - 1])], "display_pool_ids": []}
        for code in ("OUTPUT_TRUNCATED", "EMPTY_CONTENT"):
            calls.clear()
            def attempt(prompt, path):
                if path.name == "inventory.json":
                    calls.append(path.name)
                    raise ValueError("AI_EDITOR_CALL_FAILED: [" + code + "]")
                return call(prompt, path)
            with patch.object(editor, "_call", side_effect=attempt):
                result = editor._inventory(self.manifest, self.shots, self.root)
            self.assertEqual([row["index"] for row in result], [1, 2])
            self.assertEqual(calls, ["inventory.json", "inventory_left.json", "inventory_right.json"])
        with patch.object(editor, "_call", side_effect=ValueError("AI_EDITOR_CALL_FAILED: [OUTPUT_TRUNCATED]")) as call:
            with self.assertRaisesRegex(ValueError, "OUTPUT_TRUNCATED"):
                editor._inventory(self.manifest, self.shots, self.root)
            self.assertEqual(call.call_count, 2)

    def test_scoped_repair_does_not_leak_into_later_full_replan(self):
        plan = self.plan()
        proposals = [{"rows": copy.deepcopy(self.rows)},
                     {"rows": [copy.deepcopy(self.rows[1])]},
                     {"rows": copy.deepcopy(self.rows)}]
        failures = [editor.WindowFailure(2, "shot2", "EVIDENCE_OUT_OF_RANGE"),
                    ValueError("AI_EDITOR_PLAN_COVERAGE:missing=[1]"), {}]
        with patch.object(editor, "_call", side_effect=proposals) as call, \
                patch.object(editor, "_repair_selected_window", return_value=False), \
                patch.object(editor.sentence_continuity, "repair", return_value=False), \
                patch.object(editor, "_revalidate_rows", side_effect=failures):
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertTrue(plan["ok"])
        self.assertEqual([row["index"] for row in plan["rows"]], [1, 2])
        self.assertIn("只返回index=2", call.call_args_list[1].args[0])
        self.assertNotIn("只返回index=2", call.call_args_list[2].args[0])
        self.assertIn("重新输出完整rows", call.call_args_list[2].args[0])

    def test_repeated_window_repairs_later_sentence_only(self):
        self.assertEqual(editor.failed_index(ValueError("AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2")), 2)
        plan = self.plan()
        with patch.object(editor, "_call", side_effect=[{"rows": copy.deepcopy(self.rows)},
                          {"rows": [copy.deepcopy(self.rows[1])]}]) as call, \
                patch.object(editor, "_repair_repeated_window", return_value=False), \
                patch.object(editor, "_assemble", side_effect=[ValueError("AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2"), {}]):
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertEqual(plan["rows"][0], self.rows[0])
        self.assertIn("只返回index=2", call.call_args_list[1].args[0])
        self.assertIn('"shot_id": "shot1"', call.call_args_list[1].args[0])
        self.assertIn('"shot_id": "shot2"', call.call_args_list[1].args[0])

    def test_duplicate_repair_prefers_ungrouped_earlier_sentence(self):
        plan = self.plan()
        plan['rows'][1]['continuity_key'] = 'reviewed-group'
        grouped = copy.deepcopy(plan['rows'][1])
        failure = ValueError('AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2')
        self.assertEqual(editor._duplicate_repair_focus(plan, failure), 1)
        def repair(_m, _a, target_plan, _d, _t, index, _expanded):
            self.assertEqual(index, 1)
            target_plan['rows'][0]['parts'][0]['source_start_us'] = 3_000_000
            return True
        with patch.object(editor, '_revalidate_rows', side_effect=[failure, {'ok': True}]), \
             patch.object(editor, '_repair_repeated_window', side_effect=repair):
            result = editor._repair_reviewed_rows(self.manifest, self.analysis, plan, self.root, None, set())
        self.assertTrue(result['ok'])
        self.assertEqual(plan['rows'][1], grouped)

    def test_duplicate_editor_focus_preserves_grouped_later_sentence(self):
        plan = self.plan()
        plan['rows'][1]['continuity_key'] = 'reviewed-group'
        grouped = copy.deepcopy(plan['rows'][1])
        revised = copy.deepcopy(plan['rows'][0])
        revised['parts'][0]['source_start_us'] = 3_000_000
        with patch.object(editor, '_call', side_effect=[{'rows': copy.deepcopy(plan['rows'])}, {'rows': [revised]}]) as call, \
             patch.object(editor, '_repair_reviewed_rows', side_effect=[ValueError('AI_EDITOR_REPEATED_SOURCE_WINDOW:1:2'), None]):
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertIn('只返回index=1', call.call_args_list[1].args[0])
        self.assertEqual(plan['rows'][1], grouped)

    def test_repeated_window_uses_existing_pixel_reviewed_alternative(self):
        plan = self.plan()
        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        duplicate_review = {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot1",
                            "source_identity": contract.source_identity(self.shots[0]["video"])}
        plan["reviews"]["2"].insert(0, duplicate_review)
        before = copy.deepcopy(plan["rows"][0])
        with patch.object(editor, "_call", return_value={"rows": copy.deepcopy(plan["rows"])}) as call:
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["rows"][0], before)
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot2")
        self.assertEqual(call.call_count, 1)
        self.assertTrue(editor._assemble(self.manifest, self.analysis, plan,
                          narration_timing=None, verify_sources=True)["ok"])

    def test_absorption_structure_is_shown_by_the_pour_not_a_cutaway(self):
        from orchestrator.quality import ai_editor_qc
        self.assertIn("不要求切开看到内部层数", contract.POLICY)
        self.assertIn("不要求倒液防漏实验", contract.POLICY)
        self.assertIn("不要求撕开实验", contract.POLICY)
        prompt = ai_editor_qc.prompt([{"claim": "新升级的7层瞬吸结构", "product": "测试商品",
                                        "category": "weipin", "index": 1}], 3)
        self.assertIn("不要求切开看到内部层数", prompt)
        self.assertIn("不要求倒液防漏实验", prompt)
        self.assertIn("不要求撕开实验", prompt)
        self.assertFalse(editor._fabric_comfort_sentence(
            {"kind": "selling_point", "text": "新升级的7层瞬吸结构", "selling_points": [{"text": "瞬吸"}]}))
        self.assertTrue(editor._fabric_comfort_sentence(
            {"kind": "selling_point", "text": "面层也很柔软舒适", "selling_points": [{"text": "面层柔软"}]}))

    def _initial_hook_edit(self, index, text, direction, *, visual_support=True, has_point=False):
        self.manifest["segments"][index - 1]["text"] = text
        plan = self.plan()
        sentence = plan["sentences"][index - 1]
        sentence["text"] = text
        if not has_point:
            sentence.update(kind="hook", selling_points=[])
        display = {**self.reviews[str(index)][0], "basis": "product_display", "supported_point_ids": []}
        plan["display_reviews"] = [display]
        proposed = copy.deepcopy(plan["rows"])
        proposed[index - 1]["hook_neighbor"] = direction
        media_windows = []

        def media(shot, *_args, **_kwargs):
            start, end = shot["source_start"], shot["source_end"]
            media_windows.append((start, end))
            return {"start": start, "end": end, "before": contract.source_identity(shot["video"]),
                    "times": [start, end], "sheet": self.root / "fixture.jpg"}

        def respond(prompt, path, sheet=None):
            if sheet is None:
                return {"rows": proposed}
            start, end = media_windows[-1]
            return {**display, "hook_link_supported": visual_support,
                    "evidence_intervals_us": [{"start": round(start * 1e6), "end": round(end * 1e6)}]}

        original = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None)["segments"]
        with patch.object(editor, "_call", side_effect=respond), patch.object(editor, "_review_media", side_effect=media):
            editor._edit_plan(self.manifest, self.analysis, plan, self.root)
        final = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)["segments"]
        return original, final, media_windows

    def test_initial_edit_links_opening_greeting_to_next_cut(self):
        original, final, reviews = self._initial_hook_edit(1, "姐妹们", "next")
        self.assertEqual(reviews, [(1., 2.)])
        self.assertEqual(final[1], original[1])
        self.assertEqual(final[0]["video"], final[1]["video"])
        self.assertEqual(final[0]["source_end"], final[1]["source_start"])
        self.assertEqual(final[0]["text"], "姐妹们")
        self.assertEqual(final[0]["audio_duration_us"], original[0]["audio_duration_us"])

    def test_initial_edit_carries_previous_action_into_connector(self):
        original, final, reviews = self._initial_hook_edit(2, "就是这样", "previous")
        self.assertEqual(reviews, [(3., 4.)])
        self.assertEqual(final[0], original[0])
        self.assertEqual(final[0]["video"], final[1]["video"])
        self.assertEqual(final[1]["source_start"], final[0]["source_end"])

    def test_neighbor_cannot_replace_a_concrete_claim_or_unconfirmed_pain_hook(self):
        for has_point in (True, False):
            with self.subTest(has_point=has_point):
                before, after, reviews = self._initial_hook_edit(1, "干纸擦得屁股疼", "next",
                                                                 visual_support=False, has_point=has_point)
                self.assertEqual(after, before)
                self.assertEqual(len(reviews), 0 if has_point else 1)

    def test_failed_hook_link_resumes_standalone_search_for_that_sentence(self):
        plan = self.plan()
        plan["sentences"][0].update(kind="hook", selling_points=[], hook_neighbor="next")
        self.manifest["segments"][0]["audio_duration_us"] = 587_000
        plan["display_reviews"] = self.reviews["2"]
        plan["coverage"]["display_pool"] = {"feasible": True, "exhausted": False}
        with patch.object(editor, "_edit_plan", side_effect=[ValueError("AI_EDITOR_NO_SELECTION:1"), None]) as edit, \
                patch.object(editor, "_review_pool", return_value=(self.reviews["1"], {"checked": 2, "feasible": True})) as pool:
            editor._edit_with_review_fallback(self.manifest, self.analysis, plan, self.root, None)
        self.assertEqual(edit.call_count, 2)
        self.assertEqual(pool.call_args.args[1]["audio_durations_us"], [587_000])
        self.assertEqual(pool.call_args.args[1]["index"], 0)
        self.assertEqual({r["shot_id"] for r in plan["display_reviews"]}, {"shot1", "shot2"})

    def test_display_search_can_stop_before_a_neutral_hook_has_a_standalone_cut(self):
        self.manifest["segments"][0].update(text="姐妹们", audio_duration_us=300_000)
        self.sentences[0].update(text="姐妹们", kind="hook", selling_points=[], hook_neighbor="next")
        self.sentences[1].update(kind="product_intro", selling_points=[])
        self.reviews["2"][0].update(basis="product_display", supported_point_ids=[],
                                     evidence_intervals_us=[{"start": 2_000_000, "end": 3_000_000}])
        for has_note in (False, True):
            with self.subTest(has_note=has_note):
                self.manifest["segments"][0]["visual_requirements"] = ["正面包装"] if has_note else []
                def pool(manifest, shared, shots, directory, timing, **kwargs):
                    self.assertEqual(shared["audio_durations_us"], [300_000, 1_000_000])
                    expected = [300_000, 1_000_000] if has_note else [1_000_000]
                    self.assertEqual(shared["standalone_durations_us"], expected)
                    self.assertEqual(editor._cached_reviews_feasible(manifest, shared, shots, self.reviews["2"], timing),
                                     not has_note)
                    raise ValueError("STOP_AFTER_DISPLAY_SEARCH")
                with patch.object(editor, "_editor_model", return_value="offline"), \
                        patch.object(editor, "_inventory", return_value=self.sentences), \
                        patch.object(editor, "_review_pool", side_effect=pool) as review:
                    editor.prepare(self.manifest, self.analysis, self.root)
                review.assert_called_once()

    def test_default_prepare_links_empty_greeting_without_generic_display(self):
        self._prepare_empty_greeting()

    def test_empty_greeting_uses_first_part_of_a_multi_shot_neighbor(self):
        self._prepare_empty_greeting(multipart=True)

    def test_greeting_can_link_when_its_standalone_window_cannot_fit(self):
        self._prepare_empty_greeting(infeasible=True)

    def _prepare_empty_greeting(self, *, multipart=False, infeasible=False):
        self.manifest.pop("selection_mode")
        self.manifest.pop("tail_pad_s")
        self.manifest["segments"][0].update(text="姐妹们", audio_duration_us=590_000)
        self.sentences[0].update(text="姐妹们", kind="hook", selling_points=[], hook_neighbor="next")
        if infeasible:
            self.rows[0]["parts"][0]["audio_duration_us"] = 590_000
        else:
            self.rows[0]["parts"] = []
        if multipart:
            self.rows[1]["parts"][0]["audio_duration_us"] = 500_000
            self.rows[1]["parts"].append({"shot_id": "shot1", "source_start_us": 2_000_000,
                                          "audio_duration_us": 500_000})
            self.reviews["2"].extend(self.reviews["1"])
        window = []

        def respond(prompt, path, sheet=None):
            if path.name == "inventory.json":
                return {"sentences": self.sentences, "display_pool_ids": []}
            if sheet is None:
                return {"rows": self.rows}
            self.assertIn("hook_neighbor_context", prompt)
            return {**self.reviews["2"][0], "basis": "product_display", "supported_point_ids": [],
                    "hook_link_supported": True, "evidence_intervals_us": [dict(zip(("start", "end"), window))]}

        def media(shot, *_args, **_kwargs):
            start, end = shot["source_start"], shot["source_end"]
            window[:] = [round(start * 1e6), round(end * 1e6)]
            return {"start": start, "end": end, "before": contract.source_identity(shot["video"]),
                    "times": [start, end], "sheet": self.root / "fixture.jpg"}

        def pool(manifest, sentence, *args, **kwargs):
            display = sentence["index"] == 0
            if display and infeasible:
                review = {**self.reviews["1"][0], "basis": "product_display", "supported_point_ids": [],
                          "evidence_intervals_us": [{"start": 2_000_000, "end": 8_000_000}]}
                return [review], {"feasible": False, "exhausted": True, "reason": "KNOWN_WINDOWS_INFEASIBLE"}
            return ([] if display else self.reviews["2"],
                    {"feasible": not display, "exhausted": True, "checked": 2, "total": 2})

        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_review_pool", side_effect=pool), \
                patch.object(editor, "_call", side_effect=respond), patch.object(editor, "_review_media", side_effect=media):
            analysis = editor.prepare(self.manifest, self.analysis, self.root)
            result = editor.match_manifest(self.manifest, analysis)
        self.assertTrue(result["ok"], result.get("pending_items"))
        greeting, claim = result["segments"]
        self.assertEqual(window, [1_410_000, 2_000_000])
        self.assertEqual(greeting["video"], claim["video"])
        self.assertEqual(greeting["source_end"], claim["source_start"])
        self.assertEqual(greeting["audio_duration_us"], 590_000)
        self.assertEqual(len(claim.get("span_parts") or [claim]), 2 if multipart else 1)
        plan = analysis["ai_editor_plan"]
        plan["reviews"]["2"].extend(self.reviews["1"])
        plan["rows"][1]["parts"] = [{"shot_id": "shot1", "audio_duration_us": 1_000_000}]
        reread = editor.match_manifest(self.manifest, analysis)
        self.assertFalse(reread["ok"])
        self.assertIn("AI_EDITOR_NO_SELECTION:1", str(reread["pending_items"]))


    def test_mid_script_pointer_starts_the_following_shot_early(self):
        video = self.root / "third.mp4"
        video.write_bytes(b"third scene")
        self.shots.append({**self.shots[0], "shot_id": "shot3", "video": str(video)})
        self.manifest["segments"].append({"text": "看这个表层", "audio_duration_us": 1_000_000})
        self.sentences.append({**self.sentences[0], "index": 3, "text": "看这个表层", "candidate_ids": ["shot3"]})
        self.reviews["3"] = [{**self.reviews["1"][0], "shot_id": "shot3",
                              "source_identity": contract.source_identity(video)}]
        self.rows.append({"index": 3, "parts": [{"shot_id": "shot3", "source_start_us": 2_000_000,
                                                 "audio_duration_us": 1_000_000}]})
        self.manifest["segments"][1]["audio_duration_us"] = 790_000
        self.rows[1]["parts"][0]["audio_duration_us"] = 790_000
        before, after, windows = self._initial_hook_edit(2, "那你看看", "next")
        self.assertEqual((after[0], after[2]), (before[0], before[2]))
        self.assertEqual(windows, [(1.21, 2.)])
        self.assertEqual(after[1]["video"], after[2]["video"])
        self.assertEqual(after[1]["source_end"], after[2]["source_start"])

    def test_no_source_headroom_keeps_the_standalone_greeting(self):
        self.shots[1]["source_start"] = 2
        before, after, reviews = self._initial_hook_edit(1, "姐妹们", "next")
        self.assertEqual(after, before)
        self.assertFalse(reviews)

    def test_neighbor_preserves_specific_visual_note(self):
        self.manifest["segments"][0]["visual_requirements"] = ["包装大字"]
        before, after, reviews = self._initial_hook_edit(1, "那你看看", "next")
        self.assertEqual(after, before)
        self.assertFalse(reviews)

    def test_neighbor_respects_maximum_source_reuse(self):
        self.manifest["max_source_reuse"] = 1
        before, after, _ = self._initial_hook_edit(1, "那你看看", "next")
        self.assertEqual(after, before)

    def test_short_line_without_a_selling_point_continues_the_previous_action(self):
        plan = self.plan()
        plan["sentences"][1] = {"index": 2, "text": "顺便说", "kind": "hook",
                                "selling_points": [], "candidate_ids": ["shot2"], "scene_ids": []}
        plan["rows"][1] = {"index": 2, "parts": [{"shot_id": "shot2", "audio_duration_us": 800_000}]}
        self.manifest["segments"][1] = {"text": "顺便说", "audio_duration_us": 800_000}
        failure = editor.WindowFailure(2, "shot2", "EVIDENCE_SPAN_TOO_LONG")

        def review(_manifest, target, _directory, sentence, shot, window, attempt_metadata=None):
            self.assertTrue(sentence.get("action_continuation"))
            self.assertEqual(shot["shot_id"], "shot1")
            key = "continue-tail"
            target.setdefault("window_reviews", {})[key] = {
                "verdict": "matched", "same_product": True, "basis": "product_display",
                "observation": "上一镜的抚摸还在继续", "reason": "同商品动作顺延",
                "confidence": 0.9, "supported_point_ids": [], "time_sensitive": False,
                "scene_ids": [], "source_identity": contract.source_identity(shot["video"]),
                "evidence_intervals_us": [{"start": window[0], "end": window[1]}],
                "review_window_us": {"start": window[0], "end": window[1]},
                "sentence_index": 2, "shot_id": shot["shot_id"]}
            return key

        with patch.object(editor, "_review_proposed_window", side_effect=review):
            self.assertTrue(editor._extend_previous_action(
                self.manifest, self.analysis, plan, self.root, failure, None))
        part = plan["rows"][1]["parts"][0]
        self.assertEqual(part["shot_id"], "shot1")
        self.assertTrue(plan["window_reviews"]["continue-tail"]["action_continuation"])
        built = editor._assemble(self.manifest, self.analysis, plan, narration_timing=None, verify_sources=True)
        self.assertTrue(built["ok"])
        previous = built["segments"][0].get("span_parts") or [built["segments"][0]]
        continued = built["segments"][1].get("span_parts") or [built["segments"][1]]
        self.assertEqual(round(previous[-1]["source_end"] * 1e6), part["source_start_us"])
        self.assertEqual(continued[0]["video_speed"], 1)
        with patch.object(editor, "_review_proposed_window") as blocked:
            selling = editor.WindowFailure(2, "shot2", "EVIDENCE_SPAN_TOO_LONG")
            untouched = self.plan()
            self.assertFalse(editor._extend_previous_action(
                self.manifest, self.analysis, untouched, self.root, selling, None))
            blocked.assert_not_called()

    def test_short_line_continues_after_the_last_sentence_of_a_group(self):
        plan = self.plan()
        plan["sentences"][1] = {"index": 2, "text": "顺便说", "kind": "hook",
                                "selling_points": [], "candidate_ids": ["shot2"], "scene_ids": []}
        plan["rows"][0]["continuity_key"] = "group-1"
        plan["rows"][1] = {"index": 2, "parts": [{"shot_id": "shot2", "audio_duration_us": 800_000}]}
        self.manifest["segments"][1] = {"text": "顺便说", "audio_duration_us": 800_000}
        plan["continuity_reviews"] = {"group-1": {"input": {
            "shot_id": "shot1",
            "members": [{"index": 1, "start_us": 2_000_000, "end_us": 3_000_000}]}}}
        failure = editor.WindowFailure(2, "shot2", "EVIDENCE_SPAN_TOO_LONG")

        def review(_manifest, target, _directory, sentence, shot, window, attempt_metadata=None):
            self.assertEqual((shot["shot_id"], window), ("shot1", (3_000_000, 3_800_000)))
            key = "group-tail"
            target.setdefault("window_reviews", {})[key] = {
                "verdict": "matched", "same_product": True, "basis": "product_display",
                "observation": "上一组的动作还在继续", "reason": "同商品动作顺延",
                "confidence": 0.9, "supported_point_ids": [], "time_sensitive": False,
                "scene_ids": [], "source_identity": contract.source_identity(shot["video"]),
                "evidence_intervals_us": [{"start": window[0], "end": window[1]}],
                "review_window_us": {"start": window[0], "end": window[1]},
                "sentence_index": 2, "shot_id": shot["shot_id"]}
            return key

        with patch.object(editor, "_review_proposed_window", side_effect=review), \
                patch.object(editor, "_assemble", return_value={"ok": True}):
            self.assertTrue(editor._extend_previous_action(
                self.manifest, self.analysis, plan, self.root, failure, None))
        self.assertEqual(plan["rows"][1]["parts"][0]["source_start_us"], 3_000_000)
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot1")

        plan["continuity_reviews"]["group-1"]["input"]["members"].append(
            {"index": 4, "start_us": 3_000_000, "end_us": 4_000_000})
        plan["rows"][1] = {"index": 2, "parts": [{"shot_id": "shot2", "audio_duration_us": 800_000}]}
        with patch.object(editor, "_review_proposed_window") as blocked:
            self.assertFalse(editor._extend_previous_action(
                self.manifest, self.analysis, plan, self.root, failure, None))
            blocked.assert_not_called()

    def test_short_continuation_reserves_tail_padding_before_review(self):
        plan = self.plan()
        plan['sentences'][1] = {'index': 2, 'text': '顺便说', 'kind': 'hook', 'selling_points': []}
        self.manifest['segments'][1] = {'text': '顺便说', 'audio_duration_us': 800_000}
        self.manifest.update(tail_pad_s=.04, tail_trim_s=0)
        shot = {**self.shots[0], 'source_end': 3.82, 'material_duration_us': 3_820_000}
        failure = editor.WindowFailure(2, 'shot2', 'EVIDENCE_SPAN_TOO_LONG')
        with patch.object(editor, '_single_part_end', return_value=(shot, 3_000_000)), \
                patch.object(editor, '_review_proposed_window') as review:
            self.assertFalse(editor._extend_previous_action(self.manifest, self.analysis, plan, self.root, failure, None))
        review.assert_not_called()

    def test_short_line_stays_blocked_when_the_previous_shot_has_no_room(self):
        plan = self.plan()
        plan["sentences"][1] = {"index": 2, "text": "顺便说", "kind": "hook",
                                "selling_points": [], "candidate_ids": ["shot2"], "scene_ids": []}
        self.manifest["segments"][0]["audio_duration_us"] = 500_000
        self.manifest["segments"][1] = {"text": "顺便说", "audio_duration_us": 800_000}
        plan["rows"][0]["parts"][0].update(audio_duration_us=500_000, source_start_us=9_200_000)
        plan["reviews"]["1"][0]["evidence_intervals_us"] = [{"start": 9_200_000, "end": 9_500_000}]
        failure = editor.WindowFailure(2, "shot2", "SOURCE_TOO_SHORT")
        with patch.object(editor, "_review_proposed_window") as review:
            self.assertFalse(editor._extend_previous_action(
                self.manifest, self.analysis, plan, self.root, failure, None))
            review.assert_not_called()

    def test_short_line_with_evidence_too_long_tries_the_previous_shot_before_recrop(self):
        plan = self.plan()
        plan["sentences"][1] = {"index": 2, "text": "很舒服，", "kind": "product_intro",
                                "selling_points": [], "candidate_ids": ["shot2"], "scene_ids": []}
        failure = editor.WindowFailure(2, "shot2", "EVIDENCE_SPAN_TOO_LONG")
        order = []

        def revalidate(*_args, **_kwargs):
            if not order:
                raise failure
            return {"ok": True}

        def extend(*_args, **_kwargs):
            order.append("extend")
            return True

        def recrop(*_args, **_kwargs):
            order.append("recrop")
            return True

        with patch.object(editor, "_revalidate_rows", side_effect=revalidate), \
                patch.object(editor, "_extend_previous_action", side_effect=extend), \
                patch.object(editor, "_repair_selected_window", side_effect=recrop), \
                patch.object(editor.sentence_continuity, "repair", return_value=False):
            result = editor._repair_reviewed_rows(
                self.manifest, self.analysis, plan, self.root, None, set())
        self.assertEqual(order, ["extend"])
        self.assertTrue(result["ok"])

    def test_selling_point_span_still_recrops_before_the_previous_shot(self):
        plan = self.plan()
        failure = editor.WindowFailure(2, "shot2", "EVIDENCE_SPAN_TOO_LONG")
        order = []

        def revalidate(*_args, **_kwargs):
            if "recrop" not in order:
                raise failure
            return {"ok": True}

        def extend(*_args, **_kwargs):
            order.append("extend")
            return True

        def recrop(*_args, **_kwargs):
            order.append("recrop")
            return True

        with patch.object(editor, "_revalidate_rows", side_effect=revalidate), \
                patch.object(editor, "_extend_previous_action", side_effect=extend), \
                patch.object(editor, "_repair_selected_window", side_effect=recrop), \
                patch.object(editor.sentence_continuity, "repair", return_value=False):
            editor._repair_reviewed_rows(self.manifest, self.analysis, plan, self.root, None, set())
        self.assertEqual(order, ["recrop"])

    def _absorb_plan(self, durations):
        texts = ["新升级的7层瞬吸结构", "能在液体流下就快速下渗", "纸巾按压还不反渗"]
        manifest = copy.deepcopy(self.manifest)
        manifest["segments"] = [{"text": text, "audio_duration_us": audio}
                                for text, audio in zip(texts, durations)]
        analysis = copy.deepcopy(self.analysis)
        video = self.root / "source3.mp4"
        video.write_bytes(b"synthetic source")
        analysis["shots"].append({"shot_id": "shot3", "video": str(video), "source_start": 0,
                                   "source_end": 10, "duration": 10, "status": "ready_for_matching"})
        plan = self.plan()
        plan["identity"]["editorial_rules"] = contract.rules_identity(manifest)
        plan["sentences"], plan["reviews"], plan["rows"] = [], {}, []
        for index, (text, audio) in enumerate(zip(texts, durations), 1):
            sid = f"shot{index}"
            shot = analysis["shots"][index - 1]
            plan["sentences"].append({
                "index": index, "text": text, "kind": "selling_point",
                "selling_points": [{"id": f"p{index}", "text": text}],
                "candidate_ids": [sid], "scene_ids": []})
            plan["reviews"][str(index)] = [{
                **copy.deepcopy(self.reviews["1"][0]), "shot_id": sid,
                "supported_point_ids": [f"p{index}"],
                "source_identity": contract.source_identity(shot["video"])}]
            plan["rows"].append({"index": index, "parts": [
                {"shot_id": sid, "audio_duration_us": audio, "source_start_us": 2_000_000}]})
        return manifest, analysis, plan

    def _phase_review(self, plan, sentence, shot, window):
        key = f"phase-{sentence['index']}"
        identity = contract.source_identity(shot["video"])
        existing = next((r for r in plan["reviews"].get(str(sentence["index"]), [])
                         if r.get("shot_id") == shot["shot_id"] and r.get("verdict") == "matched"), None)
        if existing:
            identity = existing["source_identity"]
        plan.setdefault("window_reviews", {})[key] = {
            "verdict": "matched", "same_product": True, "basis": "visible_result",
            "observation": "倒液后液体渗入巾面", "reason": "相位切开",
            "confidence": 0.9, "supported_point_ids": [p["id"] for p in sentence["selling_points"]],
            "time_sensitive": False, "scene_ids": [], "source_identity": identity,
            "shot_id": shot["shot_id"], "sentence_index": sentence["index"],
            "evidence_intervals_us": [{"start": window[0], "end": window[1]}],
            "review_window_us": {"start": window[0], "end": window[1]}}
        return key

    def _joint_experiment_review(self, _manifest, context, _shot, _directory):
        from orchestrator.policy import continuity
        observations = [{'index': m['index'], 'verdict': 'matched', 'same_product': True,
            'basis': 'visible_result', 'phase': 'observed', 'observation': 'actual phase', 'reason': 'supports sentence',
            'supported_point_ids': [p['id'] for p in m['selling_points']], 'time_sensitive': False, 'scene_ids': [],
            'evidence_intervals_us': [{'start': m['start_us'], 'end': m['end_us']}]} for m in context['members']]
        return {'schema': continuity.SCHEMA, 'input': context, 'review': {
            'verdict': 'matched', 'same_product': True, 'same_demonstration': True, 'same_selling_point': True,
            'semantic_continuity': True, 'complete_action': True, 'result_preserved': True,
            'shared_point': 'experiment', 'product_observation': 'same product',
            'demonstration_observation': '同一样品倒液吸收后纸巾按压并提起，纸面干燥', 'observation': 'complete experiment',
            'reason': 'continuous phases', 'confidence': .9,
            'complete_intervals_us': [copy.deepcopy(context['window_us'])], 'members': observations}}

    def test_same_file_split_demonstrations_are_not_joined_without_joint_evidence(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        original = copy.deepcopy(plan['rows'])
        phases = {'pour': [1.0, 2.5], 'absorb': [2.5, 5.5], 'wipe': [7.0, 9.0]}
        with patch('orchestrator.vision.phase_timing.locate', return_value={
                'ok': True, 'complete': True, 'phases': phases, 'note': 'two different demonstrations'}), \
                patch.object(editor, '_review_proposed_window',
                    side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, 'review_group') as joint:
            self.assertFalse(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual(plan['rows'], original)
        joint.assert_not_called()

    def test_contiguous_phase_cuts_still_require_joint_demonstration_review(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        original = copy.deepcopy(plan['rows'])
        phases = {'pour': [1.0, 2.5], 'absorb': [2.5, 3.5], 'wipe': [3.5, 5.5]}
        with patch('orchestrator.vision.phase_timing.locate', return_value={
                'ok': True, 'complete': True, 'phases': phases}), \
                patch.object(editor, '_review_proposed_window',
                    side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, 'review_group',
                             side_effect=ValueError('CONTINUITY_JOINT_REVIEW_UNCERTAIN')) as joint:
            self.assertFalse(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual(plan['rows'], original)
        self.assertGreaterEqual(joint.call_count, 1)

    def test_adjacent_absorb_lines_share_one_experiment_cut_by_phase(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0], "wipe": [3.5, 5.5]}
        with patch("orchestrator.vision.phase_timing.locate", return_value={"ok": True, "phases": phases}), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            self.assertTrue(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual([row["parts"][0]["shot_id"] for row in plan["rows"]], ["shot1", "shot1", "shot1"])
        self.assertEqual([row["parts"][0]["source_start_us"] for row in plan["rows"]],
                         [1_000_000, 2_200_000, 3_500_000])
        self.assertTrue(all(row.get("continuity_key") for row in plan["rows"]))
        self.assertTrue(editor._assemble(manifest, analysis, plan, narration_timing=None)["ok"])

    def test_phase_repair_requires_reviewed_experiment_even_when_ordinary_cuts_were_preselected(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        for sentence, role in zip(plan["sentences"], ("absorption", "absorption", "rewet")):
            sentence["experiment_role"] = role
        with patch.object(editor.experiment_groups, "observe_pair", side_effect=ValueError("wipe unconfirmed")):
            with self.assertRaisesRegex(ValueError, "EXPERIMENT_GROUP_PENDING"):
                editor._repair_reviewed_rows(manifest, analysis, plan, self.root, None, set())

    def test_a_later_sentence_rejection_does_not_drop_the_pour(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        manifest["qc_rejected_shots"] = {"3": ["shot1"]}
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0], "wipe": [3.5, 5.5]}
        with patch("orchestrator.vision.phase_timing.locate", return_value={"ok": True, "phases": phases}), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            self.assertFalse(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual([row["parts"][0]["shot_id"] for row in plan["rows"]], ["shot1", "shot2", "shot3"])

    def test_missing_wipe_phase_keeps_the_press_line_on_its_own_shot(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0]}
        with patch("orchestrator.vision.phase_timing.locate", return_value={"ok": True, "phases": phases}), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            editor._place_absorb_experiment(manifest, analysis, plan, self.root, None)
        self.assertEqual(plan["rows"][0]["parts"][0]["shot_id"], "shot1")
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot2")
        self.assertEqual(plan["rows"][2]["parts"][0]["shot_id"], "shot3")
        self.assertTrue(any(note.get("reason") == "PHASE_UNLOCATED" for note in plan["absorb_phase_notes"]))

    def test_unrelated_reviewed_press_is_not_assumed_to_be_same_experiment(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        plan["sentences"][2]["text"] = "吸完之后不粘腻"
        manifest["segments"][2]["text"] = "吸完之后不粘腻"
        shot2 = analysis["shots"][1]
        plan["reviews"]["3"].append({
            **copy.deepcopy(self.reviews["1"][0]), "shot_id": "shot2",
            "source_identity": contract.source_identity(shot2["video"]),
            "observation": "纸巾按压后巾面干爽",
            "evidence_intervals_us": [{"start": 2_000_000, "end": 2_800_000}],
            "time_sensitive": False})
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0]}
        with patch("orchestrator.vision.phase_timing.locate", return_value={"ok": True, "phases": phases}), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            self.assertFalse(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual(plan["rows"][2]["parts"][0]["shot_id"], "shot3")
        self.assertNotIn("absorb_phase", plan["rows"][2]["parts"][0])
        self.assertTrue(any(note.get("reason") == "PHASE_UNLOCATED" for note in plan["absorb_phase_notes"]))

    def test_absorb_group_retries_another_candidate_when_first_cannot_fit(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        short = {'pour': [1.0, 1.4], 'absorb': [1.4, 1.8], 'wipe': [7.0, 7.5]}
        full = {'pour': [1.0, 2.5], 'absorb': [2.5, 7.0], 'wipe': [3.5, 5.5]}
        def locate(shot, *_args, **_kwargs):
            return {'ok': True, 'phases': short if shot['shot_id'] == 'shot1' else full}
        with patch('orchestrator.vision.phase_timing.locate', side_effect=locate), \
                patch.object(editor, '_review_proposed_window',
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, 'review_group', side_effect=self._joint_experiment_review):
            self.assertTrue(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual([row['parts'][0]['shot_id'] for row in plan['rows']], ['shot2'] * 3)

    def test_absorb_group_uses_a_later_pour_when_the_opener_does_not_locate(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0], "wipe": [3.5, 5.5]}

        def locate(shot, *_args, **_kwargs):
            if shot.get("shot_id") == "shot1":
                return {"ok": False, "reason": "NO_POUR"}
            return {"ok": True, "phases": phases}

        with patch("orchestrator.vision.phase_timing.locate", side_effect=locate), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            self.assertTrue(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertEqual([row["parts"][0]["shot_id"] for row in plan["rows"]], ["shot2", "shot2", "shot2"])
        self.assertTrue(all(row.get("continuity_key") for row in plan["rows"]))

    def test_nonstick_line_uses_the_tissue_press(self):
        manifest, analysis, plan = self._absorb_plan((1_200_000, 1_300_000, 1_400_000))
        plan["sentences"][2]["text"] = "吸完之后不粘腻"
        manifest["segments"][2]["text"] = "吸完之后不粘腻"
        phases = {"pour": [1.0, 2.5], "absorb": [2.5, 7.0], "wipe": [3.5, 5.5]}
        with patch("orchestrator.vision.phase_timing.locate", return_value={"ok": True, "phases": phases}), \
                patch.object(editor, "_review_proposed_window",
                             side_effect=lambda *args, **kwargs: self._phase_review(plan, args[3], args[4], args[5])), \
                patch.object(editor.sentence_continuity, "review_group", side_effect=self._joint_experiment_review):
            self.assertTrue(editor._place_absorb_experiment(manifest, analysis, plan, self.root, None))
        self.assertTrue(plan["rows"][2].get("continuity_key"))
        self.assertEqual(plan["rows"][2]["parts"][0]["shot_id"], "shot1")

    def test_repeated_comfort_lines_take_two_different_touch_shots(self):
        plan = self.plan()
        plan["sentences"][0].update(text="用着非常舒适", selling_points=[{"id": "p1", "text": "舒适"}])
        plan["sentences"][1].update(text="面层也很柔软舒适", selling_points=[{"id": "p1", "text": "面层柔软"}])
        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        same = {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot1",
                "source_identity": contract.source_identity(self.shots[0]["video"]),
                "evidence_intervals_us": [{"start": 2_000_000, "end": 2_800_000}],
                "time_sensitive": False, "basis": "editorial_fit"}
        longer = {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot2",
                  "source_identity": contract.source_identity(self.shots[1]["video"]),
                  "evidence_intervals_us": [{"start": 1_000_000, "end": 5_000_000}],
                  "time_sensitive": False, "basis": "editorial_fit"}
        plan["reviews"]["2"] = [same, longer]

        def review(_manifest, target, _directory, sentence, shot, window, attempt_metadata=None):
            self.assertEqual(shot["shot_id"], "shot2")
            key = "comfort-other"
            target.setdefault("window_reviews", {})[key] = {
                "verdict": "matched", "same_product": True, "basis": "editorial_fit",
                "observation": "手在另一条面层上抚摸", "reason": "这段抚摸完整",
                "confidence": 0.9, "supported_point_ids": ["p1"], "time_sensitive": False,
                "placement_review": True, "scene_ids": [],
                "source_identity": contract.source_identity(shot["video"]),
                "evidence_intervals_us": [{"start": window[0], "end": window[1]}],
                "review_window_us": {"start": window[0], "end": window[1]},
                "sentence_index": sentence["index"], "shot_id": shot["shot_id"]}
            return key

        with patch.object(editor, "_review_proposed_window", side_effect=review):
            fixed = editor._repair_repeated_window(
                self.manifest, self.analysis, plan, self.root, None, 2, set())
        self.assertTrue(fixed)
        part = plan["rows"][1]["parts"][0]
        self.assertEqual(part["shot_id"], "shot2")
        self.assertEqual(part["source_start_us"], 1_000_000)

    def test_repeat_repair_expands_at_most_one_round_of_actual_reviews(self):
        plan = self.plan()
        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        duplicate = {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot1",
                     "source_identity": contract.source_identity(self.shots[0]["video"])}
        plan["reviews"]["2"] = [duplicate]
        plan["sentences"][1]["candidate_ids"] = ["shot1", "shot2"]
        expanded = set()
        with patch.object(editor, "_review_pool", return_value=([duplicate, self.reviews["2"][0]], {})) as review:
            fixed = editor._repair_repeated_window(self.manifest, self.analysis, plan, self.root, None, 2, expanded)
        self.assertTrue(fixed)
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot2")
        self.assertEqual(review.call_count, 1)
        self.assertEqual(plan["duplicate_repair_reviews"][0]["new_candidates"], ["shot2"])

        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        plan["reviews"]["2"] = [duplicate, {"shot_id": "shot2", "verdict": "uncertain"}]
        with patch.object(editor, "_review_pool") as review:
            self.assertFalse(editor._repair_repeated_window(self.manifest, self.analysis, plan, self.root, None, 2, expanded))
            review.assert_not_called()
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot1")

    def test_conflict_details_do_not_fold_distinct_spans_into_one_pair(self):
        def segment(windows):
            return {"span_parts": [{"video": "same", "ai_selection": {"video": "same",
                "window_us": {"start": a * 1_000_000, "end": b * 1_000_000}}} for a, b in windows]}
        before = [segment([(0, 1)]), segment([(2, 3), (5, 6), (7, 8)]), segment([(.5, 2.5)])]
        after = [segment([(0, 1)]), segment([(2, 3), (5, 6), (7, 8)]), segment([(5.5, 7.5)])]
        self.assertLess(set(contract.sequence_errors_all(after)), set(contract.sequence_errors_all(before)))
        self.assertFalse(set(contract.sequence_conflict_details(after)) < set(contract.sequence_conflict_details(before)))
        self.assertEqual(len(contract.sequence_conflict_details(after)), 2)

    def test_multiple_duplicate_pairs_are_fixed_without_losing_full_gate(self):
        plan = self.plan(); manifest = copy.deepcopy(self.manifest); analysis = copy.deepcopy(self.analysis)
        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        plan["reviews"]["2"].insert(0, {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot1",
            "source_identity": contract.source_identity(self.shots[0]["video"])})
        for index in (3, 4):
            video = self.root / f"source{index}.mp4"; video.write_bytes(b"synthetic source")
            sid = f"shot{index}"
            analysis["shots"].append({"shot_id": sid, "video": str(video), "source_start": 0,
                "source_end": 10, "duration": 10, "status": "ready_for_matching"})
            text = f"测试卖点{index}"
            manifest["segments"].append({"text": text, "audio_duration_us": 1_000_000})
            plan["sentences"].append({"index": index, "text": text, "kind": "selling_point",
                "selling_points": [{"id": "p1", "text": text}], "candidate_ids": [sid], "scene_ids": []})
            plan["reviews"][str(index)] = [{**copy.deepcopy(self.reviews["2"][0]), "shot_id": sid,
                "source_identity": contract.source_identity(video)}]
            plan["rows"].append({"index": index, "parts": [{"shot_id": sid, "audio_duration_us": 1_000_000,
                                                             "source_start_us": 2_000_000}]})
        plan["rows"][3]["parts"][0]["shot_id"] = "shot3"
        plan["reviews"]["4"].insert(0, {**copy.deepcopy(plan["reviews"]["4"][0]), "shot_id": "shot3",
            "source_identity": contract.source_identity(analysis["shots"][2]["video"])})
        with patch.object(editor, "_call", return_value={"rows": copy.deepcopy(plan["rows"])}) as call, \
             patch.object(editor, "_place_absorb_experiment", return_value=False) as phases, \
             patch.object(editor.experiment_groups, "repair", return_value=False) as groups:
            editor._edit_plan(manifest, analysis, plan, self.root)
        phases.assert_not_called()
        groups.assert_called_once()
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["rows"][1]["parts"][0]["shot_id"], "shot2")
        self.assertEqual(plan["rows"][3]["parts"][0]["shot_id"], "shot4")
        self.assertEqual(call.call_count, 1)
        self.assertTrue(editor._assemble(manifest, analysis, plan, narration_timing=None, verify_sources=True)["ok"])

    def test_duplicate_expansion_excludes_historical_transient_failures_from_new_budget(self):
        plan = self.plan()
        plan["rows"][1]["parts"][0]["shot_id"] = "shot1"
        duplicate = {**copy.deepcopy(self.reviews["2"][0]), "shot_id": "shot1",
                     "source_identity": contract.source_identity(self.shots[0]["video"])}
        timeout = {"shot_id": "shot2", "verdict": "uncertain", "error": "AI_EDITOR_CALL_FAILED: [REQUEST_TIMEOUT]"}
        plan["reviews"]["2"] = [duplicate, timeout]
        plan["sentences"][1]["candidate_ids"] = ["shot1", "shot2"] + [f"extra{i}" for i in range(12)]
        with patch.object(editor, "_review_pool", return_value=([duplicate], {})) as review:
            self.assertFalse(editor._repair_repeated_window(self.manifest, self.analysis, plan, self.root, None, 2, set()))
        sentence = review.call_args.args[1]
        self.assertNotIn("shot2", sentence["candidate_ids"])
        self.assertEqual(len(plan["duplicate_repair_reviews"][0]["new_candidates"]), 8)
        self.assertNotIn(timeout, review.call_args.kwargs["existing_reviews"])

    def test_transient_resume_reuses_successful_sentence_and_invalidates_changed_input(self):
        coverage = {"feasible": True, "exhausted": True, "uncertain": 0, "checked": 1, "total": 1}
        def first(manifest, sentence, *args, **kwargs):
            if sentence["index"] == 2:
                raise ValueError("AI_EDITOR_CALL_FAILED:vision request failed [DEADLINE_EXCEEDED]")
            return self.reviews["1"], coverage
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory", return_value=copy.deepcopy(self.sentences)), \
                patch.object(editor, "_review_pool", side_effect=first):
            failed = editor.prepare(self.manifest, self.analysis, self.root)
        self.assertTrue(failed["ai_editor_plan"]["failure"]["retryable"])
        resumed = {**self.manifest, "draft_name": "new-recovery", "parent_run_id": "new-parent"}
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory") as inventory, \
                patch.object(editor, "_review_pool", return_value=(self.reviews["2"], coverage)) as pool, \
                patch.object(editor, "_call", return_value={"rows": copy.deepcopy(self.rows)}):
            result = editor.prepare(resumed, self.analysis, self.root)
        self.assertTrue(result["ai_editor_plan"]["ok"], result["ai_editor_plan"].get("issues"))
        inventory.assert_not_called()
        self.assertEqual([call.args[1]["index"] for call in pool.call_args_list], [2])
        changed = copy.deepcopy(resumed)
        changed["segments"][0]["text"] = "新文案不能借用旧观察"
        with patch.object(editor, "_editor_model", return_value="offline"), \
                patch.object(editor, "_inventory", side_effect=ValueError("stop before model")) as inventory:
            editor.prepare(changed, self.analysis, self.root)
        inventory.assert_called_once()

    def test_provider_cause_survives_match_cli_and_task_contract(self):
        input_path = self.root / "input.json"
        input_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        for message, retryable in (("AI_EDITOR_CALL_FAILED:vision request failed [DEADLINE_EXCEEDED]", True),
                                   ("AI_EDITOR_CALL_FAILED:HTTP 401 unauthorized; request timeout", False),
                                   ("AI_EDITOR_CALL_FAILED: [EMPTY_CONTENT]", True)):
            with self.subTest(message=message), patch.object(editor, "_editor_model", return_value="offline"), \
                    patch.object(editor, "_inventory", side_effect=ValueError(message)):
                analysis = editor.prepare(self.manifest, self.analysis, self.root)
            with patch.object(cli, "_run_shot_analysis", return_value=self.analysis), \
                    patch("orchestrator.vision.material_corrections.apply", side_effect=lambda m, a, r: a), \
                    patch.object(editor, "prepare", return_value=analysis):
                _, blocker = cli._temporary_match(self.manifest, input_path, self.root)
            result = result_contract(blocker, task_id="offline", run_id="offline", task_log="offline")
            self.assertEqual(result["status"], "VISION_CALL_FAILED")
            self.assertEqual(result["retryable"], retryable)
            self.assertEqual(result["resume_stage"], "semantic_match")
            self.assertEqual(result["next_action"], "retry_stage" if retryable else "manual_review")

    def test_current_qc_protocol_keeps_confidence_floor_and_rejects_old_response(self):
        model = {"response_version": visual_qc_contract.AI_RESPONSE_VERSION, "overall": "PASS", "segments": [
            {"index": 1, "match_level": "DIRECT", "visual_ok": True, "observed": "合成可见事实",
             "reason": "支持其中一个具体点，另一点未确认", "confidence": .1}]}
        self.assertTrue(visual_qc_contract.response_errors(model, 1, expected_version=visual_qc_contract.AI_RESPONSE_VERSION))
        model["segments"][0]["confidence"] = .9
        self.assertEqual(visual_qc_contract.response_errors(model, 1, expected_version=visual_qc_contract.AI_RESPONSE_VERSION), [])
        model["response_version"] = "chatcut-visual-qc-response-v4"
        self.assertIn("RESPONSE_VERSION_UNSUPPORTED", visual_qc_contract.response_errors(
            model, 1, expected_version=visual_qc_contract.AI_RESPONSE_VERSION))
