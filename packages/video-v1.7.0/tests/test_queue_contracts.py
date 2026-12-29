from __future__ import annotations

import copy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.queueing import contracts


class QueueContractTests(unittest.TestCase):
    def test_nonretryable_stage_failure_survives_draft_log_paths(self):
        for kind, code in (("timing", "TIMING_INFEASIBLE"), ("semantic", "EXPERIMENT_GROUP_UNCONFIRMED"),
                           ("vision", "VISION_CALL_FAILED")):
            with self.subTest(kind=kind):
                result = contracts.batch_result_contract("ERROR", pipeline_version="test-runtime", run_id="r",
                    failures=[{"type": "transient", "draft": "example", "message": "build rc=1 log=draft.log timeout",
                               "retryable": False, "resume_stage": "semantic_match",
                               "failure_class": kind, "failure_code": code}])
                self.assertEqual((result["failure_class"], result["failure_code"]), (kind, code))
                self.assertFalse(result["retryable"])
                self.assertFalse(result["safe_to_continue"])

    def test_structured_failure_does_not_override_changed_source_guard(self):
        result = contracts.batch_result_contract("ERROR", pipeline_version="test-runtime", run_id="r",
            failures=[{"message": "MATERIAL_SOURCE_CHANGED_DURING_PREPARATION timeout", "retryable": True,
                       "resume_stage": "semantic_match", "failure_class": "vision", "failure_code": "VISION_CALL_FAILED"}])
        self.assertEqual(result["failure_code"], "MATERIAL_DURATION_UNAVAILABLE")
        self.assertFalse(result["retryable"])

    def test_network_retry_does_not_certify_task(self):
        result = contracts.batch_result_contract(
            "ERROR", pipeline_version="test-runtime", run_id="run-test",
            failures=[{"type": "transient", "error": "VISION_CALL_FAILED 503 network timeout"}])
        self.assertEqual(result["terminal_state"], "ERROR")
        self.assertEqual(result["failure_class"], "vision")
        self.assertTrue(result["retryable"])
        self.assertFalse(result["safe_to_continue"])

    def test_preview_and_partial_never_become_success(self):
        for status in ("PREVIEW_READY", "PARTIAL"):
            with self.subTest(status=status):
                result = contracts.batch_result_contract(
                    status, pipeline_version="test-runtime", run_id="run-test")
                self.assertEqual(result["pipeline_version"], "test-runtime")
                self.assertEqual(result["terminal_state"], "UNCERTIFIED")
                self.assertEqual(result["next_action"], "manual_review")
                self.assertFalse(result["safe_to_continue"])

    def test_deterministic_visual_failure_requires_review(self):
        result = contracts.batch_result_contract(
            "ERROR", pipeline_version="test-runtime", run_id="run-test",
            error="VISUAL_MATCH_BLOCKED: missing evidence")
        self.assertEqual(result["terminal_state"], "BLOCKED")
        self.assertEqual(result["failure_class"], "semantic")
        self.assertFalse(result["retryable"])
        self.assertFalse(result["safe_to_continue"])

    def test_fixed_input_change_cannot_retry_as_a_new_build(self):
        for reason in ("FIXED_NARRATION_CHANGED_DURING_BUILD", "SELECTION_AUDIO_CHANGED",
                       "BGM_CHANGED_DURING_BUILD", "BGM_SOURCE_AUDIO_INVALID", "MATERIAL_SOURCE_LIST_INVALID"):
            with self.subTest(reason=reason):
                result = contracts.batch_result_contract("ERROR", pipeline_version="test-runtime", run_id="run-test",
                    failures=[{"type": "transient", "message": reason + " network timeout"}])
                self.assertEqual(result["failure_class"], "environment")
                self.assertFalse(result["retryable"])

    def test_unconfirmed_material_bound_is_a_deterministic_environment_block(self):
        for reason in ("MATERIAL_DURATION_BOUND_UNCONFIRMED", "MATERIAL_DURATION_PROBE_FAILED",
                       "MATERIAL_DURATION_PROBE_REQUIRED", "MATERIAL_DURATION_RECHECK_FAILED",
                       "MATERIAL_GEOMETRY_REQUIRES_REANALYSIS", "MATERIAL_SOURCE_CHANGED_DURING_PREPARATION"):
            with self.subTest(reason=reason):
                message = reason + " SHOT_MATCH_BLOCKED network timeout"
                result = contracts.batch_result_contract("ERROR", pipeline_version="test-runtime", run_id="run-test",
                    failures=[{"type": "transient", "message": message}])
                self.assertEqual((result["terminal_state"], result["failure_class"], result["failure_code"]),
                                 ("BLOCKED", "environment", "MATERIAL_DURATION_UNAVAILABLE"))
                self.assertFalse(result["retryable"])

    def test_queue_target_requires_unique_record_and_does_not_mutate(self):
        queue = [{"record_id": "first"}, {"record_id": "second"}]
        original = copy.deepcopy(queue)
        selected = contracts.select_queue_for_single_run(
            queue, record_id="second", force_rebuild=True)
        self.assertEqual(selected, [{"record_id": "second", "force_rebuild": True}])
        self.assertEqual(queue, original)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            contracts.select_queue_for_single_run(
                [{"record_id": "same"}, {"record_id": "same"}], record_id="same")
        with self.assertRaisesRegex(ValueError, "exact record_id"):
            contracts.select_queue_for_single_run(queue, force_rebuild=True)

    def test_partial_resume_is_explicit_input(self):
        selected = contracts.select_queue_for_single_run(
            [{"record_id": "first", "retry_error": True}],
            record_id="first", force_rebuild=True, resume_partial=True)
        self.assertEqual(selected, [{"record_id": "first", "retry_error": False,
                                     "force_rebuild": False, "retry_deferred": True}])

    def test_explicit_bgm_input_never_turns_into_random_selection(self):
        self.assertEqual(contracts.meeting_bgm_spec("song-id"), {"music_id": "song-id"})
        self.assertEqual(contracts.meeting_bgm_spec(r"C:\audio\song.mp3"),
                         {"path": r"C:\audio\song.mp3"})
        value = {"music_id": "song-id"}
        self.assertEqual(contracts.meeting_bgm_spec(value), value)
        self.assertIsNot(contracts.meeting_bgm_spec(value), value)


if __name__ == "__main__":
    unittest.main()
