"""Default selection/recovery/writer regression; all observations are frozen."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import ai_editor_contract as contract
from orchestrator.application.engine import OrchestrationEngine
from orchestrator.application import headless_production
from orchestrator.quality import ai_editor_qc, draft_visual_qc
from orchestrator.domain.clips import Clip
from orchestrator.policy import playback
from orchestrator.selection import ai_editor as editor, shot_analyzer, timing_contract as timing


def process(start=0, end=20_000_000):
    return {"schema": playback.OBSERVATION_SCHEMA, "kind": "process",
            "start_us": start, "end_us": end, "observed": "Reviewed continuous process without key contact or result"}


class ProductionPlaybackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = {"head_trim_s": 0, "tail_trim_s": 0, "tail_pad_s": 0,
                         "product": "synthetic", "selection_mode": "ai_editor",
                         "segments": [{"text": "first", "audio_duration_us": 2_000_000},
                                      {"text": "second", "audio_duration_us": 2_000_000}]}
        self.shots, self.reviews = [], []
        for sid, length in (("long", 10), ("short", 1), ("other", 1)):
            video = self.root / (sid + '.mp4')
            video.write_bytes(sid.encode())
            self.shots.append({"shot_id": sid, "video": str(video), "status": "ready_for_matching",
                               "source_start": 0, "source_end": 12, "material_duration_us": 12_000_000})
            self.reviews.append({"shot_id": sid, "verdict": "matched", "same_product": True,
                "basis": "editorial_fit", "observation": "Complete action and visible result",
                "reason": "frozen review", "confidence": .9, "supported_point_ids": ["p1"],
                "time_sensitive": False, "scene_ids": [],
                "evidence_intervals_us": [{"start": 0, "end": length * 1_000_000}],
                "source_identity": contract.source_identity(video)})
        self.analysis = {"shots": self.shots}
        identity = {"model": "fixture", "manifest_sha256": contract.digest(self.manifest),
                    "timing_sha256": contract.digest(None), "analysis_sha256": contract.digest(self.analysis),
                    "policy_version": contract.POLICY_VERSION, "editorial_rules": contract.rules_identity(self.manifest)}
        self.plan = {"schema": contract.PLAN_SCHEMA, "ok": True, "policy_version": contract.POLICY_VERSION,
                     "identity": identity, "resume_identity": {**identity, "editorial_prompt_sha256": contract.digest(contract.policy_prompt(self.manifest))}, "display_reviews": [],
                     "sentences": [{"index": i, "text": text, "kind": "selling_point",
                         "selling_points": [{"id": "p1", "text": text}],
                         "candidate_ids": ids} for i, text, ids in
                         ((1, "first", ["long", "short"]), (2, "second", ["other"]))],
                     "reviews": {"1": self.reviews[:2], "2": self.reviews[2:]},
                     "coverage": {str(i): {"feasible": True} for i in (1, 2)},
                     "rows": [{"index": i, "parts": [{"shot_id": sid, "audio_duration_us": 2_000_000}]}
                              for i, sid in ((1, "long"), (2, "other"))]}

    def test_cached_success_reselects_only_bad_sentence_without_api_or_analysis(self):
        before = copy.deepcopy(self.plan)
        with patch.object(editor, '_call', side_effect=AssertionError('API forbidden')):
            result = shot_analyzer.match_manifest(self.manifest, {**self.analysis, "ai_editor_plan": self.plan})
        self.assertTrue(result['ok'], result)
        self.assertEqual([s['shot_id'] for s in result['segments']], ['short', 'other'])
        self.assertEqual([r['index'] for r in result['playback_repairs']], [1])
        self.assertEqual(self.plan, before)
        self.assertTrue(all(s['video_speed'] == 1 for s in result['segments']))

    def test_cache_relocation_preserves_observations_through_prepare_and_match(self):
        self.analysis['vision_analysis'] = {'model': 'fixture', 'cache_wait_s': 0.0, 'partial': False,
                                            'cache_path': 'old/material_vision.json'}
        for key in ('identity', 'resume_identity'):
            self.plan[key]['analysis_sha256'] = editor._analysis_digest(self.analysis)
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        original_reviews = copy.deepcopy(self.plan['reviews'])
        self.analysis['vision_analysis'].update(cache_wait_s=0.047, cache_path='new/material_vision.json')
        before = copy.deepcopy(self.analysis)
        with patch.object(editor, '_editor_model', return_value='fixture'), \
             patch.object(editor, '_call', side_effect=AssertionError('API forbidden')), \
             patch.object(editor, '_review', side_effect=AssertionError('pixel re-review forbidden')):
            prepared = editor.prepare(self.manifest, self.analysis, self.root)
            result = editor.match_manifest(self.manifest, prepared)
        self.assertTrue(result['ok'], result)
        self.assertEqual([r['shot_id'] for r in result['segments']], ['short', 'other'])
        self.assertEqual(prepared['ai_editor_plan']['reviews'], original_reviews)
        self.assertEqual(self.analysis, before)

    def test_duplicate_expansion_really_reviews_fresh_candidates_despite_feasible_old_pool(self):
        aliases = ['long', 'alias_a', 'alias_b']
        self.analysis['shots'] = [{**self.shots[0], 'shot_id': sid} for sid in aliases] + [self.shots[2]]
        old_reviews = [{**self.reviews[0], 'shot_id': sid, 'supported_point_ids': [],
            'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}]} for sid in aliases]
        self.plan['display_reviews'] = old_reviews
        for sentence, row in zip(self.plan['sentences'], self.plan['rows']):
            sentence.update(kind='product_intro', selling_points=[], candidate_ids=aliases + ['other'])
            row['parts'] = [{'shot_id': 'long', 'audio_duration_us': 2_000_000}]
        fresh = {**self.reviews[2], 'supported_point_ids': []}
        def round_results(ids, _shots, _directory, review, **kwargs):
            return iter((sid, review(sid)) for sid in ids)
        with patch.object(editor, '_iter_review_round', side_effect=round_results), \
             patch.object(editor, '_review', return_value=fresh) as observe:
            repaired = editor._repair_repeated_window(self.manifest, self.analysis, self.plan,
                self.root, None, 2, set())
        self.assertTrue(repaired)
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(self.plan['display_reviews'][:3], old_reviews)
        self.assertEqual(self.plan['duplicate_repair_reviews'][-1]['reviewed_candidates'], ['other'])
        self.assertTrue(editor._assemble(self.manifest, self.analysis, self.plan,
            narration_timing=None, verify_sources=True)['ok'])

    def display_duplicate_fixture(self):
        self.manifest.update(head_trim_s=.3, tail_trim_s=.2)
        self.analysis['shots'] = [self.shots[0], self.shots[2]]
        self.plan['display_reviews'] = [
            {**self.reviews[0], 'basis': 'product_display', 'supported_point_ids': [],
             'evidence_intervals_us': [{'start': 1_000_000, 'end': 2_000_000}]},
            {**self.reviews[2], 'basis': 'product_display', 'supported_point_ids': [],
             'evidence_intervals_us': [{'start': 1_000_000, 'end': 10_000_000}]}]
        for sentence, row in zip(self.plan['sentences'], self.plan['rows']):
            sentence.update(kind='hook', selling_points=[], candidate_ids=['long', 'other'])
            row['parts'] = [{'shot_id': 'long', 'audio_duration_us': 2_000_000}]
        baseline = editor._assemble(self.manifest, self.analysis, self.plan,
            narration_timing=None, verify_sources=True, validate_sequence=False)
        return baseline, set(contract.sequence_conflict_details(baseline['segments']))

    def test_display_duplicate_uses_new_guarded_original_speed_pixels_and_preserves_old_facts(self):
        baseline, conflicts = self.display_duplicate_fixture()
        before = copy.deepcopy(self.plan['display_reviews'])
        def observe(_manifest, sentence, shot, directory, *, dense=False, prepared_media=None):
            self.assertTrue(dense)
            self.assertGreaterEqual(shot['source_start'], .3)
            self.assertLessEqual(shot['source_end'], 11.8)
            self.assertAlmostEqual(shot['source_end'] - shot['source_start'], 2)
            lo, hi = round(shot['source_start'] * 1e6), round(shot['source_end'] * 1e6)
            return {**self.reviews[2], 'supported_point_ids': [],
                'review_window_us': {'start': lo, 'end': hi},
                'evidence_intervals_us': [{'start': lo + 100_000, 'end': hi - 100_000}]}
        with patch.object(editor, '_review', side_effect=observe) as review:
            self.assertTrue(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.plan['display_reviews'], before)
        self.assertEqual(sum(r['index'] == 2 for r in self.plan['window_repair_attempts'].values()), 1)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)
        self.assertEqual(result['segments'][1]['video_speed'], 1)
        self.assertEqual(contract.sequence_errors_all(result['segments']), [])

    def test_display_duplicate_rejection_does_not_change_rows(self):
        baseline, conflicts = self.display_duplicate_fixture()
        self.manifest['qc_rejected_shots'] = {'2': ['long']}
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(editor, '_review', return_value={'verdict': 'uncertain'}) as review:
            self.assertFalse(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.plan['rows'], before)
        self.assertFalse(self.plan.get('window_reviews'))

    def test_explicit_reuse_limit_selects_an_independently_reviewed_alternative(self):
        self.display_duplicate_fixture()
        self.manifest['max_source_reuse'] = 1
        self.plan['display_reviews'][1]['evidence_intervals_us'] = [
            {'start': 1_000_000, 'end': 2_000_000}]
        self.assertTrue(editor._repair_repeated_window(self.manifest, self.analysis,
            self.plan, self.root, None, 2, set()))
        result = editor._assemble(self.manifest, self.analysis, self.plan,
                                  narration_timing=None, verify_sources=True)
        self.assertEqual([r['temporary_shot_id'] for r in result['segments']], ['long', 'other'])

    def test_exhausted_display_pool_tries_another_source_at_fixed_cta_length(self):
        self.display_duplicate_fixture()
        self.manifest["max_source_reuse"] = 1
        fixed = copy.deepcopy(self.plan["rows"][0])
        def observe(_manifest, sentence, shot, directory, **kwargs):
            self.assertEqual(shot["shot_id"], "other")
            self.assertTrue(sentence["require_sentence_fit"])
            start, end = (round(shot[k] * 1e6) for k in ("source_start", "source_end"))
            self.assertEqual(end - start, 2_000_000)
            return {**self.reviews[2], "supported_point_ids": [], "sentence_fit": True,
                    "sentence_fit_claim": sentence["text"], "sentence_observation": "同款多包陈列能辨认",
                    "review_window_us": {"start": start, "end": end},
                    "evidence_intervals_us": [{"start": start, "end": end}]}
        with patch.object(editor, "_review", side_effect=observe) as review:
            self.assertTrue(editor._repair_repeated_window(self.manifest, self.analysis, self.plan,
                                                           self.root, None, 2, set()))
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.plan["rows"][0], fixed)
        self.assertTrue(self.plan["rows"][1]["parts"][0]["sentence_fit_required"])
        checked = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)
        self.assertEqual(contract.sequence_conflict_details(checked["segments"], source_reuse_limit=1), [])
        self.assertEqual(checked["segments"][1]["video_speed"], 1)

    def test_exhausted_cta_keeps_rows_when_crop_only_shows_generic_packaging(self):
        self.display_duplicate_fixture()
        self.manifest["max_source_reuse"] = 1
        fixed = copy.deepcopy(self.plan["rows"])
        with patch.object(editor, "_review", return_value={**self.reviews[2], "sentence_fit": False}) as review:
            self.assertFalse(editor._repair_repeated_window(self.manifest, self.analysis, self.plan,
                                                            self.root, None, 2, set()))
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.plan["rows"], fixed)
        self.assertFalse(self.plan.get("window_reviews"))

    def test_explicit_reuse_limit_counts_different_cuts_of_same_source(self):
        source = str(self.root / 'source.mp4')
        segments = [{'video': source, 'ai_selection': {'video': source,
            'window_us': {'start': start, 'end': start + 1_000_000}}}
            for start in (0, 2_000_000)]
        self.assertEqual(contract.sequence_errors_all(segments), [])
        self.assertEqual(contract.sequence_errors_all(segments, manifest={'max_source_reuse': 1}),
                         ['AI_EDITOR_SOURCE_REUSE_LIMIT:2'])
        multi = [{'span_parts': [segments[0], segments[1]]}]
        self.assertEqual(contract.sequence_errors_all(multi, manifest={'max_source_reuse': 1}),
                         ['AI_EDITOR_SOURCE_REUSE_LIMIT:1'])
        self.assertIsNone(contract.max_source_reuse({}))
        self.assertEqual(contract.max_source_reuse({'max_source_reuse': 2.0}), 2)
        self.assertEqual(contract.max_source_reuse({'max_source_reuse': 0, 'selection_mode': 'legacy'}), 2)
        self.assertEqual(contract.max_source_reuse({'max_source_reuse': 0, 'recovery_stage': 'draft_write'}), 2)
        for invalid in (0, -1, 'bad', 1.5, True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'MAX_SOURCE_REUSE_INVALID'):
                contract.max_source_reuse({'max_source_reuse': invalid})

    def test_reuse_limit_checks_actual_cuts_before_either_writer(self):
        for backend in ('headless', 'legacy'):
            with self.subTest(backend=backend):
                engine = OrchestrationEngine.__new__(OrchestrationEngine)
                engine.m = {'draft_backend': backend, 'max_source_reuse': 1}
                clips = [Clip('same.mp4', 0, 1), Clip('same.mp4', 3, 1)]
                with patch.object(headless_production, 'write_draft') as native, \
                        patch.object(engine, '_write_legacy_draft') as legacy:
                    result = engine.write_draft(clips, None)
                self.assertEqual(result['failure_code'], 'MAX_SOURCE_REUSE_EXCEEDED')
                native.assert_not_called()
                legacy.assert_not_called()

    def test_reuse_limit_does_not_count_explicit_preview_placeholders(self):
        clips = [Clip('placeholder.mp4', 0, 1, visual_missing=True) for _ in range(3)]
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = {'draft_backend': 'headless', 'delivery_mode': 'preview', 'max_source_reuse': 2}
        with patch.object(headless_production, 'write_draft', return_value={'status': 'SUCCESS'}) as writer:
            self.assertEqual(engine.write_draft(clips, None)['status'], 'SUCCESS')
        writer.assert_called_once()
        engine.m['delivery_mode'] = 'formal'
        with patch.object(headless_production, 'write_draft') as writer:
            self.assertEqual(engine.write_draft(clips, None)['failure_code'], 'MAX_SOURCE_REUSE_EXCEEDED')
        writer.assert_not_called()

    def test_reuse_limit_reports_original_sentence_after_preview_placeholder(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = {'delivery_mode': 'preview', 'max_source_reuse': 1}
        clips = [Clip('placeholder.mp4', 0, 1, visual_missing=True, raw_index=0),
                 Clip('same.mp4', 0, 1, raw_index=1), Clip('same.mp4', 2, 1, raw_index=2)]
        with patch.object(headless_production, 'write_draft') as writer:
            result = engine.write_draft(clips, None)
        self.assertEqual(result['issues'], ['AI_EDITOR_SOURCE_REUSE_LIMIT:3'])
        writer.assert_not_called()

    def test_old_queue_and_recovery_keep_unversioned_ai_reuse_policy(self):
        clips = [Clip('same.mp4', start, 1) for start in (0, 3, 6)]
        old = {'max_source_reuse': 2, 'record_id': 'old',
               'clip_selection_policy': {'mode': 'script_driven_semantic_match'}}
        self.assertEqual(contract.source_reuse_limit({**old, 'max_source_reuse': 1}), 1)
        self.assertIsNone(contract.source_reuse_limit({**old, 'max_source_reuse': 1,
                                                       'recovery_stage': 'draft_write'}))
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        for manifest in (old, {'max_source_reuse': 2, 'recovery_stage': 'draft_write'}):
            engine.m = manifest
            with patch.object(headless_production, 'write_draft', return_value={'status': 'SUCCESS'}):
                self.assertEqual(engine.write_draft(clips, None)['status'], 'SUCCESS')
            engine.m = {**manifest, 'source_reuse_policy': 'strict-v1'}
            with patch.object(headless_production, 'write_draft') as writer:
                self.assertEqual(engine.write_draft(clips, None)['failure_code'], 'MAX_SOURCE_REUSE_EXCEEDED')
            writer.assert_not_called()

    def test_display_duplicate_review_respects_physical_video_boundary(self):
        baseline, conflicts = self.display_duplicate_fixture()
        self.manifest['qc_rejected_shots'] = {'2': ['long']}
        self.shots[2]['material_duration_us'] = 9_000_000
        def observe(_manifest, _sentence, shot, _directory, *, dense=False, prepared_media=None):
            self.assertTrue(dense)
            self.assertLessEqual(round(shot['source_end'] * 1e6), 8_800_000)
            return {'verdict': 'uncertain'}
        with patch.object(editor, '_review', side_effect=observe) as review:
            self.assertFalse(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.assertEqual(review.call_count, 1)

    def test_display_duplicate_honours_shared_budget_and_qc_rejections(self):
        baseline, conflicts = self.display_duplicate_fixture()
        self.plan['window_repair_attempts'] = {str(i): {'index': 2, 'status': 'failed'} for i in range(3)}
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(editor, '_review', side_effect=AssertionError('Budget exhausted')):
            self.assertFalse(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.plan['window_repair_attempts'] = {}
        self.manifest['qc_rejected_shots'] = {'2': ['long', 'other']}
        with patch.object(editor, '_review', side_effect=AssertionError('Rejected candidate')):
            self.assertFalse(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.assertEqual(self.plan['rows'], before)

    def test_unusable_short_shot_does_not_hide_longer_shot_of_same_source(self):
        baseline, conflicts = self.display_duplicate_fixture()
        self.manifest['qc_rejected_shots'] = {'2': ['long']}
        self.analysis['shots'].insert(1, {**self.shots[2], 'shot_id': 'short_alias', 'source_end': 1})
        self.plan['display_reviews'].insert(1, {**self.reviews[2], 'shot_id': 'short_alias',
            'basis': 'product_display', 'supported_point_ids': [],
            'evidence_intervals_us': [{'start': 0, 'end': 500_000}]})
        def observe(_manifest, sentence, shot, directory, *, dense=False, prepared_media=None):
            lo, hi = round(shot['source_start'] * 1e6), round(shot['source_end'] * 1e6)
            return {**self.reviews[2], 'supported_point_ids': [],
                'review_window_us': {'start': lo, 'end': hi},
                'evidence_intervals_us': [{'start': lo + 100_000, 'end': hi - 100_000}]}
        with patch.object(editor, '_review', side_effect=observe) as review:
            self.assertTrue(editor._repair_display_duplicate_window(self.manifest, self.analysis,
                self.plan, self.root, None, 2, baseline, conflicts))
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.plan['rows'][1]['parts'][0]['shot_id'], 'other')

    def test_analysis_identity_retains_semantics_and_rejects_unmigrated_legacy_hash(self):
        self.analysis['vision_analysis'] = {'model': 'fixture', 'cache_wait_s': 0.1, 'partial': False,
                                            'cache_path': 'old/material_vision.json'}
        stable = editor._analysis_digest(self.analysis)
        for field, value in (('model', 'changed'), ('partial', True), ('errors', ['decode failed'])):
            changed = copy.deepcopy(self.analysis)
            changed['vision_analysis'][field] = value
            self.assertNotEqual(editor._analysis_digest(changed), stable, field)
        changed = copy.deepcopy(self.analysis)
        changed['shots'][0]['source_end'] = 11
        self.assertNotEqual(editor._analysis_digest(changed), stable)
        self.plan['identity']['analysis_sha256'] = editor._analysis_digest(self.analysis, legacy_cache_path=True)
        result = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})
        self.assertTrue(result['ok'], result)
        self.plan['identity']['analysis_sha256'] = contract.digest(self.analysis)
        result = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})
        self.assertFalse(result['ok'])
        self.assertIn('AI_EDITOR_ANALYSIS_CHANGED', str(result))

    def test_prepare_rechecks_old_feasible_flag_and_reuses_observations(self):
        folder = self.root / 'ai_editor'
        folder.mkdir()
        self.plan['duplicate_repair_reviews'] = [{'index': 1, 'reviewed_candidates': ['long']}]
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        before = copy.deepcopy(self.plan['reviews'])
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')), \
                patch.object(editor, '_review', side_effect=AssertionError('reidentification forbidden')):
            result = editor.prepare(self.manifest, self.analysis, self.root)
        plan = result['ai_editor_plan']
        self.assertTrue(plan['ok'], plan)
        self.assertEqual(plan['reviews'], before)
        self.assertEqual(plan['duplicate_repair_reviews'], self.plan['duplicate_repair_reviews'])
        self.assertEqual(plan['rows'][0]['parts'][0]['shot_id'], 'short')
        self.assertEqual(plan['rows'][1], self.plan['rows'][1])
        self.assertEqual(plan['playback_policy_version'], playback.VERSION)

    def test_qc_rejection_preserves_observations_and_skips_rejected_repair_paths(self):
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        self.manifest['qc_rejected_shots'] = {'1': ['long']}
        with patch.object(editor, '_editor_model', return_value='fixture'), \
             patch.object(editor, '_call', side_effect=AssertionError('API forbidden')), \
             patch.object(editor, '_review', side_effect=AssertionError('reidentification forbidden')):
            prepared = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        self.assertTrue(prepared['ok'], prepared)
        self.assertEqual(prepared['rows'][0]['parts'][0]['shot_id'], 'short')
        self.assertEqual(prepared['rows'][1], self.plan['rows'][1])
        self.assertEqual(prepared['reviews']['2'], self.plan['reviews']['2'])
        # Neither a cached narrow observation nor the empty-selection fallback
        # can spend a recovery attempt on the rejected shot.
        self.manifest['qc_rejected_shots'] = {'1': ['short', 'long']}
        self.plan['window_reviews'] = {'old': {**self.reviews[1], 'sentence_index': 1,
            'review_window_us': {'start': 0, 'end': 2_000_000}}}
        self.assertEqual(list(editor._short_complete_rows(self.manifest, self.analysis, self.plan, 1, None)), [])
        before = copy.deepcopy(self.plan['rows'])
        self.assertFalse(editor._retrieve_empty_selection(self.manifest, self.analysis, self.plan,
            ValueError('AI_EDITOR_NO_SELECTION:1'), None))
        self.assertEqual(self.plan['rows'], before)

    def test_no_short_window_is_structured_conflict_and_evidence_unchanged(self):
        self.plan['reviews']['1'] = self.reviews[:1]
        frozen = copy.deepcopy(self.plan)
        result = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_code'], 'PLAYBACK_POLICY_CONFLICT')
        self.assertEqual(result['resume_stage'], 'semantic_match')
        self.assertEqual(self.plan, frozen)

    def test_long_cached_window_gets_bounded_pixel_review_without_rewriting_original(self):
        self.plan['reviews']['1'] = self.reviews[:1]
        self.plan['coverage']['1'] = {"feasible": True, "evidence_found": True, "reason": "READY",
                                     "checked": 1, "total": 2, "exhausted": False}
        folder = self.root / 'ai_editor'
        folder.mkdir()
        editor._save(folder / 'plan.json', self.plan)
        original = copy.deepcopy(self.reviews[0])
        # A separate real review can confirm a short complete repetition. The
        # test injects that observation; it never edits the broad observation.
        reviewed = {**copy.deepcopy(original), 'placement_review': True, 'placement_verdict': 'suitable',
                    'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}],
                    'review_window_us': {'start': 0, 'end': 4_000_000}}
        with (patch.object(editor, '_editor_model', return_value='fixture'),
              patch.object(editor, '_call', side_effect=AssertionError('new editor call')),
              patch.object(editor, '_review_pool', side_effect=AssertionError('whole-scene search before placement')),
              patch.object(editor, '_review_placement_window', return_value=reviewed) as review):
            plan = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        self.assertTrue(plan['ok'], plan.get('issues'))
        review.assert_called_once()
        self.assertEqual(plan['reviews']['1'][0], original)
        self.assertTrue(plan['rows'][0]['parts'][0]['window_review_key'])
        self.assertEqual(plan['rows'][1]['parts'][0]['shot_id'], 'other')

    def test_ai_refill_uses_same_short_complete_selection(self):
        manifest = {**self.manifest, 'segments': self.manifest['segments'][:1]}
        with patch.object(editor, '_review_pool', return_value=(self.reviews[:2], {'feasible': True})), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')):
            result = editor.refill_indices(manifest, self.analysis,
                {'segments': [], 'pending_items': []}, [1], self.root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['segments'][0]['shot_id'], 'short')
        self.assertEqual(result['segments'][0]['video_speed'], 1)

    def test_refill_infeasible_evidence_reports_timing_not_missing_material(self):
        manifest = {**self.manifest, 'segments': self.manifest['segments'][:1]}
        with patch.object(editor, '_review_pool', return_value=(self.reviews[:1],
                {'feasible': False, 'reason': 'KNOWN_WINDOWS_INFEASIBLE'})):
            result = editor.refill_indices(manifest, self.analysis,
                {'segments': [], 'pending_items': []}, [1], self.root)
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_code'], 'PLAYBACK_POLICY_CONFLICT')

    def test_final_engine_solver_carries_reviewed_permission_and_caps_override(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = self.manifest
        clip = Clip('synthetic', 0, 2, source_end=6, video_duration=12,
            evidence_intervals=[{'start': 0, 'end': 5}], speed_range_override=[1, 20],
            playback_observation=process(0, 6_000_000))
        req = engine._timing_request(clip, 2_000_000)
        self.assertEqual((req.speed_min, req.speed_max), (1, 3))
        self.assertTrue(timing.solve_window(req).ok)
        clip.time_sensitive = True
        req = engine._timing_request(clip, 2_000_000)
        self.assertEqual((req.speed_min, req.speed_max), (1, 1))
        self.assertFalse(timing.solve_window(req).ok)

    def test_process_can_use_two_to_three_only_with_reviewed_boundaries(self):
        shot = editor._observed_shot(self.shots[0], {**self.reviews[0],
            'evidence_intervals_us': [{'start': 0, 'end': 5_000_000}],
            'playback_observation': process(0, 6_000_000)})
        solution = shot_analyzer.candidate_window(shot, audio_duration_us=2_000_000, manifest=self.manifest)
        self.assertTrue(solution.ok, solution)
        self.assertGreater(solution.speed, 2)
        self.assertLessEqual(solution.speed, 3)
        self.assertGreaterEqual(solution.source_end_us, 5_000_000)
        self.assertFalse(shot_analyzer.candidate_window(shot, audio_duration_us=2_000_000,
                                                       manifest=self.manifest, time_sensitive=True).ok)

    def test_explicit_task_cap_is_applied_during_candidate_and_engine_solve(self):
        shot = editor._observed_shot(self.shots[0], {**self.reviews[0],
            'evidence_intervals_us': [{'start': 0, 'end': 5_000_000}],
            'playback_observation': process(0, 6_000_000)})
        self.assertTrue(shot_analyzer.candidate_window(shot, audio_duration_us=2_000_000,
                                                       manifest=self.manifest).ok)
        self.manifest['max_absorb_demo_speed'] = 1.5
        self.assertFalse(shot_analyzer.candidate_window(shot, audio_duration_us=2_000_000,
                                                        manifest=self.manifest).ok)
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = self.manifest
        clip = Clip('synthetic', 0, 2, source_end=6, video_duration=12,
            evidence_intervals=[{'start': 0, 'end': 5}], speed_range_override=[1, 20],
            playback_observation=process(0, 6_000_000))
        request = engine._timing_request(clip, 2_000_000)
        self.assertEqual((request.speed_min, request.speed_max), (1, 1.5))
        self.assertFalse(timing.solve_window(request).ok)
        clip.time_sensitive = True
        self.assertEqual(engine._timing_request(clip, 2_000_000).speed_max, 1)
        self.manifest['max_absorb_demo_speed'] = 20
        clip.time_sensitive = False
        self.assertEqual(engine._timing_request(clip, 2_000_000).speed_max, 3)

    def test_task_cap_rechecks_saved_cut_before_either_writer(self):
        for backend in ('headless', 'legacy'):
            with self.subTest(backend=backend):
                engine = OrchestrationEngine.__new__(OrchestrationEngine)
                engine.m = {'draft_backend': backend, 'max_absorb_demo_speed': 1.5}
                clip = Clip('frozen.mp4', 0, 2, video_speed=2,
                            playback_observation=process(0, 6_000_000))
                with patch.object(headless_production, 'write_draft') as native, \
                        patch.object(engine, '_write_legacy_draft') as legacy:
                    result = engine.write_draft([clip], None)
                self.assertEqual(result['status'], 'TIMING_INFEASIBLE')
                self.assertEqual(result['conflicts'][0]['allowed'], [1, 1.5])
                native.assert_not_called()
                legacy.assert_not_called()

    def test_invalid_task_cap_is_rejected_and_default_remains_unchanged(self):
        self.assertIsNone(playback.task_absorb_speed_cap({}))
        for bad in ('unlimited', 0, -1, 21, float('nan'), float('inf')):
            with self.subTest(value=bad), self.assertRaisesRegex(ValueError, 'SCENE_SPEED_LIMIT_INVALID'):
                playback.task_absorb_speed_cap({'max_absorb_demo_speed': bad})
        self.assertEqual(playback.task_absorb_speed_cap({'max_absorb_demo_speed': '1.5'}), 1.5)

    def test_receipt_rechecks_task_cap_for_each_physical_part(self):
        self.manifest['segments'] = self.manifest['segments'][:1]
        self.plan['sentences'] = self.plan['sentences'][:1]
        self.plan['rows'] = [{'index': 1, 'parts': [
            {'shot_id': 'long', 'audio_duration_us': 1_000_000},
            {'shot_id': 'short', 'audio_duration_us': 1_000_000}]}]
        self.reviews[0].update(evidence_intervals_us=[{'start': 0, 'end': 2_000_000}],
                               playback_observation=process(0, 3_000_000))
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        item = result['segments'][0]
        self.assertTrue(contract.validate_segment_receipt(item, manifest=self.manifest)['ok'])
        capped = {**self.manifest, 'max_absorb_demo_speed': 1.5}
        check = contract.validate_segment_receipt(item, manifest=capped)
        self.assertFalse(check['ok'])
        self.assertIn('PLAYBACK_SPEED_CONFLICT', str(check))

    def test_post_draft_qc_checks_actual_speed_and_bound_task_cap(self):
        self.manifest.update(max_absorb_demo_speed=1.5, segments=self.manifest['segments'][:1])
        self.plan['sentences'] = self.plan['sentences'][:1]
        self.plan['rows'] = [{'index': 1, 'parts': [{'shot_id': 'long', 'audio_duration_us': 2_000_000}]}]
        self.reviews[0].update(evidence_intervals_us=[{'start': 0, 'end': 2_950_000}],
                               playback_observation=process(0, 6_000_000))
        item = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)['segments'][0]
        self.assertEqual(item['ai_selection']['task_absorb_speed_cap'], 1.5)
        track_segment = {'material_id': 'video', 'speed': item['video_speed'], 'extra_material_refs': ['speed'],
            'source_timerange': {'start': round(item['source_start'] * 1e6), 'duration': round(item['duration'] * 1e6)},
            'target_timerange': {'start': 0, 'duration': 2_000_000}}
        info = {'materials': {'videos': [{'id': 'video', 'path': item['video']}],
                              'speeds': [{'id': 'speed', 'type': 'speed', 'mode': 0, 'speed': item['video_speed']}]},
                'tracks': [{'name': 'Video_BRoll', 'type': 'video', 'segments': [track_segment]}]}
        claim = {'index': 1, 'ai_segment': item, 'product': self.manifest['product'],
                 'max_absorb_demo_speed': 1.5}
        def validate(document, claim_data=claim):
            rows, issues = draft_visual_qc._timeline_items(document, self.root)
            self.assertEqual(issues, [])
            return ai_editor_qc.validate_cut(claim_data, rows)
        self.assertEqual(validate(info), [])
        changed = copy.deepcopy(info)
        changed['tracks'][0]['segments'][0]['source_timerange']['duration'] += 40_000
        self.assertIn('AI_QC_FINAL_PLAYBACK_POLICY_CONFLICT', validate(changed))
        changed = copy.deepcopy(info)
        changed['tracks'][0]['segments'][0]['speed'] = 2.0
        self.assertIn('AI_QC_FINAL_PLAYBACK_POLICY_CONFLICT', validate(changed))
        changed = copy.deepcopy(info)
        changed['materials']['speeds'][0]['speed'] = 2.0
        self.assertIn('AI_QC_FINAL_SPEED_MATERIAL_CHANGED', validate(changed))
        changed['materials']['speeds'][0].update(speed=item['video_speed'], curve_speed={'points': [1, 2]})
        self.assertIn('AI_QC_FINAL_SPEED_MATERIAL_CHANGED', validate(changed))
        changed = copy.deepcopy(info)
        changed['materials']['speeds'] = []
        self.assertIn('AI_QC_FINAL_SPEED_MATERIAL_MISSING', validate(changed))
        changed = copy.deepcopy(info)
        changed['materials']['speeds'].insert(0, {'id': 'speed', 'type': 'speed', 'mode': 0, 'speed': 2.0})
        self.assertIn('AI_QC_FINAL_SPEED_MATERIAL_MISSING', validate(changed))
        changed = copy.deepcopy(info)
        changed['materials']['speeds'][0]['mode'] = 1
        self.assertIn('AI_QC_FINAL_SPEED_MATERIAL_CHANGED', validate(changed))
        changed['materials']['speeds'][0].pop('mode')
        self.assertEqual(validate(changed), [])  # Supported by existing headless export contract.
        no_cap = {k: v for k, v in claim.items() if k != 'max_absorb_demo_speed'}
        self.assertIn('AI_SELECTION_TASK_SPEED_LIMIT_CHANGED', validate(info, no_cap))

    def test_unknown_stages_and_old_overrides_do_not_authorize_acceleration(self):
        for mode in ('ai_editor', 'legacy', 'rule_then_ai'):
            self.assertEqual(shot_analyzer._fit_speed_range(
                {'selection_mode': mode, 'visual_role': 'product_display', 'speed_range_override': [.85, 20]},
                manifest=self.manifest, time_sensitive=False), (1, 1))
        self.assertEqual(timing.effective_speed_range('direct_evidence', time_sensitive=True,
            override=[1, 20], playback_observation=process()), (1, 1))

    def test_solver_does_not_accept_legacy_twenty_override(self):
        solution = timing.solve_window(timing.WindowRequest(source_in_us=0, source_out_us=20_000_000,
            audio_duration_us=1_000_000, tail_pad_us=0, head_guard_us=0, tail_guard_us=0,
            evidence_start_us=0, evidence_end_us=10_000_000, speed_min=1, speed_max=20))
        self.assertFalse(solution.ok)
        self.assertEqual(solution.detail['speed_max'], 3)

    def test_old_receipt_at_realtime_remains_usable_without_changing_visual_identity(self):
        self.plan['rows'][0]['parts'][0]['shot_id'] = 'short'
        item = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})['segments'][0]
        item['speed_range_override'] = [.85, 20]
        item['ai_selection']['speed_range_override'] = [.85, 20]
        item['ai_selection'].pop('playback_policy_version')
        self.assertTrue(contract.validate_segment_receipt(item)['ok'])

    def test_actual_duration_cannot_hide_high_speed_with_a_forged_number(self):
        issues = playback.conflicts(start_us=0, end_us=10_000_000, target_us=1_000_000,
                                    speed=1, observation=process())
        self.assertEqual(issues[0]['actual_speed'], 10)

    def test_process_and_protected_result_are_checked_per_physical_part(self):
        self.manifest['segments'] = self.manifest['segments'][:1]
        self.plan['sentences'] = self.plan['sentences'][:1]
        self.plan['rows'] = [{'index': 1, 'parts': [
            {'shot_id': 'long', 'audio_duration_us': 1_000_000},
            {'shot_id': 'short', 'audio_duration_us': 1_000_000}]}]
        self.reviews[0].update(evidence_intervals_us=[{'start': 0, 'end': 2_000_000}],
                               playback_observation=process(0, 3_000_000))
        self.reviews[1]['time_sensitive'] = True
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        self.assertTrue(result['ok'])
        parts = result['segments'][0]['span_parts']
        self.assertGreater(parts[0]['video_speed'], 1)
        self.assertLessEqual(parts[0]['video_speed'], 3)
        self.assertEqual(parts[1]['video_speed'], 1)
        self.assertTrue(contract.validate_segment_receipt(result['segments'][0])['ok'])

    def test_nonfinite_playback_is_a_structured_writer_block(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = {}
        for speed in (float('nan'), float('inf'), -1):
            result = engine.write_draft([Clip('bad', 0, 1, video_speed=speed)], None)
            self.assertEqual(result['status'], 'TIMING_INFEASIBLE')

    def test_process_permission_cannot_expand_outside_reviewed_window(self):
        self.assertTrue(playback.conflicts(start_us=0, end_us=4_000_000,
            target_us=2_000_000, speed=2, observation=process(1_000_000, 3_000_000)))

    def test_real_failure_windows_block_both_writers_before_any_side_effect(self):
        fixture = json.loads((Path(__file__).parent / 'fixtures/production_speed_failures.json').read_text())
        for case in fixture['cases']:
            for backend in ('headless', 'legacy'):
                with self.subTest(case=case['case'], backend=backend):
                    engine = OrchestrationEngine.__new__(OrchestrationEngine)
                    engine.m = {'draft_backend': backend, 'delivery_mode': 'preview'}
                    clip = Clip('frozen.mp4', case['source_start_us'] / 1e6, case['target_us'] / 1e6,
                        video_speed=case['video_speed'], time_sensitive=case['time_sensitive'],
                        solved_window={'source_end': case['source_end_us'] / 1e6}, raw_index=case['sentence_index'] - 1)
                    with patch.object(headless_production, 'write_draft') as native, \
                            patch.object(engine, '_write_legacy_draft') as legacy:
                        result = engine.write_draft([clip], None)
                    self.assertEqual(result['status'], 'TIMING_INFEASIBLE')
                    self.assertEqual(result['conflicts'][0]['index'], case['sentence_index'])
                    native.assert_not_called()
                    legacy.assert_not_called()

    def test_rejected_task_does_not_poison_following_valid_write(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = {}
        with patch.object(headless_production, 'write_draft', return_value={'status': 'SUCCESS'}) as native:
            self.assertEqual(engine.write_draft([Clip('bad', 0, 1, video_speed=10)], None)['status'], 'TIMING_INFEASIBLE')
            self.assertEqual(engine.write_draft([Clip('good', 0, 1)], None)['status'], 'SUCCESS')
            native.assert_called_once()


if __name__ == '__main__':
    unittest.main()
