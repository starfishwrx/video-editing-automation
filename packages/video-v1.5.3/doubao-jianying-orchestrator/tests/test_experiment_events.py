from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import test_experiment_retiming as fixture
from orchestrator.application import experiment_production as app
from orchestrator.selection.experiment_events import compile_events,validate_focus,fit_phase_windows
from orchestrator.selection.experiment_retiming import windows,fit_group
from orchestrator.vision import experiment_event_review as reviewer


def facts(part):
    stages=[('pour',0,31),('absorb',32,40)] if part=='A' else [('press',0,30),('lift',31,33),('result',34,40)]
    return {'verdict':'observed','coverage':'complete_pour' if part=='A' else 'complete_verification',
        **({'contact_first_frame':0,'release_first_frame':31,'result_first_frame':34} if part=='B' else {}),
        'effective_window_frame_ids':[0,40],'events':[{'kind':k,'first_frame':a,'last_frame':b,
            'observed':'actual visible event'} for k,a,b in stages],'limitations':'sampled event boundaries'}


class ExperimentEventsTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.ExperimentRetimingTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.pair=self.fixture.evidence;self.base=self.fixture.base

    def test_absorption_middle_can_speed_while_final_state_stays_realtime(self):
        row=compile_events(facts('A'),self.pair['members'][0])
        absorb=[s for s in row['segments'] if s['kind']=='absorb']
        self.assertEqual([s['can_speed'] for s in absorb],[False,True,False])
        self.assertEqual((absorb[-1]['first_frame'],absorb[-1]['last_frame']),(37,40))

    def test_short_absorption_state_is_rejected_using_actual_source_pts(self):
        for start in (38,39,40):
            row=facts('A');row['events'][0]['last_frame']=start-1;row['events'][1]['first_frame']=start
            with self.assertRaisesRegex(ValueError,'ABSORPTION_STATE_TOO_SHORT'):
                compile_events(row,self.pair['members'][0])
        compiled=compile_events(facts('A'),self.pair['members'][0])
        clips=windows(self.pair['members'],[compiled,compile_events(facts('B'),self.pair['members'][1])],15)
        self.assertEqual(clips[0]['protected_intervals'][-1]['min_output_frames'],9)
        compiled['segments'][-1]['first_frame']=39;compiled['segments'][-2]['last_frame']=38
        with self.assertRaisesRegex(ValueError,'ABSORPTION_STATE_TOO_SHORT'):
            windows(self.pair['members'],[compiled,compile_events(facts('B'),self.pair['members'][1])],15)

    def test_press_contact_completion_lift_and_result_remain_protected(self):
        row=compile_events(facts('B'),self.pair['members'][1])
        locked=[s for s in row['segments'] if not s['can_speed']]
        self.assertEqual([(s['kind'],s['first_frame'],s['last_frame']) for s in locked],
            [('press',0,0),('press',29,30),('lift',31,33),('result',34,40)])

    def test_missing_or_overlapping_event_ranges_are_rejected(self):
        for mutate in (lambda r:r['events'].pop(),lambda r:r['events'][1].update(first_frame=31)):
            row=facts('A');mutate(row)
            with self.assertRaisesRegex(ValueError,'EVENTS_'):compile_events(row,self.pair['members'][0])

    def test_pour_context_before_selected_window_requires_reobservation(self):
        row=facts('A')
        row['effective_window_frame_ids']=[5,40]
        row['events'][0]['first_frame']=5
        row['events'].insert(0,{'kind':'context','first_frame':0,'last_frame':4,
                                'observed':'product before pouring'})
        original=deepcopy(row)
        with self.assertRaisesRegex(ValueError,'EXPERIMENT_EVENTS_CHAIN_REQUIRED'):
            compile_events(row,self.pair['members'][0])
        self.assertEqual(row,original)

    def test_pour_context_overlapping_or_disconnected_from_window_remains_blocked(self):
        for first,last in ((0,5),(0,3),(-1,4)):
            with self.subTest(context=(first,last)):
                row=facts('A')
                row['effective_window_frame_ids']=[5,40]
                row['events'][0]['first_frame']=5
                row['events'].insert(0,{'kind':'context','first_frame':first,'last_frame':last,
                                        'observed':'product before pouring'})
                with self.assertRaisesRegex(ValueError,'EXPERIMENT_EVENTS_CHAIN_REQUIRED'):
                    compile_events(row,self.pair['members'][0])

    def test_pour_prefix_relook_covers_full_lead_in_with_bounded_actual_frames(self):
        row=facts('A');row['effective_window_frame_ids']=[5,40]
        row['events'][0]['first_frame']=5
        row['events'].insert(0,{'kind':'context','first_frame':0,'last_frame':4,'observed':'before'})
        original=deepcopy(row)
        member=self.pair['members'][0]
        ids=reviewer.pour_prefix_relook_ids(row,member)
        self.assertEqual(row,original)
        self.assertIn(0,ids);self.assertIn(2,ids);self.assertIn(5,ids);self.assertIn(40,ids)
        prefix=[i for i in ids if i<=20]
        pts=member['samples']['frames']
        self.assertTrue(all(pts[b]['pts_us']-pts[a]['pts_us']<=250_000 for a,b in zip(prefix,prefix[1:])))
        self.assertLessEqual(len(ids),48)

    def test_pour_prefix_relook_refuses_long_sparse_or_incomplete_evidence(self):
        row=facts('A');row['effective_window_frame_ids']=[5,40]
        row['events'][0]['first_frame']=5
        row['events'].insert(0,{'kind':'context','first_frame':0,'last_frame':4,'observed':'before'})
        member=deepcopy(self.pair['members'][0])
        for i,frame in enumerate(member['samples']['frames']):frame['pts_us']=i*500_000
        self.assertIsNone(reviewer.pour_prefix_relook_ids(row,member))
        member={'part':'A','window_frame_ids':[0,120],
                'samples':{'frames':[{'pts_us':i*100_000} for i in range(121)]}}
        long=deepcopy(row);long['effective_window_frame_ids']=[100,120]
        long['events'][0].update(first_frame=0,last_frame=99)
        long['events'][1].update(first_frame=100,last_frame=105)
        long['events'][2].update(first_frame=106,last_frame=120)
        self.assertIsNone(reviewer.pour_prefix_relook_ids(long,member))
        incomplete=deepcopy(row);incomplete['events'].pop(1)
        self.assertIsNone(reviewer.pour_prefix_relook_ids(incomplete,self.pair['members'][0]))

    def test_pour_prefix_relook_also_covers_context_inside_the_effective_window(self):
        row=facts('A')
        row['events'][0]['first_frame']=5
        row['events'].insert(0,{'kind':'context','first_frame':0,'last_frame':4,'observed':'claimed dry'})
        ids=reviewer.pour_prefix_relook_ids(row,self.pair['members'][0])
        self.assertIn(0,ids); self.assertIn(5,ids); self.assertIn(36,ids); self.assertIn(40,ids)
        noncontiguous=deepcopy(row); noncontiguous['events'][0]['last_frame']=3
        self.assertIsNone(reviewer.pour_prefix_relook_ids(noncontiguous,self.pair['members'][0]))

    def test_chain_reask_is_reserved_across_restart_and_only_cached_result_is_reused(self):
        member=self.base.root/'events-A.json'; request=self.base.root/'events-A-prefix-reask.json'
        sheet=self.base.root/'sheet.jpg'; sheet.write_bytes(b'actual pixels')
        with patch.object(reviewer.ai_editor,'_call',return_value={'verdict':'uncertain'}) as call:
            reviewer._chain_reask_once(member,request,'same prompt',sheet)
            reviewer._chain_reask_once(member,request,'same prompt',sheet)
        self.assertEqual(call.call_count,2)
        self.assertNotIn('cache_only',call.call_args_list[0].kwargs)
        self.assertTrue(call.call_args_list[1].kwargs['cache_only'])
        with patch.object(reviewer.ai_editor,'_call') as call:
            with self.assertRaisesRegex(ValueError,'REASK_BUDGET_EXHAUSTED'):
                reviewer._chain_reask_once(member,request,'changed prompt',sheet)
            call.assert_not_called()

    def test_legacy_reask_or_interrupted_other_variant_blocks_new_reask(self):
        member=self.base.root/'events-A.json'; sheet=self.base.root/'sheet.jpg'; sheet.write_bytes(b'pixels')
        old=self.base.root/'events-A-detail-format-reask.prompt.txt'; old.write_text('prior attempt')
        request=self.base.root/'events-A-prefix-reask.json'
        with patch.object(reviewer.ai_editor,'_call') as call:
            with self.assertRaisesRegex(ValueError,'REASK_BUDGET_EXHAUSTED'):
                reviewer._chain_reask_once(member,request,'new prompt',sheet)
            call.assert_not_called()

    def test_incomplete_reservation_cannot_start_another_provider_request(self):
        member=self.base.root/'events-A.json'; request=self.base.root/'events-A-prefix-reask.json'
        sheet=self.base.root/'sheet.jpg'; sheet.write_bytes(b'pixels')
        with patch.object(reviewer.ai_editor,'_call',side_effect=[RuntimeError('interrupted'),
                                                                   ValueError('AI_EDITOR_CACHE_MISMATCH')]) as call:
            with self.assertRaisesRegex(RuntimeError,'interrupted'):
                reviewer._chain_reask_once(member,request,'prompt',sheet)
            with self.assertRaisesRegex(ValueError,'CACHE_MISMATCH'):
                reviewer._chain_reask_once(member,request,'prompt',sheet)
        self.assertTrue(call.call_args_list[1].kwargs['cache_only'])

    def test_cache_only_editor_never_invokes_provider_when_cache_missing(self):
        from orchestrator.vision import vision_analyzer as vision
        sheet=self.base.root/'sheet.jpg'; sheet.write_bytes(b'pixels')
        with patch.object(vision,'_vision_transport',return_value='qwen'), \
                patch.object(vision,'_qwen_settings',return_value={'model':'fixture','base_url':'https://example.test','api_key':'fixture'}), \
                patch.object(vision,'_run_qwen_chat') as call:
            with self.assertRaisesRegex(ValueError,'AI_EDITOR_CACHE_MISMATCH'):
                reviewer.ai_editor._model_call('prompt',self.base.root/'missing.json',sheet,cache_only=True)
            call.assert_not_called()

    def test_cache_only_editor_reuses_matching_response_without_provider(self):
        import json
        from orchestrator.vision import vision_analyzer as vision
        sheet=self.base.root/'sheet.jpg'; sheet.write_bytes(b'pixels')
        output=self.base.root/'cached.json'; output.write_text('{"verdict":"uncertain"}',encoding='utf-8')
        identity={'prompt_sha256':reviewer.identity.digest('prompt'),
                  'image_sha256':reviewer.identity.file_sha256(sheet), 'model':'fixture',
                  'endpoint':'https://example.test', 'thinking':'enable_thinking=false'}
        output.with_suffix('.request.json').write_text(json.dumps(identity),encoding='utf-8')
        with patch.object(vision,'_vision_transport',return_value='qwen'), \
                patch.object(vision,'_qwen_settings',return_value={'model':'fixture','base_url':'https://example.test','api_key':'fixture'}), \
                patch.object(vision,'_run_qwen_chat') as call:
            row=reviewer.ai_editor._model_call('prompt',output,sheet,cache_only=True)
            self.assertEqual(row,{'verdict':'uncertain'})
            identity['model']='different-model'
            output.with_suffix('.request.json').write_text(json.dumps(identity),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'AI_EDITOR_CACHE_MISMATCH'):
                reviewer.ai_editor._model_call('prompt',output,sheet,cache_only=True)
            call.assert_not_called()

    def test_absorption_focus_supports_speed_wording_and_preserves_pour_requirements(self):
        members = self.pair["members"]
        rows = [compile_events(facts(m["part"]), m) for m in members]
        rows[0]["coverage"] = "absorption_focus"
        roles = [{"sentence_id": "s", "role": "absorption"}]

        def check(text):
            validate_focus([SimpleNamespace(sentence_id="s", text=text)], roles, rows, members=members)

        for text in ("吸收真的贼牛", "几秒吸完", "两秒吸收", "瞬间吸干", "一倒就吸收", "不用秒表也能看见它几秒吸完"):
            with self.subTest(text=text):
                check(text)
        for text in ("整杯吸收", "倒入后快速吸收", "吸收100ml", "整杯一倒就吸收",
                     "一整瓶三秒吸完", "给吸收过程全程计时"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "FOCUS_INCOMPATIBLE_CLAIM"):
                check(text)

    def test_unknown_coverage_does_not_silently_become_a_complete_pour(self):
        row=facts('A');row['coverage']='made_up'
        with self.assertRaisesRegex(ValueError,'COVERAGE_INVALID'):compile_events(row,self.pair['members'][0])

    def test_phase_budgets_are_separate_and_cannot_borrow_from_rewet(self):
        clips=self.fixture.clips()
        self.assertEqual(len(fit_group(clips,4_000_000)),2)
        with self.assertRaisesRegex(ValueError,'PHASE_DURATION_CONFLICT:part=0'):
            fit_group(clips,4_000_000,phase_boundary_us=500_000)

    def test_strict_phase_plan_starts_press_at_rewet_without_changing_fixed_inputs(self):
        facts_={'duration_us':10_000_000,'width':108,'height':192,'fps_num':60,'fps_den':1}
        roles=deepcopy(self.base.roles);motion=deepcopy(self.fixture.motion)
        b=motion['observations'][1];b['effective_window_frame_ids']=[0,35]
        b['segments'][1]['last_frame']=24;b['segments'][2].update(first_frame=25,last_frame=25)
        b['segments'][3].update(first_frame=26,last_frame=28);b['segments'][4].update(first_frame=29,last_frame=35)
        with patch.object(app,'probe_media',return_value=facts_):
            result=app.apply(self.base.manifest,self.base.timeline,('s1','s2'),roles,self.pair,
                group_id='anchored',prior_origins=self.base.origins,motion=motion,align_phases=True)
        first=min(v.target_start_us for v in result.videos if v.asset_id=='anchored-1')
        self.assertEqual(first,self.base.timeline.sentences[1].start_us)
        self.assertEqual((result.sentences,result.audios,result.subtitles),
            (self.base.timeline.sentences,self.base.timeline.audios,self.base.timeline.subtitles))

    def test_non_task_input_stops_event_review_before_any_media_or_paid_call(self):
        with patch.object(reviewer,'window_video') as encode,patch.object(reviewer.temporal_video,'review') as call:
            with self.assertRaisesRegex(ValueError,'SOURCE_OUTSIDE_TASK'):
                reviewer.review({**self.base.manifest,'material_sources':[]},self.pair,
                    self.base.root/'facts.json',font_path='unused')
        encode.assert_not_called();call.assert_not_called()

    def test_absorption_wording_and_neighbouring_seconds_do_not_time_the_experiment(self):
        members = self.pair["members"]
        observations = [compile_events(facts(m["part"]), m) for m in members]
        frames = members[0]["samples"]["frames"]
        self.assertEqual(frames[40]["pts_us"] - frames[0]["pts_us"], 4_000_000)
        roles = [{"sentence_id": "a", "role": "absorption"}, {"sentence_id": "b", "role": "rewet"}]
        for speedup in (False, True):
            for text in ("几秒吸完", "三秒吸完", "两三秒吸完", "3秒就吸收", "瞬吸", "吸收后锁在中央"):
                with self.subTest(speedup=speedup, text=text):
                    sentences = [SimpleNamespace(sentence_id="a", text=text),
                                 SimpleNamespace(sentence_id="b", text="纸巾按压一秒再提起")]
                    validate_focus(sentences, roles, observations, allow_phase_speedup=speedup, members=members)

    def test_pour_without_absorption_is_rejected_for_the_same_wording(self):
        members = self.pair["members"]
        observations = [compile_events(facts(m["part"]), m) for m in members]
        observations[0]["segments"] = [s for s in observations[0]["segments"] if s["kind"] == "pour"]
        with self.assertRaisesRegex(ValueError, "COMPLETE_CHAIN_REQUIRED"):
            validate_focus([SimpleNamespace(sentence_id="s", text="几秒吸完")],
                           [{"sentence_id": "s", "role": "absorption"}], observations,
                           allow_phase_speedup=True, members=members)

    def test_focused_solver_preserves_absorption_and_declares_omitted_pour_prefix(self):
        observations=[compile_events(facts(m['part']),m) for m in self.pair['members']]
        observations[0]['coverage']='absorption_focus'
        plans=fit_phase_windows(self.pair['members'],observations,15,4_300_000,1_800_000)
        selected=plans[0]['source_selection'];self.assertFalse(selected['internal_omissions'])
        self.assertGreater(selected['selected_window_frame_ids'][0],0)
        self.assertEqual(plans[0]['source_end_us'],4_016_667)
        self.assertTrue(all(p['speed']<=2 for p in plans[0]['retiming']['parts']))
        self.assertEqual(sum(p['target_duration_us'] for p in plans),4_300_000)
        self.assertEqual(observations[0]['effective_window_frame_ids'],[0,40])

    def test_focused_solver_finds_shorter_reviewed_window_under_task_cap(self):
        observations=[compile_events(facts(m['part']),m) for m in self.pair['members']]
        observations[0]['coverage']='absorption_focus'
        plans=fit_phase_windows(self.pair['members'],observations,15,5_000_000,1_800_000,max_speed=1.5)
        self.assertEqual(plans[0]['source_selection']['selected_window_frame_ids'],[17,40])
        self.assertTrue(all(p['speed'] <= 1.5 for plan in plans for p in plan['retiming']['parts']))
        self.assertTrue(all(p['speed'] == 1 for plan in plans for p in plan['retiming']['parts'] if p['locked']))

    def test_preparation_is_removed_before_anchoring_actual_tissue_contact(self):
        raw=facts('B');raw['contact_first_frame']=5;raw['events'][0]['first_frame']=5
        raw['events'].insert(0,{'kind':'context','first_frame':0,'last_frame':4,'observed':'pad only; tissue has not contacted'})
        observations=[compile_events(facts('A'),self.pair['members'][0]),compile_events(raw,self.pair['members'][1])]
        plans=fit_phase_windows(self.pair['members'],observations,15,4_800_000,2_300_000)
        self.assertEqual(plans[1]['source_start_us'],500_000)
        self.assertEqual(plans[1]['source_selection']['omitted_preparation_frame_ids'],[0,4])
        raw['contact_first_frame']=0
        with self.assertRaisesRegex(ValueError,'MARKER_REQUIRED'):compile_events(raw,self.pair['members'][1])

    def test_cli_rejects_detail_output_collision_with_manifest_before_request(self):
        from tools.weipin_experiment import main
        import json
        root=self.base.root;manifest=root/'facts-A-detail.json';manifest.write_text(json.dumps(self.base.manifest),encoding='utf-8')
        before=manifest.read_bytes()
        with patch.object(reviewer,'review') as call:
            with self.assertRaisesRegex(ValueError,'COLLIDES'):
                main(['events','--manifest',str(manifest),'--evidence',str(root/'pair.json'),
                    '--output',str(root/'facts.json'),'--font',str(root/'font.ttf')])
        self.assertEqual(manifest.read_bytes(),before);call.assert_not_called()


if __name__=='__main__':unittest.main()
