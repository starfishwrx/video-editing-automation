"""Offline ready-candidate scheduling, backpressure and fail-closed behavior."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.ready_work import iter_ready
from orchestrator import ai_editor


class ReadyWorkTests(unittest.TestCase):
    def test_ready_call_does_not_wait_for_slow_peer_preparation(self):
        called = threading.Event()
        def prepare(job):
            if job == 'slow':
                self.assertTrue(called.wait(2))
        def consume(job):
            if job == 'fast':
                called.set()
            return job
        rows = dict(iter_ready(['slow', 'fast'], prepare, consume,
                    prep_workers=2, api_workers=1, on_error=lambda j, e: self.fail(str(e))))
        self.assertEqual(rows, {'slow': 'slow', 'fast': 'fast'})

    def test_bounded_admission_and_separate_worker_limits(self):
        lock = threading.Lock()
        state = dict(admitted=0, done=0, prep=0, api=0, peak=0)
        def jobs():
            for job in range(40):
                with lock:
                    state['admitted'] += 1
                    self.assertLessEqual(state['admitted'] - state['done'], 5)
                yield job
        def prepare(job):
            with lock:
                state['prep'] += 1
                self.assertLessEqual(state['prep'], 2)
            time.sleep(.002)
            with lock:
                state['prep'] -= 1
        def consume(job):
            with lock:
                state['api'] += 1
                self.assertLessEqual(state['api'], 3)
                state['peak'] = max(state['peak'], state['api'])
            time.sleep(.005)
            with lock:
                state['api'] -= 1
                state['done'] += 1
            return job
        result = dict(iter_ready(jobs(), prepare, consume, prep_workers=2, api_workers=3,
                                on_error=lambda j, e: self.fail(str(e))))
        self.assertEqual(len(result), 40)
        self.assertGreater(state['peak'], 1)

    def test_preparation_failure_never_consumes_or_becomes_pass(self):
        consume = mock.Mock(return_value='PASS')
        def prepare(job):
            raise ValueError('broken media')
        rows = dict(iter_ready(['bad'], prepare, consume, prep_workers=1, api_workers=1,
                               on_error=lambda j, e: {'verdict': 'uncertain', 'error': str(e)}))
        consume.assert_not_called()
        self.assertEqual(rows['bad']['verdict'], 'uncertain')

    def test_editor_preparation_failure_is_uncertain_and_no_api(self):
        review = mock.Mock()
        with mock.patch.object(ai_editor, '_review_media', side_effect=OSError('unreadable')):
            rows = dict(ai_editor._iter_review_round(['s'], {'s': {}}, Path('.'), review))
        review.assert_not_called()
        self.assertEqual(rows['s']['verdict'], 'uncertain')

    def test_distinct_candidates_refine_without_waiting_for_the_other_initial_review(self):
        from orchestrator.runtime import runtime_policy

        shots = {sid: {"shot_id": sid, "source_start": 0., "source_end": 4.}
                 for sid in ("fast", "slow")}
        refined = threading.Event()
        calls = {"fast": [], "slow": []}
        checkpoints = []

        def review(manifest, sentence, shot, directory, *, dense=False, prepared_media=None):
            sid = shot["shot_id"]
            phase = "guarded" if shot["source_start"] > 0 else "dense" if dense else "initial"
            calls[sid].append(phase)
            self.assertEqual(prepared_media, shot)
            if sid == "slow":
                self.assertTrue(refined.wait(3))
            elif phase == "dense":
                refined.set()
            start = 100_000 if sid == "fast" and phase != "guarded" else 600_000
            return {"shot_id": sid, "verdict": "matched", "source_identity": sid,
                    "supported_point_ids": ["p"], "scene_ids": [], "time_sensitive": False,
                    "evidence_intervals_us": [{"start": start, "end": 900_000}],
                    "dense_required": sid == "fast" and phase == "initial"}

        with mock.patch.object(runtime_policy, "load_policy",
                                return_value=runtime_policy.RuntimePolicy(prep_workers=2, api_workers=2)), \
                mock.patch.object(ai_editor, "_review_media", side_effect=lambda shot, *a, **k: shot), \
                mock.patch.object(ai_editor, "_review", side_effect=review):
            result = ai_editor._review_distinct_sources(
                {"head_trim_s": .3, "tail_trim_s": 0}, {"index": 1}, list(shots), shots, shots,
                Path("."), lambda sid, row: checkpoints.append((sid, row["dense_required"])))
        self.assertEqual(calls, {"fast": ["initial", "dense", "guarded"], "slow": ["initial"]})
        self.assertEqual(checkpoints, [("fast", True), ("slow", False)])
        self.assertEqual(result["fast"]["guarded_review_status"], "confirmed")
        self.assertEqual(result["fast"]["evidence_intervals_us"], [{"start": 600_000, "end": 900_000}])

    def test_editor_shares_the_old_barrier_when_source_content_cannot_be_distinguished(self):
        from orchestrator.vision import evidence_store

        left, right = "0" * 64, "1" * 64
        shots = {"a": {"video": "a", "prepared_source_sha256": left},
                 "b": {"video": "b", "prepared_source_sha256": right}}
        with mock.patch.object(evidence_store, "identity", side_effect={"a": left, "b": right}.get):
            self.assertEqual(ai_editor._verified_review_hashes(list(shots), shots), {left, right})
        with mock.patch.object(evidence_store, "identity", return_value=left):
            self.assertIsNone(ai_editor._verified_review_hashes(list(shots), shots))
        shots["b"]["prepared_source_sha256"] = left
        with mock.patch.object(evidence_store, "identity") as identity:
            self.assertIsNone(ai_editor._verified_review_hashes(list(shots), shots))
            identity.assert_not_called()

    def test_early_stop_reviews_overlap_verified_sources_within_the_current_round(self):
        from orchestrator.vision import evidence_store

        hashes = {sid: digit * 64 for sid, digit in zip("abc", "012")}
        shots = {sid: {"shot_id": sid, "video": sid, "prepared_source_sha256": sha,
                       "source_start": 0., "source_end": 4.}
                 for sid, sha in hashes.items()}
        sentence = {"index": 1, "kind": "selling_point", "text": "claim",
                    "selling_points": [{"id": "p", "text": "claim"}], "candidate_ids": list(shots)}

        def observe(sid):
            return {"shot_id": sid, "verdict": "matched", "supported_point_ids": ["p"]}

        def overlap(manifest, sentence, ids, shots, initial_shots, directory, checkpoint, **kwargs):
            completed = {sid: observe(sid) for sid in reversed(ids)}
            for sid, row in completed.items():
                checkpoint(sid, row)
            return completed

        with (TemporaryDirectory() as directory,
              mock.patch.object(ai_editor, "ROUND_SIZE", 2),
              mock.patch.object(ai_editor, "_cached_reviews_feasible", return_value=True),
              mock.patch.object(evidence_store, "identity", side_effect=hashes.__getitem__),
              mock.patch.object(ai_editor, "_review_distinct_sources", side_effect=overlap) as parallel,
              mock.patch.object(ai_editor, "_iter_review_round") as serial):
            for short_alternative in (False, True):
                with self.subTest(short_alternative=short_alternative):
                    parallel.reset_mock()
                    rows, coverage = ai_editor._review_pool(
                        {}, sentence, shots, Path(directory), {}, exhaustive=short_alternative,
                        stop_at_short_alternative=short_alternative)
                    self.assertEqual([r["shot_id"] for r in rows], ["a", "b"])
                    self.assertEqual(coverage["reason"], "READY")
                    self.assertFalse(coverage["exhausted"])
                    self.assertEqual(parallel.call_count, 1)
                    self.assertEqual(parallel.call_args.args[2], ["a", "b"])
            serial.assert_not_called()

            shots["b"]["prepared_source_sha256"] = hashes["a"]
            parallel.reset_mock()
            serial.side_effect = lambda ids, *args, **kwargs: [(sid, observe(sid)) for sid in ids]
            rows, coverage = ai_editor._review_pool({}, sentence, shots, Path(directory), {})
            self.assertEqual([r["shot_id"] for r in rows], ["a", "b"])
            self.assertEqual(coverage["reason"], "READY")
            self.assertEqual(serial.call_args.args[0], ["a", "b"])
            parallel.assert_not_called()

    def test_exhaustive_rounds_join_until_a_source_repeats_or_cannot_be_verified(self):
        from orchestrator.vision import evidence_store

        hashes = {sid: digit * 64 for sid, digit in zip("abcdefghij", "0123089967")}
        actual = {**hashes, "j": hashes["a"]}
        shots = {sid: {"video": sid, "prepared_source_sha256": sha} for sid, sha in hashes.items()}
        with (mock.patch.object(ai_editor, "ROUND_SIZE", 2),
              mock.patch.object(evidence_store, "identity", side_effect=actual.__getitem__)):
            rounds = list(ai_editor._join_required_review_rounds(list(shots), shots, {"d"}))
        self.assertEqual(rounds, [(0, ["a", "b", "c"], True), (4, ["e", "f"], True),
                                  (6, ["g", "h"], False), (8, ["i", "j"], False)])

    def test_required_review_resume_only_reuses_finished_reviews_with_current_proofs(self):
        for short_alternative in (False, True):
            with self.subTest(short_alternative=short_alternative):
                self._check_interrupted_review(short_alternative)

    def _check_interrupted_review(self, short_alternative):
        from orchestrator import ai_editor_contract as contract
        from orchestrator.runtime import runtime_policy
        from orchestrator.selection import evidence_recall

        with TemporaryDirectory() as directory:
            root = Path(directory)
            shots = {}
            for sid in ("a", "b"):
                source = root / f"{sid}.mp4"
                source.write_bytes(sid.encode())
                (root / f"{sid}.jpg").write_bytes(f"evidence-{sid}".encode())
                shots[sid] = {"shot_id": sid, "video": str(source), "source_start": 0.,
                              "source_end": 4., "prepared_source_sha256": contract.file_sha256(source)}
            (root / "b-initial.jpg").write_bytes(b"first look at b")
            sentence = {"index": 1, "text": "完整演示", "candidate_ids": list(shots),
                        "selling_points": [{"id": "p1"}]}
            manifest = {"category": "weipin"}
            active = threading.Event()
            record = ai_editor._RequiredReviewCheckpoint.record

            def confirm_recorded(progress, sid, result, proofs):
                record(progress, sid, result, proofs)
                active.set()

            def observed(manifest, sentence, shot, directory, *, dense=False, **kwargs):
                sid = shot["shot_id"]
                refine = sid == "b" and not dense
                sheet = str(root / ("b-initial.jpg" if refine else f"{sid}.jpg"))
                if (images := ai_editor._review_request_images.get()) is not None:
                    images[sheet] = contract.file_sha256(sheet)
                return {"shot_id": sid, "verdict": "uncertain" if refine else "mismatch",
                        "dense_required": refine,
                        "sheet": sheet,
                        "source_identity": contract.source_identity(shot["video"]),
                        "source_sha256": contract.file_sha256(shot["video"])}

            def interrupted(manifest, sentence, shot, directory, **kwargs):
                if shot["shot_id"] == "b":
                    self.assertTrue(active.wait(3))
                    raise RuntimeError("review interrupted")
                return observed(manifest, sentence, shot, directory, **kwargs)

            def run(binding):
                return ai_editor._review_pool(manifest, sentence, shots, root, {}, exhaustive=True,
                                             stop_at_short_alternative=short_alternative,
                                             resume_identity={"manifest_sha256": binding})

            lookup = mock.Mock(return_value=(None, None))
            with (mock.patch.object(runtime_policy, "load_policy",
                                    return_value=runtime_policy.RuntimePolicy(prep_workers=2, api_workers=2)),
                  mock.patch.object(evidence_recall, "_eligible", return_value=short_alternative),
                  mock.patch.object(evidence_recall, "inspect", new=lookup),
                  mock.patch.object(ai_editor._RequiredReviewCheckpoint, "record", new=confirm_recorded),
                  mock.patch.object(ai_editor, "_review_media", return_value={}),
                  mock.patch.object(ai_editor, "_review", side_effect=interrupted)):
                with self.assertRaisesRegex(RuntimeError, "review interrupted"):
                    run("frozen")
            self.assertEqual(lookup.call_count, len(shots) if short_alternative else 0)
            lookup.reset_mock()
            with (mock.patch.object(ai_editor, "_review_media", return_value={}),
                  mock.patch.object(evidence_recall, "_eligible", return_value=short_alternative),
                  mock.patch.object(evidence_recall, "inspect", new=lookup),
                  mock.patch.object(ai_editor, "_review", side_effect=observed) as review):
                resumed = run("frozen")
                self.assertEqual([call.args[2]["shot_id"] for call in review.call_args_list], ["b", "b"])
                lookup.assert_not_called()
                self.assertEqual([row["shot_id"] for row in resumed[0]], ["a", "b"])
                self.assertEqual(resumed[1]["reason"], "NO_SUPPORT_AFTER_REVIEW")
                (root / "a.jpg").write_bytes(b"updated evidence")
                review.reset_mock()
                self.assertEqual(run("frozen"), resumed)
                self.assertEqual([call.args[2]["shot_id"] for call in review.call_args_list], ["a"])
                (root / "b-initial.jpg").write_bytes(b"updated earlier evidence")
                review.reset_mock()
                self.assertEqual(run("frozen"), resumed)
                self.assertEqual([call.args[2]["shot_id"] for call in review.call_args_list], ["b", "b"])
                review.reset_mock()
                self.assertEqual(run("different normalized input"), resumed)
                self.assertEqual({call.args[2]["shot_id"] for call in review.call_args_list}, {"a", "b"})

    def test_completion_order_preserves_job_identity(self):
        result = dict(iter_ready([3, 2, 1], lambda j: None, lambda j: j * 10,
                                prep_workers=2, api_workers=2, on_error=lambda j, e: None))
        self.assertEqual(result, {1: 10, 2: 20, 3: 30})

    def test_invalid_workers_fail_and_empty_input_finishes(self):
        with self.assertRaises(ValueError):
            list(iter_ready([], None, None, prep_workers=0, api_workers=1, on_error=None))
        self.assertEqual(list(iter_ready([], None, None, prep_workers=1, api_workers=1,
                                       on_error=None)), [])
