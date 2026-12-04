from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tools.acceptance import catalog_cut_qc as qc


def dense(lift, result, press=(10, 11)):
    frames = {"pour": [0, 1], "absorb": [5, 6, 7], "press": list(press),
              "lift": list(lift), "result": list(result)}
    return {"same_experiment": True, "tissue_outcome": "clean", "checks": [
        {"kind": kind, "frames": frames[kind], "observation": "可见测试帧"} for kind in qc.PHASES]}


def review():
    return {"verdict": "complete", "same_experiment": True, "tissue_outcome": "clean",
            "observation": "完整实验", "phases": [{"kind": kind, "start_s": i * .2,
            "end_s": (i + 1) * .2, "observation": "可见"} for i, kind in enumerate(qc.PHASES)]}


class DenseOverlapTests(TestCase):
    def test_lift_and_result_need_distinct_ordered_observations(self):
        earlier = review()
        ambiguous = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
        self.assertTrue(qc._dense_pass_legacy(ambiguous, earlier, ["不会反渗"]))
        self.assertFalse(qc._dense_pass(ambiguous, earlier, ["不会反渗"]))
        self.assertTrue(qc._dense_overlap_conflict(ambiguous, earlier, ["不会反渗"]))
        separate = dense([12, 13], [14, 15, 16, 17, 18])
        self.assertTrue(qc._dense_pass(separate, earlier, ["不会反渗"]))
        only_one_early = dense([13, 14, 15, 16, 17, 18], [14, 15, 16, 17, 18])
        self.assertFalse(qc._dense_pass(only_one_early, earlier, ["不会反渗"]))
        self.assertTrue(qc._dense_pass(dense([12, 13], [14, 15, 16, 17, 18], press=(11, 12)),
                                       earlier, ["不会反渗"]))
        self.assertFalse(qc._dense_pass(dense([12, 13], [14, 15, 16, 17, 18], press=(12, 13)),
                                        earlier, ["不会反渗"]))
        self.assertFalse(qc._dense_pass(dense(range(15, 30), range(25, 40), press=range(14, 26)),
                                        earlier, ["不会反渗"]))

    def test_overlap_rereview_preserves_original_and_keeps_unknown_when_still_ambiguous(self):
        initial = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
        result = {"review": review(), "frame_review": deepcopy(initial), "dense_mapping": {},
                  "calls": ["video-review", "dense-review"], "status": "PASS"}
        scope = {"texts": ["不会反渗"]}
        names = [f"overlap-stage-{kind}" for kind in qc.PHASES]
        with mock.patch.object(qc, "_overlap_stage_review", return_value=(deepcopy(initial), names)) as staged:
            updated = qc._attach_overlap_review(scope, Path("."), Path("actual-cut.mp4"), result)
        staged.assert_called_once()
        self.assertEqual(updated["initial_frame_review"], initial)
        self.assertEqual(updated["calls"], ["video-review", "dense-review", *names])
        self.assertEqual(updated["status"], "UNCERTIFIED")

    def test_cached_valid_old_answer_is_preserved_and_rechecked_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp); scope = {"kind": "group", "texts": ["不会反渗"]}
            directory = root / qc._digest(scope); directory.mkdir()
            initial = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
            saved = {"scope": scope, "key": qc._digest(scope), "review": review(),
                     "frame_review": initial, "dense_mapping": {"phases": {}}, "video_file": "actual-cut.mp4",
                     "calls": ["video-review", "dense-review"], "status": "PASS"}
            qc._write(directory / "unit.json", saved)
            corrected = dense([12, 13], [14, 15, 16, 17, 18])
            names = [f"overlap-stage-{kind}" for kind in qc.PHASES]
            with mock.patch.object(qc, "_ensure_render", return_value={}), \
                 mock.patch.object(qc, "_verify_unit", return_value=True), \
                 mock.patch.object(qc, "_overlap_stage_review", return_value=(corrected, names)) as staged:
                first = qc._review_locked(scope, root)
                second = qc._review_locked(scope, root)
            staged.assert_called_once()
            self.assertEqual(first["status"], "PASS")
            self.assertEqual(second["initial_frame_review"], initial)
            self.assertEqual(qc._read(directory / "pre-overlap.unit.json"), saved)

    def test_cached_staged_answer_changes_status_without_new_calls(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp); scope = {"kind": "group", "texts": ["不会反渗"]}
            directory = root / qc._digest(scope); directory.mkdir()
            initial = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
            corrected = dense([12, 13], [14, 15, 16, 17, 18], press=(11, 12))
            saved = {"scope": scope, "key": qc._digest(scope), "review": review(),
                     "initial_frame_review": initial, "frame_review": corrected,
                     "dense_mapping": {"phases": {}}, "video_file": "actual-cut.mp4",
                     "calls": ["video-review", "dense-review", *[f"overlap-stage-{k}" for k in qc.PHASES]],
                     "status": "UNCERTIFIED"}
            qc._write(directory / "unit.json", saved)
            with mock.patch.object(qc, "_ensure_render", return_value={}), \
                 mock.patch.object(qc, "_verify_unit", return_value=True), \
                 mock.patch.object(qc, "_overlap_stage_review") as staged:
                updated = qc._review_locked(scope, root)
            staged.assert_not_called()
            self.assertEqual(updated["status"], "PASS")
            old_files = list(directory.glob("prior-status-*.unit.json"))
            self.assertEqual(len(old_files), 1)
            self.assertEqual(qc._read(old_files[0]), saved)

    def test_cached_fallback_stages_with_overlap_get_one_bounded_rereview(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp); scope = {"kind": "group", "texts": ["不会反渗"]}
            directory = root / qc._digest(scope); directory.mkdir()
            initial = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
            saved = {"scope": scope, "key": qc._digest(scope), "review": review(),
                     "frame_review": initial, "dense_mapping": {"phases": {}}, "video_file": "actual-cut.mp4",
                     "calls": ["video-review", "dense-review", *[f"stage-{k}" for k in qc.PHASES]],
                     "status": "UNCERTIFIED"}
            qc._write(directory / "unit.json", saved)
            corrected = dense([12, 13], [14, 15, 16, 17, 18])
            names = [f"overlap-stage-{kind}" for kind in qc.PHASES]
            with mock.patch.object(qc, "_ensure_render", return_value={}), \
                 mock.patch.object(qc, "_verify_unit", return_value=True), \
                 mock.patch.object(qc, "_overlap_stage_review", return_value=(corrected, names)) as staged:
                first = qc._review_locked(scope, root)
                second = qc._review_locked(scope, root)
            staged.assert_called_once()
            self.assertEqual(first["status"], "PASS")
            self.assertEqual(second["initial_frame_review"], initial)
            self.assertEqual(qc._read(directory / "pre-overlap.unit.json"), saved)

    def test_readback_verifies_original_and_all_rereview_requests(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            scope = {"schema": qc.SCHEMA, "model": qc.MODEL, "kind": "group",
                     "texts": ["不会反渗"], "start": 0, "end": 3_000_000}
            key = qc._digest(scope); directory = root / key; directory.mkdir()
            video = directory / "actual-cut.mp4"; video.write_bytes(b"video")
            video.with_suffix(".render.json").write_text("{}", encoding="utf-8")
            (directory / "video-review.request.json").write_text("{}", encoding="utf-8")
            initial = dense([12, 13, 14, 15, 16], [12, 13, 14, 15, 16])
            revised = dense([12, 13], [14, 15, 16, 17, 18])
            for answer in (initial, revised):
                for row in answer["checks"]:
                    row["tissue_outcome"] = "clean" if row["kind"] == "result" else "uncertain"
            mapping = {"phases": {kind: [{"index": i} for i in range(30)] for kind in qc.PHASES}}
            unit = {"scope": scope, "key": key, "review": review(), "frame_review": revised,
                    "initial_frame_review": initial, "dense_mapping": mapping, "video_file": video.name,
                    "video_sha256": qc._file_hash(video), "status": "PASS",
                    "calls": ["video-review", "dense-review", *[f"overlap-stage-{k}" for k in qc.PHASES]]}
            responses = {row["kind"]: row for row in revised["checks"]}
            prior_responses = {row["kind"]: row for row in initial["checks"]}
            def verified_call(_directory, name, **_kwargs):
                if name == "video-review":
                    return unit["review"]
                if name.startswith("overlap-stage-"):
                    return responses[name.removeprefix("overlap-stage-")]
                return prior_responses[name.removeprefix("stage-")]
            with mock.patch.object(qc, "_probe_video", return_value={}), \
                 mock.patch.object(qc, "_render_proof_valid", return_value=True), \
                 mock.patch.object(qc, "_dense_mapping_valid", return_value=True), \
                 mock.patch.object(qc, "_verify_multi", return_value=initial), \
                 mock.patch.object(qc, "_verify_call", side_effect=verified_call):
                self.assertTrue(qc._verify_unit(unit, root))
                tampered = deepcopy(unit); tampered["initial_frame_review"]["tissue_outcome"] = "stained"
                self.assertFalse(qc._verify_unit(tampered, root))
                legacy = deepcopy(unit)
                legacy.pop("initial_frame_review")
                legacy["frame_review"] = initial
                legacy["calls"] = ["video-review", "dense-review"]
                self.assertFalse(qc._verify_unit(legacy, root))
                self.assertTrue(qc._verify_unit(legacy, root, allow_legacy_dense_status=True))
                fallback = deepcopy(unit)
                fallback["calls"] = ["video-review", "dense-review", *[f"stage-{k}" for k in qc.PHASES],
                                     *[f"overlap-stage-{k}" for k in qc.PHASES]]
                with mock.patch.object(qc, "_verify_failed_multi", return_value=True):
                    self.assertTrue(qc._verify_unit(fallback, root))
                    tampered_fallback = deepcopy(fallback)
                    tampered_fallback["initial_frame_review"]["checks"][0]["observation"] = "改写过"
                    self.assertFalse(qc._verify_unit(tampered_fallback, root))
                with mock.patch.object(qc, "_verify_failed_multi", return_value=False):
                    self.assertFalse(qc._verify_unit(fallback, root))
