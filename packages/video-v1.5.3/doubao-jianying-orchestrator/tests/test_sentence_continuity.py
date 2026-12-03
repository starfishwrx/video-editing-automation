"""Frozen joint pixel observations; no service, installed runtime, or real draft writes."""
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
from orchestrator.domain.clips import Clip
from orchestrator.policy import continuity
from orchestrator.quality import continuity as qc
from orchestrator.quality import ai_editor_qc
from orchestrator.selection import ai_editor as editor, sentence_continuity as sharing, timing_contract as timing
from orchestrator.selection.ai_editor_recovery import WindowFailure
import test_production_playback as baseline
process = baseline.process


class TissuePressGateTests(unittest.TestCase):
    def row(self, claim, observed, reason="手掌按压证明不黏"):
        return {"claim": claim, "match_level": "DIRECT", "visual_ok": True,
                "observed": observed, "reason": reason}

    def test_palm_or_hand_leaving_cannot_pass_a_rewet_claim(self):
        sticky = self.row("上班族和学生党久坐也不会觉得黏腻",
                          "用手掌按压已经吸满蓝色液体的巾体，抬起手后手掌干净")
        gated = ai_editor_qc.apply_tissue_press_gate(dict(sticky), category="weipin")
        self.assertEqual(gated["match_level"], "INSUFFICIENT_EVIDENCE")
        self.assertFalse(gated["visual_ok"])
        self.assertTrue(gated["tissue_press_required"])
        self.assertIn("纸巾", gated["reason"])
        rewet = self.row("海量瞬吸也不反渗", "倒完，表面没有外溢和反渗", "表面没有外溢")
        self.assertEqual(ai_editor_qc.apply_tissue_press_gate(rewet, category="weipin")["match_level"],
                         "INSUFFICIENT_EVIDENCE")
        kept = self.row("上班族和学生党久坐也不会觉得黏腻", "纸巾按压后举起，纸巾无明显湿痕", "纸巾验证不反渗")
        self.assertEqual(ai_editor_qc.apply_tissue_press_gate(kept, category="weipin")["match_level"], "DIRECT")
        self.assertEqual(ai_editor_qc.apply_tissue_press_gate(dict(sticky), category="zhipin")["match_level"], "DIRECT")
        absorb = self.row("高分子吸水因子", "倒入蓝色液体并锁在中央", "液体锁在中央")
        self.assertEqual(ai_editor_qc.apply_tissue_press_gate(absorb, category="weipin")["match_level"], "DIRECT")
        soft = self.row("棉柔面层软乎乎", "手掌抚摸白色面层", "面层柔软")
        self.assertEqual(ai_editor_qc.apply_tissue_press_gate(soft, category="weipin")["match_level"], "DIRECT")


    def test_mentions_negation_and_hypothetical_tissue_do_not_pass(self):
        rejected = (
            "未见纸巾，只有手掌按压后抬起",
            "纸巾放在旁边，手掌按压后抬起",
            "纸巾按压巾体，未见提起",
            "纸巾按压巾体，提起未见",
            "未使用纸巾按压后提起",
            "没有纸巾按压后举起的画面",
            "纸巾可能按压后举起",
            "如果纸巾按压后提起即可验证",
            "纸巾按压后抬起手掌",
            "纸巾按压后，手掌抬起",
            "纸巾按压巾体后手掌抬起，纸巾仍留在巾体上",
            "并非纸巾按压后提起，而是手掌按压后抬起",
            "纸巾按压后提起的过程不可见",
            "看不到纸巾按压后提起的画面",
            "不是纸巾按压后提起，而是手掌接触后离开",
            "纸巾按压后，手掌缓缓抬起，纸巾仍在原处",
            "A tissue is beside the pad while a bare hand presses the pad and lifts away.",
            "纸巾按压巾体",
            "纸巾提起后展示",
        )
        for observed in rejected:
            for level in ("DIRECT", "ACCEPTABLE_DEGRADED"):
                with self.subTest(observed=observed, level=level):
                    row = self.row("吸收后不反渗", observed,
                                   "纸巾按压巾体后提起，纸巾无明显湿痕")
                    row["match_level"] = level
                    gated = ai_editor_qc.apply_tissue_press_gate(row, category="weipin")
                    self.assertEqual(gated["match_level"], "INSUFFICIENT_EVIDENCE")
                    self.assertFalse(gated["visual_ok"])
                    self.assertEqual(row["match_level"], level)

    def test_observed_tissue_contact_and_lift_pass_without_using_reason(self):
        for observed in ("纸巾按压巾体并提起，纸巾无明显湿痕",
                         "纸巾接触巾体后举起，展示干燥纸面",
                         "纸巾按压后提起，未见湿痕",
                         "纸巾按压后提起，没有蓝色液体",
                         "纸巾按压后提起，纸巾未被染湿",
                         "纸巾按压后提起，表面没有变湿",
                         "纸巾由手拿着按压巾体后提起，纸面干燥"):
            with self.subTest(observed=observed):
                row = self.row("吸收后不反渗", observed, "需要纸巾验证")
                self.assertIs(ai_editor_qc.apply_tissue_press_gate(row, category="weipin"), row)


class SentenceContinuityTests(unittest.TestCase):
    def setUp(self):
        baseline.ProductionPlaybackTests.setUp(self)
        self.analysis = {'shots': self.shots[:1]}
        self.shot = self.shots[0]
        self.original_review = {**self.reviews[0], 'evidence_intervals_us': [{'start': 0, 'end': 4_000_000}]}
        self.plan['reviews'] = {str(i): [copy.deepcopy(self.original_review)] for i in (1, 2)}
        for sentence, row in zip(self.plan['sentences'], self.plan['rows']):
            sentence['candidate_ids'] = ['long']
            row['parts'][0]['shot_id'] = 'long'
        self.identity()

    def identity(self):
        self.plan['identity'].update(manifest_sha256=contract.digest(self.manifest),
                                     analysis_sha256=contract.digest(self.analysis))
        self.plan['resume_identity'] = {**self.plan['identity'], 'editorial_prompt_sha256': contract.digest(contract.policy_prompt(self.manifest))}

    def test_qc_rejected_member_cannot_trigger_joint_review(self):
        self.assertTrue(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)))
        self.manifest['qc_rejected_shots'] = {'1': ['long']}
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])
        self.manifest['qc_rejected_shots'] = {'3': ['long']}
        self.assertTrue(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)))

    def test_frozen_neighbor_does_not_spend_joint_review_budget(self):
        self.assertTrue(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)))
        self.plan['_frozen_segments'] = {2: {'fixture': 'keep unchanged'}}
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])

    def test_joint_review_never_proposes_evidence_past_physical_end(self):
        self.shot['source_end'] = 4.167
        self.shot['material_duration_us'] = 4_166_667
        for reviews in self.plan['reviews'].values():
            reviews[0]['evidence_intervals_us'] = [{'start': 0, 'end': 4_167_000}]
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])

    def unseen_neighbour_anchor(self):
        self.plan['reviews']['1'] = []
        self.plan['reviews']['2'][0]['evidence_intervals_us'] = [{'start': 0, 'end': 8_000_000}]
        self.plan['window_reviews'] = {'compact': {**copy.deepcopy(self.original_review),
            'sentence_index': 2, 'review_window_us': {'start': 3_000_000, 'end': 5_500_000},
            'evidence_intervals_us': [{'start': 3_000_000, 'end': 5_300_000}]}}

    def test_compact_anchor_retrieves_unseen_neighbour_but_requires_joint_pixels(self):
        self.unseen_neighbour_anchor()
        before = copy.deepcopy(self.plan['reviews'])
        context = next(sharing.proposals(self.manifest, self.analysis, self.plan, 2, None))
        self.assertEqual([m['index'] for m in context['members']], [1, 2])
        self.assertEqual(context['window_us']['end'] - context['window_us']['start'], 4_000_000)
        with self.assertRaises(ValueError):
            editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        group = self.group(context)
        sharing.install(self.plan, contract.digest(context)[:24], group)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)
        self.assertTrue(result['ok'])
        self.assertTrue(all(row['video_speed'] == 1 for row in result['segments']))
        self.assertEqual(self.plan['reviews'], before)
        self.assertEqual(list(editor._short_complete_rows(self.manifest, self.analysis, self.plan, 1, None)), [])

    def test_unseen_neighbour_fallback_rejects_negative_history_qc_and_stale_anchor(self):
        self.unseen_neighbour_anchor()
        original = copy.deepcopy(self.plan)
        for verdict in ('mismatch', 'uncertain'):
            with self.subTest(verdict=verdict):
                self.plan = copy.deepcopy(original)
                self.plan['window_reviews']['negative'] = {**self.original_review,
                    'sentence_index': 1, 'verdict': verdict}
                self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 2, None)), [])
        self.plan = copy.deepcopy(original)
        self.manifest['qc_rejected_shots'] = {'1': ['long']}
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 2, None)), [])
        self.manifest.pop('qc_rejected_shots')
        self.plan['window_reviews']['compact']['source_identity'] = {'path': 'changed'}
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 2, None)), [])

    def test_unseen_neighbour_joint_uncertainty_does_not_install_partial_permission(self):
        self.unseen_neighbour_anchor()
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(sharing, 'review_group', side_effect=ValueError('CONTINUITY_REVIEW_UNCERTAIN')):
            self.assertFalse(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(2, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None))
        self.assertEqual(self.plan['rows'], before)
        self.assertFalse(self.plan.get('continuity_reviews'))

    def outside_duplicates(self, hidden_group_conflict=False):
        self.plan['ok'] = False
        self.analysis['shots'].append(self.shots[2])
        for index in (3, 4):
            text = 'outside ' + str(index)
            self.manifest['segments'].append({'text': text, 'audio_duration_us': 2_000_000})
            self.plan['sentences'].append({'index': index, 'text': text, 'kind': 'selling_point',
                'selling_points': [{'id': 'p1', 'text': text}], 'candidate_ids': ['other']})
            self.plan['rows'].append({'index': index, 'parts': [{'shot_id': 'other', 'audio_duration_us': 2_000_000}]})
            self.plan['reviews'][str(index)] = [copy.deepcopy(self.reviews[2])]
        if hidden_group_conflict:
            text = 'hidden repeat'
            self.manifest['segments'].append({'text': text, 'audio_duration_us': 2_000_000})
            self.plan['sentences'].append({'index': 5, 'text': text, 'kind': 'selling_point',
                'selling_points': [{'id': 'p1', 'text': text}], 'candidate_ids': ['long']})
            self.plan['rows'].append({'index': 5, 'parts': [{'shot_id': 'long', 'audio_duration_us': 2_000_000}]})
            self.plan['reviews']['5'] = [{**self.original_review,
                'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}]}]
        self.identity()

    def test_validated_group_can_wait_for_entirely_external_duplicates(self):
        self.outside_duplicates()
        outside = copy.deepcopy(self.plan['rows'][2:])
        with patch.object(sharing, 'review_group', side_effect=lambda m, context, s, d:self.group(context)):
            self.assertTrue(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(1, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None))
        self.assertFalse(self.plan['ok'])
        self.assertEqual(self.plan['rows'][2:], outside)
        with self.assertRaisesRegex(ValueError, 'REPEATED_SOURCE_WINDOW:3:4'):
            editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)

    def test_external_first_error_cannot_hide_later_conflict_touching_group(self):
        self.outside_duplicates(hidden_group_conflict=True)
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(sharing, 'review_group', side_effect=lambda m, context, s, d:self.group(context)):
            self.assertFalse(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(1, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None))
        self.assertEqual(self.plan['rows'], before)
        self.assertFalse(self.plan['ok'])

    def test_group_survives_external_single_shot_speed_failure_but_is_not_certified(self):
        self.outside_duplicates()
        original_check = contract.validate_segment_receipt
        def fail_outside(segment, *, index, manifest):
            if index == 3:
                return {'ok': False, 'reasons': ['PLAYBACK_SPEED_CONFLICT']}
            return original_check(segment, index=index, manifest=manifest)
        with patch.object(contract, 'validate_segment_receipt', side_effect=fail_outside), \
             patch.object(sharing, 'review_group', side_effect=lambda m, context, s, d:self.group(context)):
            self.assertTrue(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(1, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None))
            self.assertFalse(self.plan['ok'])
            self.assertEqual(self.plan['rows'][0]['continuity_key'], self.plan['rows'][1]['continuity_key'])
            with self.assertRaises(WindowFailure) as caught:
                editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)
            self.assertEqual(caught.exception.index, 3)
            self.assertEqual(caught.exception.reason, 'PLAYBACK_SPEED_CONFLICT')

    def test_group_member_speed_failure_still_rejects_group(self):
        original_check = contract.validate_segment_receipt
        def fail_member(segment, *, index, manifest):
            if index == 2:
                return {'ok': False, 'reasons': ['PLAYBACK_SPEED_CONFLICT']}
            return original_check(segment, index=index, manifest=manifest)
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(contract, 'validate_segment_receipt', side_effect=fail_member), \
             patch.object(sharing, 'review_group', side_effect=lambda m, context, s, d:self.group(context)):
            self.assertFalse(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(1, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None))
        self.assertEqual(self.plan['rows'], before)

    def test_focused_edit_dissolves_entire_group_and_requires_reselection(self):
        self.install()
        original_observations = copy.deepcopy(self.plan['continuity_reviews'])
        new_row = {'index': 1, 'parts': [{'shot_id': 'long', 'audio_duration_us': 2_000_000}]}
        editor._replace_focused_row(self.plan, 1, new_row)
        self.assertEqual(self.plan['rows'][0], new_row)
        self.assertEqual(self.plan['rows'][1]['parts'], [])
        self.assertNotIn('continuity_key', self.plan['rows'][1])
        self.assertEqual(self.plan['continuity_reviews'], original_observations)
        self.assertEqual(sharing.validate_plan(self.manifest, self.analysis, self.plan, None), {})

    def test_focused_edit_refuses_already_orphaned_group(self):
        self.install()
        self.plan['rows'][1].pop('continuity_key')
        before = copy.deepcopy(self.plan['rows'])
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_INPUT_CHANGED'):
            editor._replace_focused_row(self.plan, 1, {'index': 1, 'parts': []})
        self.assertEqual(self.plan['rows'], before)

    def test_resume_deselects_only_orphaned_group_members(self):
        self.install()
        self.plan['rows'][0] = {'index': 1, 'parts': [{'shot_id': 'other', 'audio_duration_us': 2_000_000}]}
        revised = copy.deepcopy(self.plan['rows'][0])
        editor._clear_incomplete_groups(self.plan)
        self.assertEqual(self.plan['rows'][0], revised)
        self.assertEqual(self.plan['rows'][1]['parts'], [])
        self.assertNotIn('continuity_key', self.plan['rows'][1])
        self.assertEqual(sharing.validate_plan(self.manifest, self.analysis, self.plan, None), {})

    def test_resume_restores_reviewed_group_split_by_failed_partial_edit(self):
        self.install()
        grouped = copy.deepcopy(self.plan['rows'])
        self.plan['rows'][0] = {'index': 1, 'parts': [{'shot_id': 'other', 'audio_duration_us': 2_000_000}]}
        previous = {'issues': [{'message': 'CONTINUITY_INPUT_CHANGED'}]}
        editor._restore_interrupted_groups(self.manifest, self.analysis, self.plan, previous, None)
        self.assertEqual(self.plan['rows'], grouped)
        self.assertEqual(len(sharing.validate_plan(self.manifest, self.analysis, self.plan, None)), 1)
        self.assertFalse(self.plan.get('ok', False))

    def test_resume_never_restores_qc_rejected_group(self):
        self.install()
        self.plan['rows'][0] = {'index': 1, 'parts': []}
        self.manifest['qc_rejected_shots'] = {'1': ['long']}
        editor._restore_interrupted_groups(self.manifest, self.analysis, self.plan,
                                          {'issues': [{'message': 'CONTINUITY_INPUT_CHANGED'}]}, None)
        editor._clear_incomplete_groups(self.plan)
        self.assertEqual([r['parts'] for r in self.plan['rows']], [[], []])

    def test_legacy_analysis_identity_migration_keeps_valid_continuous_group(self):
        self.install()
        self.analysis['vision_analysis'] = {'model': 'fixture', 'cache_wait_s': .1,
                                            'cache_path': 'original/material_vision.json'}
        self.identity()
        old_plan, old_analysis = copy.deepcopy(self.plan), copy.deepcopy(self.analysis)
        previous_digest = editor._analysis_digest(old_analysis, legacy_cache_path=True)
        for key in ('identity', 'resume_identity'):
            old_plan[key]['analysis_sha256'] = previous_digest
        folder = self.root / 'ai_editor'
        folder.mkdir()
        editor._save(folder / 'plan.json', old_plan)
        editor.snapshot_previous_analysis(old_analysis, self.root)
        current = copy.deepcopy(old_analysis)
        current['vision_analysis'].update(cache_wait_s=.2, cache_path='isolated/material_vision.json')
        identity = {**old_plan['resume_identity'], 'analysis_sha256': editor._analysis_digest(current)}
        self.assertTrue(editor._duration_resume_safe(old_plan, identity, current, folder))
        bad = copy.deepcopy(old_plan)
        key = bad['rows'][0]['continuity_key']
        bad['continuity_reviews'][key]['input']['window_us']['end'] = 12_000_001
        self.assertFalse(editor._duration_resume_safe(bad, identity, current, folder))
        with patch.object(editor, '_editor_model', return_value='fixture'), \
             patch.object(editor, '_inventory', side_effect=AssertionError('inventory rerun')), \
             patch.object(editor, '_call', side_effect=AssertionError('model call')), \
             patch.object(editor, '_review', side_effect=AssertionError('pixel review')):
            result = editor.prepare(self.manifest, current, self.root)
        resumed = result['ai_editor_plan']
        self.assertTrue(resumed['ok'], resumed.get('issues'))
        self.assertEqual(resumed['rows'], old_plan['rows'])
        self.assertEqual(resumed['continuity_reviews'], old_plan['continuity_reviews'])
        self.assertEqual(resumed['duration_migration']['kind'], 'analysis_identity')

    def group(self, context=None):
        context = context or next(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None))
        observations = [{'index': m['index'], 'verdict': 'matched', 'same_product': True,
            'basis': 'editorial_fit', 'phase': 'process' if n == 0 else 'completion and result',
            'observation': 'Observed assigned continuous phase', 'reason': 'This stage matches this sentence',
            'supported_point_ids': ['p1'], 'time_sensitive': False, 'scene_ids': [],
            'evidence_intervals_us': [{'start': m['start_us'], 'end': m['end_us']}]}
            for n, m in enumerate(context['members'])]
        return {'schema': continuity.SCHEMA, 'input': context, 'review': {
            'verdict': 'matched', 'same_product': True, 'same_demonstration': True,
            'same_selling_point': True, 'semantic_continuity': True, 'complete_action': True,
            'result_preserved': True, 'shared_point': 'Same specific benefit',
            'product_observation': 'Same observed package and pad',
            'demonstration_observation': 'Continuous setup, sample and liquid',
            'observation': 'Complete action and readable result', 'reason': 'Continuous stages fit the narration',
            'confidence': .9, 'complete_intervals_us': [copy.deepcopy(context['window_us'])],
            'members': observations}}

    def test_new_paper_group_requires_the_claim_in_its_own_member_frames(self):
        self.manifest["category"] = "zhipin"
        self.plan["sentences"][1]["selling_points"] = [{"id": "p1", "text": "100%原生木浆"}]
        group = self.group()
        self.assertIs(group["input"]["paper_point_checks"], True)
        member = group["input"]["members"][1]
        before, inside = member["start_us"] - 50000, member["start_us"] + 50000
        group["frame_times_us"] = [before, inside]
        observed = group["review"]["members"][1]
        observed["basis"] = "readable_label"
        fact = {"id": "p1", "kind": "readable_label", "object_matches": True, "result_seen": True,
                "result_observed": "包装清楚标出原料", "label_text": "100%原生木浆", "action_us": inside, "result_us": inside}
        for candidate in ([], [{**fact, "label_text": "云感柔肤"}], [{**fact, "action_us": before, "result_us": before}]):
            observed["claim_checks"] = candidate
            with self.subTest(facts=candidate), self.assertRaisesRegex(ValueError, "MEMBER_PAPER_EVIDENCE_REQUIRED"):
                continuity.validate(group)
        observed["claim_checks"] = [fact]
        with self.assertRaisesRegex(ValueError, "MEMBER_PAPER_EVIDENCE_REQUIRED"):
            continuity.validate(group)
        group["frame_clock"] = "decoded_source_pts"
        self.assertIs(continuity.validate(group), group)
        member["selling_points"][0]["text"] = "到手20包"
        observed["basis"] = "visible_result"
        observed["claim_checks"] = [{**fact, "kind": "counted_items", "count": 20, "unit": "包",
                                     "result_observed": "只看到几包，其余被挡住，无法数清总数"}]
        with self.assertRaisesRegex(ValueError, "MEMBER_PAPER_EVIDENCE_REQUIRED"):
            continuity.validate(group)

    def install(self):
        group = self.group()
        sharing.install(self.plan, contract.digest(group['input'])[:24], group)
        return editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None, verify_sources=True)

    def test_presentation_landing_is_protected_across_sentence_boundary(self):
        from test_presentation_windows import phase
        observed = phase(start_us=0, reveal_us=1_000_000, readable_end_us=3_000_000, end_us=4_500_000)
        self.plan['reviews']['1'][0]['presentation_observation'] = observed
        group = self.group()
        self.assertEqual(group['input']['presentation_observations'], [observed])
        key = contract.digest(group['input'])[:24]
        sharing.install(self.plan, key, group)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        self.assertTrue(result['ok'])
        self.assertLess(result['segments'][0]['source_end'], observed['readable_end_us'] / 1e6)
        for row in result['segments']:
            self.assertTrue(contract.validate_segment_receipt(row, index=row['ai_selection']['index'], manifest=self.manifest)['ok'])

    def presentation_bridge(self):
        from test_presentation_windows import phase
        observed = phase(start_us=0, reveal_us=1_000_000, readable_end_us=3_000_000, end_us=4_500_000)
        self.plan['reviews']['1'][0]['presentation_observation'] = observed
        self.plan['sentences'][1].update(kind='product_intro', selling_points=[])
        self.plan['display_reviews'] = [copy.deepcopy(self.plan['reviews']['2'][0])]
        self.plan['display_reviews'][0]['supported_point_ids'] = []
        self.plan['reviews'].pop('2')
        context = next(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None))
        group = self.group(context)
        group['review']['same_presentation'] = True
        group['review']['members'][1]['supported_point_ids'] = []
        return group

    def test_presentation_action_can_span_claim_and_general_bridge(self):
        group = self.presentation_bridge()
        self.assertEqual(group['input']['purpose'], 'product_presentation')
        continuity.validate(group)
        sharing.install(self.plan, contract.digest(group['input'])[:24], group)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        self.assertTrue(result['ok'])
        self.assertEqual(result['segments'][0]['source_end'], result['segments'][1]['source_start'])
        self.assertTrue(all(p['video_speed'] == 1 for p in result['segments']))

    def test_presentation_group_passes_standalone_scheduled_worker_gate(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        import batch_worker as worker
        from tools.acceptance import evaluation
        group = self.presentation_bridge()
        sharing.install(self.plan, contract.digest(group['input'])[:24], group)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        for row in result['segments']:
            self.assertTrue(evaluation.ai_editor_contract.validate_segment_receipt(
                row, index=row['ai_selection']['index'], verify_source=True,
                manifest=self.manifest)['ok'])
        (self.root / 'shot_candidates.json').write_text(json.dumps(self.analysis), encoding='utf-8')
        (self.root / 'shot_match_report.json').write_text(json.dumps(result), encoding='utf-8')
        self.assertEqual(worker.validate_visual_match(self.root),
                         (True, 'ai_visual_match_valid_independent_qc_required'))

    def test_presentation_bridge_cannot_bypass_tissue_press_evidence_gate(self):
        group = self.presentation_bridge()
        group['input']['category']='weipin'
        member=group['input']['members'][0]
        member['text']='纸巾按压后还是干干爽爽没有反渗'
        member['selling_points'][0]['text']=member['text']
        group['review']['observation']='手掌按压巾体后提起'
        group['review']['demonstration_observation']='裸手手指接触巾体'
        group['review']['members'][0]['observation']='手掌接触后提起，表面无水迹'
        with self.assertRaisesRegex(ValueError,'CONTINUITY_TISSUE_PRESS_REQUIRED'):
            continuity.validate(group)
        group['review']['members'][0]['observation']='白色纸巾按在巾体上接触后被提起，纸面无水迹'
        continuity.validate(group)

    def test_presentation_bridge_requires_phase_joint_pixels_and_every_claim(self):
        group = self.presentation_bridge()
        for change in ('phase', 'joint', 'sensitive', 'invented', 'missing_claim'):
            with self.subTest(change=change):
                invalid = copy.deepcopy(group)
                if change == 'phase': invalid['input'].pop('presentation_observations')
                if change == 'joint': invalid['review'].pop('same_presentation')
                if change == 'sensitive': invalid['review']['members'][0]['time_sensitive'] = True
                if change == 'invented': invalid['review']['members'][1]['supported_point_ids'] = ['p1']
                if change == 'missing_claim': invalid['review']['members'][0]['supported_point_ids'] = []
                with self.assertRaises(ValueError): continuity.validate(invalid)
        self.plan['reviews']['1'][0].pop('presentation_observation')
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])

    def test_default_editor_tries_joint_action_before_static_replacement_once(self):
        group = self.presentation_bridge()
        with patch.object(sharing, 'review_group', return_value=group) as review:
            editor._prefer_presentation_groups(self.manifest, self.analysis, self.plan, self.root, None)
            editor._prefer_presentation_groups(self.manifest, self.analysis, self.plan, self.root, None)
        self.assertEqual(review.call_count, 1)
        self.assertTrue(all(row.get('continuity_key') for row in self.plan['rows']))

    def test_default_editor_searches_rejected_presentation_groups_once_per_sentence(self):
        self.presentation_bridge()
        self.analysis['shots'].append({**self.shot, 'shot_id': 'alternate'})
        self.plan['reviews']['1'].append({**self.plan['reviews']['1'][0], 'shot_id': 'alternate'})
        before = copy.deepcopy(self.plan['rows'])
        with (patch.object(sharing, 'proposals', wraps=sharing.proposals) as proposals,
              patch.object(sharing, 'review_group', side_effect=ValueError('CONTINUITY_REVIEW_UNCERTAIN')) as review):
            editor._prefer_presentation_groups(self.manifest, self.analysis, self.plan, self.root, None)

        proposals.assert_called_once_with(self.manifest, self.analysis, self.plan, 1, None, prefer_forward=True)
        self.assertEqual(review.call_count, 2)
        self.assertEqual(self.plan['rows'], before)

    def test_presentation_joint_review_budget_survives_recovery(self):
        self.presentation_bridge()
        self.plan['continuity_attempts'] = {str(i): {'index': 99, 'presentation': True, 'status': 'rejected'}
                                             for i in range(6)}
        before = copy.deepcopy(self.plan['rows'])
        with patch.object(sharing, 'review_group') as review:
            self.assertFalse(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                WindowFailure(1, 'long', 'EVIDENCE_SPAN_TOO_LONG'), None, presentation_only=True))
        review.assert_not_called()
        self.assertEqual(self.plan['rows'], before)

    def test_default_groups_reserve_source_before_reviewing_later_sentences(self):
        group = self.presentation_bridge()
        key = contract.digest(group['input'])[:24]
        sharing.install(self.plan, key, group)
        for i in (3, 4):
            self.manifest['segments'].append(copy.deepcopy(self.manifest['segments'][0]))
            self.plan['sentences'].append({**copy.deepcopy(self.plan['sentences'][0]), 'index': i})
            self.plan['rows'].append(dict(index=i, parts=[]))
            self.plan['reviews'][str(i)] = [copy.deepcopy(self.plan['reviews']['1'][0])]
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 3, None)), [])
        for row in self.plan['rows'][:2]: row.pop('continuity_key')
        self.assertTrue(list(sharing.proposals(self.manifest, self.analysis, self.plan, 3, None)))

    def test_recovery_reselects_later_overlapping_group_and_keeps_observations(self):
        group = self.presentation_bridge()
        key = contract.digest(group['input'])[:24]
        sharing.install(self.plan, key, group)
        later = copy.deepcopy(group)
        for m in later['input']['members']: m['index'] += 2
        self.plan['continuity_reviews']['later'] = later
        self.plan['rows'] += [dict(index=i, continuity_key='later', parts=[{'shot_id': 'long'}]) for i in (3, 4)]
        before = copy.deepcopy(self.plan['rows'][:2])
        sharing.clear_conflicting_presentations(self.manifest, self.plan)
        self.assertEqual(self.plan['rows'][:2], before)
        self.assertTrue(all(r['parts'] == [] and 'continuity_key' not in r for r in self.plan['rows'][2:]))
        self.assertEqual(self.plan['continuity_reviews']['later'], later)
        self.assertEqual(self.plan['presentation_conflict_repairs'][0]['indices'], [3, 4])

    def test_general_opening_group_cannot_reserve_later_claims_only_action(self):
        group=self.presentation_bridge()
        claim_group=copy.deepcopy(group)
        for m in group['input']['members']:
            m.update(kind='product_intro',selling_points=[])
        for m in group['review']['members']:m['supported_point_ids']=[]
        key=contract.digest(group['input'])[:24]
        sharing.install(self.plan,key,group)
        for m in claim_group['input']['members']:m['index']+=2
        self.plan['continuity_reviews']['claim']=claim_group
        self.plan['rows'] += [dict(index=i,continuity_key='claim',parts=[{'shot_id':'long'}]) for i in (3,4)]
        sharing.clear_conflicting_presentations(self.manifest,self.plan)
        self.assertTrue(all(r['parts']==[] for r in self.plan['rows'][:2]))
        self.assertTrue(all(r.get('continuity_key')=='claim' for r in self.plan['rows'][2:]))

    def test_claim_joint_review_can_preempt_a_previously_selected_general_group(self):
        group=self.presentation_bridge()
        for m in group['input']['members']:m.update(kind='product_intro',selling_points=[])
        for m in group['review']['members']:m['supported_point_ids']=[]
        sharing.install(self.plan,contract.digest(group['input'])[:24],group)
        for i in (3,4):
            self.manifest['segments'].append(copy.deepcopy(self.manifest['segments'][0]))
            self.plan['sentences'].append({**copy.deepcopy(self.plan['sentences'][0]),'index':i})
            self.plan['rows'].append(dict(index=i,parts=[]))
            self.plan['reviews'][str(i)]=[copy.deepcopy(self.plan['reviews']['1'][0])]
        context=next(sharing.proposals(self.manifest,self.analysis,self.plan,3,None))
        claim=self.group(context)
        with patch.object(sharing,'review_group',return_value=claim):
            self.assertTrue(sharing.repair(self.manifest,self.analysis,self.plan,self.root,
                WindowFailure(3,'long','EVIDENCE_SPAN_TOO_LONG'),None))
        self.assertTrue(all(r['parts']==[] for r in self.plan['rows'][:2]))
        self.assertTrue(all(r.get('continuity_key') for r in self.plan['rows'][2:]))

    def test_cached_group_cannot_erase_newly_observed_presentation(self):
        from test_presentation_windows import phase
        group = self.group()
        key = contract.digest(group['input'])[:24]
        sharing.install(self.plan, key, group)
        self.plan['reviews']['1'][0]['presentation_observation'] = phase(
            start_us=0, reveal_us=1_000_000, readable_end_us=3_000_000, end_us=4_500_000)
        with self.assertRaisesRegex(ValueError, 'PRESENTATION_GROUP_CHANGED'):
            sharing.validate_plan(self.manifest, self.analysis, self.plan, None)

    def test_narrow_anchor_presentation_is_not_erased_by_group(self):
        from test_presentation_windows import phase
        observed = phase(start_us=0, reveal_us=1_000_000, readable_end_us=3_000_000, end_us=4_500_000)
        self.plan['window_reviews'] = {'anchor': {**copy.deepcopy(self.original_review),
            'sentence_index': 1, 'review_window_us': {'start': 0, 'end': 4_500_000},
            'presentation_observation': observed}}
        group = self.group()
        self.assertEqual(group['input']['presentation_observations'], [observed])
        key = contract.digest(group['input'])[:24]
        sharing.install(self.plan, key, group)
        self.assertTrue(sharing.validate_plan(self.manifest, self.analysis, self.plan, None))
        del self.plan['continuity_reviews'][key]['input']['presentation_observations']
        with self.assertRaisesRegex(ValueError, 'PRESENTATION_GROUP_CHANGED'):
            sharing.validate_plan(self.manifest, self.analysis, self.plan, None)

    def test_legacy_phase_freeze_survives_two_successive_recoveries(self):
        self.install()
        folder = self.root / 'ai_editor'
        folder.mkdir(exist_ok=True)
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')):
            for _ in range(2):
                saved = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
                self.assertTrue(saved['ok'], saved)
                self.assertTrue(saved['_legacy_presentation_frozen'])
                self.assertIsNone(saved['presentation_policy_version'])

    def test_phase_policy_change_cannot_restore_prior_phase_reviews(self):
        self.plan['presentation_policy_version'] = contract.presentation.VERSION
        self.plan['identity']['presentation_policy_version'] = contract.presentation.VERSION
        self.plan['resume_identity'] = copy.deepcopy(self.plan['identity'])
        self.plan['presentation_reviews'] = {'old': {'presentation_status': 'static'}}
        folder = self.root / 'ai_editor'
        folder.mkdir(exist_ok=True)
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(contract.presentation, 'VERSION', 'next-phase-protocol'), \
                patch.object(editor, '_inventory', side_effect=ValueError('fresh inventory required')) as inventory:
            updated = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        inventory.assert_called_once()
        self.assertNotIn('old', updated.get('presentation_reviews', {}))

    def test_verified_continuity_group_counts_as_one_source_use(self):
        self.manifest['max_source_reuse'] = 1
        result = self.install()
        self.assertTrue(result['ok'])
        self.assertEqual(contract.sequence_errors(result['segments'], manifest=self.manifest), [])
        engine, clips = self.clips(result)
        from orchestrator.application import headless_production
        with patch.object(headless_production, 'write_draft', return_value={'status': 'SUCCESS'}) as writer:
            self.assertEqual(engine.write_draft(clips, None)['status'], 'SUCCESS')
        writer.assert_called_once()

    def clips(self, result):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        engine.m = result['manifest']
        clips = []
        cursor = 0
        for i, row in enumerate(result['segments']):
            clip = Clip(row['video'], row['source_start'], row['segment_s'], text=row['text'],
                source_end=row['source_end'], video_duration=12, raw_index=i, start_us=cursor,
                audio_duration_us=row['audio_duration_us'], runtime_audio_us=row['audio_duration_us'],
                video_speed=1, continuity_group=row['continuity_group'], guard_override=[0, 0],
                evidence_intervals=row['evidence_intervals'], solved_window=row['window_solution'])
            clips.append(clip)
            cursor += round(clip.duration * 1e6)
        return engine, clips

    def multipoint_group(self, order):
        for sentence in self.plan['sentences']:
            sentence['selling_points'].append({'id': 'p2', 'text': 'second visible benefit'})
        self.identity()
        group = self.group()
        for observed in group['review']['members']:
            observed['supported_point_ids'] = list(order)
        return group

    def assemble_group(self, group):
        sharing.install(self.plan, contract.digest(group['input'])[:24], group)
        return editor._assemble(self.manifest, self.analysis, self.plan,
                                narration_timing=None, verify_sources=True)

    def test_multiple_supported_points_assemble_in_either_review_order(self):
        original_plan = copy.deepcopy(self.plan)
        for order in (['p1', 'p2'], ['p2', 'p1']):
            with self.subTest(order=order):
                self.plan = copy.deepcopy(original_plan)
                group = self.multipoint_group(order)
                frozen = copy.deepcopy(group)
                result = self.assemble_group(group)
                self.assertTrue(result['ok'])
                self.assertEqual(group, frozen)
                self.assertEqual(contract.sequence_errors(result['segments']), [])
                for index, segment in enumerate(result['segments'], 1):
                    self.assertEqual(segment['ai_selection']['supported_point_ids'], ['p1', 'p2'])
                    self.assertEqual(continuity.member_errors(segment, index), [])
                    segment['ai_selection']['supported_point_ids'] = list(reversed(order))
                    self.assertEqual(continuity.member_errors(segment, index), [])

    def test_supported_point_membership_changes_still_block(self):
        result = self.assemble_group(self.multipoint_group(['p1', 'p2']))
        for ids in (['p1'], ['p2'], [], ['p1', 'p2', 'invented'], ['p1', 'invented']):
            with self.subTest(ids=ids):
                segment = copy.deepcopy(result['segments'][0])
                segment['ai_selection']['supported_point_ids'] = ids
                self.assertIn('CONTINUITY_MEMBER_OBSERVATION_CHANGED',
                              continuity.member_errors(segment, 1))

    def test_malformed_supported_point_receipts_still_block(self):
        result = self.assemble_group(self.multipoint_group(['p1', 'p2']))
        for ids in (None, 'p1', {'p1': True, 'p2': True}, [['p1'], 'p2']):
            with self.subTest(ids=ids):
                segment = copy.deepcopy(result['segments'][0])
                segment['ai_selection']['supported_point_ids'] = ids
                self.assertTrue(continuity.member_errors(segment, 1))

    def test_other_member_observation_changes_still_block(self):
        result = self.assemble_group(self.multipoint_group(['p1', 'p2']))
        changes = {'observation': 'different pixels', 'reason': 'different reason',
                   'basis': 'visible_result', 'time_sensitive': True,
                   'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}]}
        for field, value in changes.items():
            with self.subTest(field=field):
                segment = copy.deepcopy(result['segments'][0])
                segment['ai_selection'][field] = value
                self.assertIn('CONTINUITY_MEMBER_OBSERVATION_CHANGED',
                              continuity.member_errors(segment, 1))

    def test_reversed_point_group_repair_keeps_original_observations(self):
        group = self.multipoint_group(['p2', 'p1'])
        frozen = copy.deepcopy(self.plan['reviews'])
        with patch.object(sharing, 'review_group', return_value=group) as review:
            self.assertTrue(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                            WindowFailure(1, 'long', 'TOO_LONG'), None))
        review.assert_called_once()
        self.assertEqual(self.plan['reviews'], frozen)
        self.assertEqual(self.plan['continuity_repairs'][0]['indices'], [1, 2])
        self.assertTrue(editor._assemble(self.manifest, self.analysis, self.plan,
                                        narration_timing=None)['ok'])

    def test_reversed_point_cached_group_recovers_without_paid_review(self):
        group = self.multipoint_group(['p2', 'p1'])
        self.assemble_group(group)
        frozen = copy.deepcopy(self.plan)
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')), \
                patch.object(editor, '_review_pool', side_effect=AssertionError('paid rereview forbidden')), \
                patch.object(sharing, 'review_group', side_effect=AssertionError('joint rereview forbidden')):
            analysis = editor.prepare(self.manifest, self.analysis, self.root)
            result = editor.match_manifest(self.manifest, analysis)
        self.assertTrue(result['ok'], result)
        self.assertEqual(analysis['ai_editor_plan']['reviews'], frozen['reviews'])
        self.assertEqual(analysis['ai_editor_plan']['continuity_reviews'], frozen['continuity_reviews'])

    def test_default_edit_path_tries_short_review_before_joint_group(self):
        frozen = copy.deepcopy(self.plan['reviews'])
        calls = []
        def narrow(*args):
            calls.append('short')
            return False
        def joint(manifest, context, shot, directory):
            calls.append('group')
            return self.group(context)
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}), \
                patch.object(editor, '_repair_selected_window', side_effect=narrow), \
                patch.object(sharing, 'review_group', side_effect=joint):
            editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertTrue(self.plan['ok'], self.plan)
        self.assertEqual(calls, ['short', 'group'])
        self.assertEqual(self.plan['reviews'], frozen)
        result = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})
        self.assertTrue(result['ok'], result)
        self.assertEqual([(s['source_start'], s['source_end'], s['video_speed']) for s in result['segments']],
                         [(0, 2, 1), (2, 4, 1)])
        self.assertEqual([s['text'] for s in result['segments']], ['first', 'second'])
        self.assertEqual(result['continuity_repairs'][0]['indices'], [1, 2])

    def test_short_complete_alternative_wins_without_joint_review(self):
        self.analysis['shots'] += self.shots[1:]
        self.plan['reviews']['1'].append(self.reviews[1])
        self.plan['reviews']['2'] = [self.reviews[2]]
        self.plan['rows'][1]['parts'][0]['shot_id'] = 'other'
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}), \
                patch.object(sharing, 'review_group', side_effect=AssertionError('unnecessary group review')):
            editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertTrue(self.plan['ok'])
        self.assertEqual(self.plan['rows'][0]['parts'][0]['shot_id'], 'short')

    def test_empty_model_selection_still_reviews_known_timing_conflict(self):
        for row in self.plan['rows']:
            row['parts'] = []
        frozen = copy.deepcopy(self.plan['reviews'])
        order = []
        def narrow(*args):
            order.append('short')
            return False
        def joint(manifest, context, shot, directory):
            order.append('group')
            return self.group(context)
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', side_effect=narrow), \
                patch.object(sharing, 'review_group', side_effect=joint):
            editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertTrue(self.plan['ok'])
        edit.assert_called_once()
        self.assertEqual(order, ['short', 'group'])
        self.assertEqual(self.plan['reviews'], frozen)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        self.assertEqual([(s['source_start'], s['source_end']) for s in result['segments']], [(0, 2), (2, 4)])

    def test_empty_selection_uses_cached_short_candidates_before_paid_review(self):
        self.analysis['shots'] += self.shots[1:]
        self.plan['reviews']['1'].append(self.reviews[1])
        self.plan['reviews']['2'] = [self.reviews[2]]
        for row in self.plan['rows']:
            row['parts'] = []
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', side_effect=AssertionError('Unneeded review')), \
                patch.object(sharing, 'review_group', side_effect=AssertionError('Unneeded group')):
            editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertTrue(self.plan['ok'])
        edit.assert_called_once()
        self.assertEqual([r['parts'][0]['shot_id'] for r in self.plan['rows']], ['short', 'other'])

    def test_empty_selection_without_matched_evidence_does_not_start_joint_review(self):
        self.plan['rows'][0]['parts'] = []
        self.plan['reviews']['1'][0]['verdict'] = 'uncertain'
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', side_effect=AssertionError('No observed match')), \
                patch.object(sharing, 'review_group', side_effect=AssertionError('No observed match')):
            with self.assertRaisesRegex(ValueError, 'AI_EDITOR_NO_SELECTION:1'):
                editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertFalse(self.plan['ok'])
        self.assertEqual(edit.call_count, 3)

    def four_groups(self, empty=False):
        self.manifest['segments'] = [{'text': f'sentence {i}', 'audio_duration_us': 2_000_000} for i in range(1, 9)]
        self.analysis['shots'] = []
        self.plan.update(sentences=[], rows=[], reviews={})
        for pair in range(4):
            video = self.root / f'group-{pair}.mp4'
            video.write_bytes(f'synthetic demonstration {pair}'.encode())
            shot = {**self.shot, 'shot_id': f'group-{pair}', 'video': str(video)}
            self.analysis['shots'].append(shot)
            reviewed = {**copy.deepcopy(self.original_review), 'shot_id': shot['shot_id'],
                        'source_identity': contract.source_identity(video)}
            for index in (pair * 2 + 1, pair * 2 + 2):
                self.plan['sentences'].append({'index': index, 'text': f'sentence {index}', 'kind': 'selling_point',
                    'selling_points': [{'id': 'p1', 'text': f'benefit {pair}'}], 'candidate_ids': [shot['shot_id']]})
                self.plan['rows'].append({'index': index, 'parts': [] if empty else [
                    {'shot_id': shot['shot_id'], 'audio_duration_us': 2_000_000}]})
                self.plan['reviews'][str(index)] = [copy.deepcopy(reviewed)]
        self.identity()

    def assert_four_group_repair(self, empty):
        self.four_groups(empty)
        frozen = copy.deepcopy(self.plan['reviews'])
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', return_value=False), \
                patch.object(sharing, 'review_group', side_effect=lambda m, c, s, d: self.group(c)) as review:
            editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertTrue(self.plan['ok'], self.plan)
        edit.assert_called_once()
        self.assertEqual(review.call_count, 4)
        self.assertEqual([r['indices'] for r in self.plan['continuity_repairs']], [[1, 2], [3, 4], [5, 6], [7, 8]])
        self.assertEqual(self.plan['reviews'], frozen)
        result = editor.match_manifest(self.manifest, {**self.analysis, 'ai_editor_plan': self.plan})
        self.assertTrue(result['ok'], result)
        self.assertEqual([s['audio_duration_us'] for s in result['segments']], [2_000_000] * 8)

    def test_four_groups_do_not_spend_editor_retry_rounds(self):
        self.assert_four_group_repair(empty=False)

    def test_four_groups_from_empty_model_rows_all_complete(self):
        self.assert_four_group_repair(empty=True)

    def test_uncertain_fourth_group_keeps_first_three_but_blocks_final_plan(self):
        self.four_groups()
        def joint(manifest, context, shot, directory):
            if context['members'][0]['index'] == 7:
                raise ValueError('CONTINUITY_JOINT_REVIEW_UNCERTAIN')
            return self.group(context)
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', return_value=False), \
                patch.object(sharing, 'review_group', side_effect=joint) as review:
            with self.assertRaises(WindowFailure):
                editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertFalse(self.plan['ok'])
        self.assertEqual(edit.call_count, 3)
        self.assertEqual(review.call_count, 4)
        self.assertEqual([r['indices'] for r in self.plan['continuity_repairs']], [[1, 2], [3, 4], [5, 6]])

    def test_repair_reporting_progress_without_changing_rows_cannot_loop(self):
        with patch.object(editor, '_call', return_value={'rows': copy.deepcopy(self.plan['rows'])}) as edit, \
                patch.object(editor, '_repair_selected_window', return_value=False), \
                patch.object(sharing, 'repair', return_value=True) as repair:
            with self.assertRaises(WindowFailure):
                editor._edit_plan(self.manifest, self.analysis, self.plan, self.root)
        self.assertFalse(self.plan['ok'])
        self.assertEqual(edit.call_count, 3)
        self.assertEqual(repair.call_count, 3)

    def test_weipin_rewet_group_requires_tissue_not_a_bare_hand(self):
        group = self.group()
        group['input']['category'] = 'weipin'
        group['input']['members'][1]['text'] = '上班族和学生党久坐也不会觉得黏腻'
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_TISSUE_PRESS_REQUIRED'):
            continuity.validate(group)
        group['review']['demonstration_observation'] = '倒液后纸巾按压巾体并提起，纸巾无明显湿痕'
        continuity.validate(group)
        other = self.group()
        other['input']['category'] = 'zhipin'
        other['input']['members'][1]['text'] = '台面都清爽了'
        continuity.validate(other)

    def test_tissue_group_rejects_negation_and_reason_only_evidence(self):
        for observed in ("未见纸巾按压后提起", "纸巾可能按压后提起",
                         "如果纸巾按压后提起即可验证", "只有手掌按压后抬起",
                         "纸巾按压巾体", "纸巾放在旁边"):
            with self.subTest(observed=observed):
                group = self.group()
                group['input']['category'] = 'weipin'
                group['input']['members'][1]['text'] = '吸收后不反渗'
                group['review']['demonstration_observation'] = observed
                group['review']['reason'] = '纸巾按压后提起，纸巾无明显湿痕'
                for row in group['review']['members']:
                    row['reason'] = '纸巾按压后提起，纸巾无明显湿痕'
                with self.assertRaisesRegex(ValueError, 'CONTINUITY_TISSUE_PRESS_REQUIRED'):
                    continuity.validate(group)
                group['review']['demonstration_observation'] = '纸巾按压巾体后提起，纸面干燥'
                continuity.validate(group)

    def test_joint_rejections_never_grant_shared_time(self):
        for key in ('same_product', 'same_demonstration', 'same_selling_point', 'semantic_continuity',
                    'complete_action', 'result_preserved'):
            with self.subTest(key=key):
                group = self.group()
                group['review'][key] = False
                with self.assertRaisesRegex(ValueError, 'CONTINUITY_JOINT_REVIEW_UNCERTAIN'):
                    continuity.validate(group)

    def test_nonadjacent_or_different_point_or_outside_evidence_rejected(self):
        mutations = [lambda g: g['input']['members'][1].update(index=3),
                     lambda g: g['review']['members'][0].update(supported_point_ids=['invented']),
                     lambda g: g['review']['members'][0]['evidence_intervals_us'][0].update(end=3_000_000),
                     lambda g: g['input']['members'][1].update(start_us=2_100_000)]
        for mutation in mutations:
            group = self.group()
            mutation(group)
            with self.assertRaises(ValueError):
                continuity.validate(group)

    def test_retrieval_does_not_combine_unrelated_source_hook_or_unfitting_action(self):
        self.plan['reviews']['2'] = self.reviews[2:] + [{**self.original_review, 'verdict': 'mismatch'}]
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])
        self.plan['reviews']['2'] = [self.original_review]
        self.plan['sentences'][1]['kind'] = 'hook'
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])
        self.plan['sentences'][1]['kind'] = 'selling_point'
        self.original_review['evidence_intervals_us'][0]['end'] = 10_000_000
        self.plan['reviews']['1'][0]['evidence_intervals_us'][0]['end'] = 10_000_000
        self.assertEqual(list(sharing.proposals(self.manifest, self.analysis, self.plan, 1, None)), [])

    def test_recovery_reuses_joint_and_narrow_observations_without_call(self):
        self.install()
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')), \
                patch.object(editor, '_review_pool', side_effect=AssertionError('paid rereview forbidden')):
            plan = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        self.assertTrue(plan['ok'], plan)
        self.assertEqual(plan['reviews'], self.plan['reviews'])
        self.assertEqual(plan['continuity_reviews'], self.plan['continuity_reviews'])

    def test_joint_review_budget_persists_and_failed_review_does_not_change_rows(self):
        frozen = copy.deepcopy(self.plan['rows'])
        with patch.object(sharing, 'review_group', side_effect=ValueError('CONTINUITY_JOINT_REVIEW_UNCERTAIN')) as review:
            for _ in range(3):
                self.assertFalse(sharing.repair(self.manifest, self.analysis, self.plan, self.root,
                    WindowFailure(1, 'long', 'TOO_LONG'), None))
        review.assert_called_once()
        self.assertEqual(self.plan['rows'], frozen)

    def test_changed_timing_script_product_source_and_missing_member_block(self):
        self.install()
        for field, value in [('product', 'different'), ('tail_pad_s', .12)]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'CONTINUITY_'):
                editor._assemble({**self.manifest, field: value}, self.analysis, self.plan, narration_timing=None)
        modified = copy.deepcopy(self.plan)
        modified['rows'][1].pop('continuity_key')
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_INPUT_CHANGED'):
            editor._assemble(self.manifest, self.analysis, modified, narration_timing=None)
        self.shot_path = Path(self.shot['video'])
        self.shot_path.write_bytes(b'changed source')
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_INPUT_CHANGED'):
            editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)

    def test_members_cannot_be_detached_from_group_or_observation(self):
        result = self.install()
        segments = copy.deepcopy(result['segments'])
        self.assertEqual(contract.sequence_errors(segments), [])
        self.assertIn('CONTINUITY_GROUP_INCOMPLETE', contract.sequence_errors(segments[:1]))
        segments[0]['ai_selection']['evidence_intervals_us'] = [{'start': 0, 'end': 1_000_000}]
        self.assertIn('CONTINUITY_MEMBER_OBSERVATION_CHANGED', contract.validate_segment_receipt(segments[0])['reasons'])
        for row in self.plan['rows']:
            row.pop('continuity_key')
        with self.assertRaisesRegex(ValueError, 'AI_EDITOR_UNREVIEWED_SELECTION'):
            editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        orphan = copy.deepcopy(result['segments'][0])
        orphan.pop('continuity_group')
        orphan['ai_selection'].pop('continuity_group')
        self.assertIn('CONTINUITY_GROUP_MISSING', contract.validate_segment_receipt(orphan)['reasons'])

    def test_final_solver_keeps_continuity_and_transition_free_sentence_boundary(self):
        result = self.install()
        engine, clips = self.clips(result)
        for clip in clips:
            solved = timing.solve_window(engine._timing_request(clip, 2_000_000))
            self.assertTrue(solved.ok, solved)
            self.assertEqual((solved.source_start_us, solved.source_end_us),
                             (round(clip.source_start * 1e6), round(clip.source_end * 1e6)))
        clips[1].transition = {'type': 'dissolve'}
        with patch('orchestrator.application.engine.stability.recommend_transition', side_effect=AssertionError('No seam effect')):
            self.assertIsNone(engine._transition_for(clips[0], clips[1], cut_inside_span=False))
        self.assertEqual(qc.runtime_errors(clips, result['segments']), [])

    def test_runtime_drift_blocks_both_writers_in_formal_and_preview(self):
        result = self.install()
        engine, clips = self.clips(result)
        for mode in ('formal', 'preview'):
            for backend in ('headless', 'legacy'):
                engine.m.update(delivery_mode=mode, draft_backend=backend)
                bad = copy.deepcopy(clips)
                bad[1].source_start += .01
                with patch.object(headless_production, 'write_draft', side_effect=AssertionError('write forbidden')), \
                        patch.object(engine, '_write_legacy_draft', side_effect=AssertionError('write forbidden')):
                    self.assertEqual(engine.write_draft(bad, None)['failure_code'], 'CONTINUITY_CONFLICT')

    def test_native_plan_preserves_each_audio_and_caption_while_picture_continues(self):
        result = self.install()
        engine, clips = self.clips(result)
        engine.total_us, engine.ffprobe = 4_000_000, 'offline-mocked-probe'
        cues = []
        for i, clip in enumerate(clips):
            audio = self.root / f'audio-{i}.wav'
            audio.write_bytes(b'fixture audio')
            clip.audio_mode, clip.audio = 'file', str(audio)
            cues.append({'text': clip.text, 'start_us': clip.start_us, 'end_us': clip.start_us + 2_000_000})
        with patch.object(headless_production, 'probe_media', return_value={'duration_us': 2_000_000}), \
                patch.object(headless_production, 'layout_subtitle', side_effect=lambda text, *a, **kw: {
                    'text': text, 'font_size_px': 56, 'x': 0, 'y': -.7}):
            plan, _, _ = headless_production.make_plan(engine, clips, None, {}, cues, 'offline', self.shot['video'])
        tracks = {t['name']: t['segments'] for t in plan['tracks']}
        self.assertEqual([(s['source_start_us'], s['source_duration_us'], s['start_us'], s['speed'])
                          for s in tracks['Video_BRoll']], [(0, 2_000_000, 0, 1), (2_000_000, 2_000_000, 2_000_000, 1)])
        self.assertEqual([s['source'] for s in tracks['Narration']], [str(Path(c.audio).resolve()) for c in clips])
        self.assertEqual([s['source_start_us'] for s in tracks['Narration']], [0, 0])
        self.assertEqual([s['text'] for s in tracks['Subtitles']], ['first', 'second'])
        self.assertEqual([s['start_us'] for s in tracks['Subtitles']], [0, 2_000_000])

    def test_unrelated_neighbor_keeps_its_selection_and_audio_budget(self):
        self.manifest['segments'].append({'text': 'unrelated', 'audio_duration_us': 2_000_000})
        self.analysis['shots'].append(self.shots[2])
        self.plan['sentences'].append({'index': 3, 'text': 'unrelated', 'kind': 'selling_point',
            'selling_points': [{'id': 'p1', 'text': 'unrelated'}], 'candidate_ids': ['other']})
        neighbor = {'index': 3, 'parts': [{'shot_id': 'other', 'audio_duration_us': 2_000_000}]}
        self.plan['rows'].append(copy.deepcopy(neighbor))
        self.plan['reviews']['3'] = [self.reviews[2]]
        group = self.group()
        sharing.install(self.plan, contract.digest(group['input'])[:24], group)
        result = editor._assemble(self.manifest, self.analysis, self.plan, narration_timing=None)
        self.assertTrue(result['ok'])
        self.assertEqual(self.plan['rows'][2], neighbor)
        self.assertEqual(result['segments'][2]['shot_id'], 'other')
        self.assertEqual(result['segments'][2]['audio_duration_us'], 2_000_000)

    def test_actual_editable_document_readback_rejects_source_cut_speed_and_gap(self):
        _, clips = self.clips(self.install())
        draft = {'materials': {'videos': [{'id': 'v', 'path': clips[0].video}], 'speeds': [{'id': 'sp', 'type': 'speed', 'speed': 1}]},
                 'tracks': [{'type': 'video', 'segments': [{'material_id': 'v', 'speed': 1, 'extra_material_refs': ['sp'],
                    'source_timerange': {'start': round(c.source_start * 1e6), 'duration': 2_000_000},
                    'target_timerange': {'start': c.start_us, 'duration': 2_000_000}} for c in clips]}]}
        folder = self.root / 'offline-editable-draft'
        folder.mkdir()
        def check(value):
            (folder / 'draft_info.json').write_text(json.dumps(value), encoding='utf-8')
            return qc.draft_errors(folder, clips)
        self.assertEqual(check(draft), [])
        mutations = [lambda d: d['tracks'][0]['segments'][1]['source_timerange'].update(start=2_100_000),
                     lambda d: d['tracks'][0]['segments'][1]['target_timerange'].update(start=2_100_000),
                     lambda d: d['tracks'][0]['segments'][0].update(speed=1.1),
                     lambda d: d['materials']['speeds'][0].update(speed=1.1),
                     lambda d: d['materials']['videos'][0].update(path=self.shots[1]['video'])]
        for mutate in mutations:
            bad = copy.deepcopy(draft)
            mutate(bad)
            self.assertTrue(check(bad))

    def test_independent_qc_keeps_group_together_without_selector_verdicts(self):
        result = self.install()
        claims = [{'index': i, 'claim': s['text'], 'product': 'synthetic',
                   'sentence_kind': 'selling_point', 'ai_segment': s}
                  for i, s in enumerate(result['segments'], 1)]
        batches = ai_editor_qc.claim_batches(claims, 1)
        self.assertEqual([[c['index'] for c in b] for b in batches], [[1, 2]])
        prompt = ai_editor_qc.prompt(claims, 16)
        self.assertIn('同次演示', prompt)
        self.assertNotIn('Same specific benefit', prompt)
        self.assertNotIn('Continuous stages fit the narration', prompt)
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_QC_GROUP_INCOMPLETE'):
            ai_editor_qc.claim_batches(claims[:1], 2)
        with self.assertRaisesRegex(ValueError, 'CONTINUITY_QC_GROUP_INCOMPLETE'):
            ai_editor_qc.prompt(claims[1:], 8)

    def test_normalized_group_copy_keeps_clock_and_original_evidence_binding(self):
        from orchestrator.media import source_normalization as normalization
        result = self.install()
        _, clips = self.clips(result)
        prepared = self.root / 'upright-working.mp4'
        prepared.write_bytes(b'encoded upright pixels differ from original source')
        folder = self.root / 'normalized-editable-draft'
        folder.mkdir()
        owned = folder / 'video.mp4'
        owned.write_bytes(prepared.read_bytes())
        source = result['segments'][0]['continuity_group']['input']['source_identity']
        receipt = {'schema': normalization.VERSION, 'source': source,
            'prepared': normalization.identity(prepared), 'prepared_sha256': normalization.file_digest(prepared),
            'lossless': False, 'quality': {'mode': normalization.QUALITY_MODE}, 'rotation_degrees': 90,
            'frame_clock': {'count': 120}, 'time_mapping': {'offset_us': 0, 'rate_num': 1, 'rate_den': 1}}
        draft = {'materials': {'videos': [{'id': 'v', 'path': 'video.mp4'}]},
                 'tracks': [{'type': 'video', 'segments': [{'material_id': 'v', 'speed': 1,
                    'source_timerange': {'start': round(c.source_start * 1e6), 'duration': 2_000_000},
                    'target_timerange': {'start': c.start_us, 'duration': 2_000_000}} for c in clips]}]}
        (folder / 'draft_info.json').write_text(json.dumps(draft), encoding='utf-8')
        overrides = {str(Path(clips[0].video).resolve()): str(prepared)}
        self.assertEqual(qc.runtime_errors(clips, result['segments']), [])
        self.assertEqual(qc.draft_errors(folder, clips, source_overrides=overrides), [])
        self.assertTrue(ai_editor_qc.source_matches_receipt(str(owned), source, [receipt]))
        self.assertIn('CONTINUITY_DRAFT_SOURCE_CHANGED', qc.draft_errors(folder, clips))
        shifted = copy.deepcopy(receipt)
        shifted['time_mapping']['offset_us'] = 1
        self.assertFalse(ai_editor_qc.source_matches_receipt(str(owned), source, [shifted]))
        owned.write_bytes(b'unrelated replacement')
        self.assertIn('CONTINUITY_DRAFT_SOURCE_CHANGED', qc.draft_errors(folder, clips, source_overrides=overrides))
        self.assertFalse(ai_editor_qc.source_matches_receipt(str(owned), source, [receipt]))


class ReviewRegressionTests(unittest.TestCase):
    setUp = baseline.ProductionPlaybackTests.setUp

    def test_actual_writer_window_overrides_stale_solved_end(self):
        engine = OrchestrationEngine.__new__(OrchestrationEngine)
        for mode in ('formal', 'preview'):
            for backend in ('headless', 'legacy'):
                engine.m = {'delivery_mode': mode, 'draft_backend': backend}
                for stale_end in (2.95, 1):
                    clip = Clip('synthetic', 0, 1, video_speed=3, solved_window={'source_end': stale_end},
                                playback_observation=process(0, round(stale_end * 1e6)))
                    with patch.object(headless_production, 'write_draft', side_effect=AssertionError('write forbidden')), \
                            patch.object(engine, '_write_legacy_draft', side_effect=AssertionError('write forbidden')):
                        blocked = engine.write_draft([clip], None)
                    self.assertEqual(blocked['failure_code'], 'PLAYBACK_POLICY_CONFLICT')
                    self.assertIn('PLAYBACK_SPEED_CONFLICT', [c['code'] for c in blocked['conflicts']])
        clip = Clip('synthetic', 0, 1, video_speed=3, solved_window={'source_end': 2.999999},
                    playback_observation=process(0, 3_000_000))
        self.assertIsNone(engine._playback_gate([clip]))

    def test_single_candidate_full_window_near_sentence_duration_is_feasible_and_refilled(self):
        review = {**self.reviews[0], 'evidence_intervals_us': [{'start': 0, 'end': 1_990_000}]}
        sentence = self.plan['sentences'][0]
        sentence['audio_durations_us'] = [2_000_000]
        self.assertTrue(editor._cached_reviews_feasible(self.manifest, sentence,
            {'long': self.shots[0]}, [review], {}))
        manifest = {**self.manifest, 'segments': self.manifest['segments'][:1]}
        with patch.object(editor, '_review_pool', return_value=([review], {'feasible': True})):
            result = editor.refill_indices(manifest, self.analysis, {'segments': [], 'pending_items': []}, [1], self.root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['segments'][0]['video_speed'], 1)
        self.assertEqual(result['segments'][0]['ai_selection']['evidence_intervals_us'], review['evidence_intervals_us'])

    def test_valid_narrow_review_recovery_does_not_call_provider_even_when_broad_invalid(self):
        self.plan['reviews']['1'] = self.reviews[:1]
        self.plan['window_reviews'] = {'shorter': {**copy.deepcopy(self.reviews[0]), 'sentence_index': 1,
            'review_window_us': {'start': 0, 'end': 2_000_000},
            'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}]}}
        self.plan['rows'][0]['parts'][0].update(window_review_key='shorter', source_start_us=0)
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=ValueError('AI_EDITOR_CALL_FAILED:401')) as call:
            recovered = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        self.assertTrue(recovered['ok'], recovered)
        call.assert_not_called()
        self.assertEqual(recovered['reviews']['1'], self.plan['reviews']['1'])

    def test_unselected_narrow_review_on_same_shot_is_recovered_without_paid_call(self):
        self.plan['reviews']['1'] = self.reviews[:1]
        self.plan['window_reviews'] = {'saved': {**copy.deepcopy(self.reviews[0]), 'sentence_index': 1,
            'review_window_us': {'start': 0, 'end': 2_000_000},
            'evidence_intervals_us': [{'start': 0, 'end': 1_000_000}]}}
        folder = self.root / 'ai_editor'
        folder.mkdir()
        (folder / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        with patch.object(editor, '_editor_model', return_value='fixture'), \
                patch.object(editor, '_call', side_effect=AssertionError('API forbidden')):
            recovered = editor.prepare(self.manifest, self.analysis, self.root)['ai_editor_plan']
        self.assertTrue(recovered['ok'], recovered)
        self.assertEqual(recovered['rows'][0]['parts'][0]['window_review_key'], 'saved')


if __name__ == '__main__':
    unittest.main()
