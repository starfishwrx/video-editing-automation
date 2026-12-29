from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tools.acceptance import catalog_cut_qc as qc, catalog_native_frames as native


class NativeFrameTests(TestCase):
    def setUp(self):
        self.answer = dict(same_experiment=True, tissue_outcome="clean", observation="同片提纸后结果",
                           phases=dict(pour=[0, 4], absorb=[3, 11], press=[12, 13],
                                       lift=[14, 15], result=[16, 30]))
        self.ids = list(range(31))

    def test_eighth_page_keeps_all_real_frames_and_rejects_overflow(self):
        self.assertEqual(native.MAX_FRAMES, 8 * native.CELLS)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = dict(frames=234, fps=30)
            with mock.patch.object(native, "sheets", return_value=([b"page"] * 8, list(range(234)))) as sheets, \
                    mock.patch.object(qc, "_call_multi", return_value=self.answer) as call, \
                    mock.patch.dict("os.environ", JY_CATALOG_VERIFIED_PLAN_ROOT=""):
                unit = dict(status="UNCERTIFIED", calls=[])
                got = qc._native_review(unit, root, root/"actual-cut.mp4", probe)
                self.assertEqual(got["status"], "PASS")
                self.assertEqual(len(call.call_args.args[2]), 8)
                self.assertIn("F233", call.call_args.args[3])
                for blocked in [dict(probe, fps=25), dict(probe, frames=241)]:
                    self.assertEqual(qc._native_review(unit, root, root/"actual-cut.mp4", blocked), unit)
                sheets.assert_called_once()
                call.assert_called_once()

    def test_native_archive_requires_identical_prior_pages_endpoint_and_unspent_request(self):
        with TemporaryDirectory() as tmp, mock.patch.dict("os.environ", JY_CATALOG_VERIFIED_PLAN_ROOT=tmp):
            directory = Path(tmp)/"cache"
            other = Path(tmp)/"native-cache"
            directory.mkdir()
            other.mkdir()
            page = directory/"frame.jpg"
            page.write_bytes(b"page")
            (other/page.name).write_bytes(b"page")
            unit = dict(scope=dict(kind="group"), status="UNCERTIFIED")
            qc._write(other/"pre-native.unit.json", unit)
            qc._write(other/"native-review.request.json", dict(endpoint="model"))
            qc._write(other/"native-review.call.json", dict(attempts=1, attempt_limit=2, history=[{}]))
            def read(prior=unit):
                return qc._native_archive(prior, directory, "native-review", [page], "prompt", 31)
            with mock.patch.object(qc, "_settings", return_value=dict(endpoint="model")), \
                    mock.patch.object(qc, "_verify_multi", return_value=self.answer) as verify:
                self.assertEqual(read(), self.answer)
                verify.assert_called_once()
                with self.assertRaisesRegex(ValueError, "MISMATCH"):
                    read(dict(unit, status="FAIL"))
                with mock.patch.object(qc, "_settings", return_value=dict(endpoint="other")):
                    with self.assertRaisesRegex(ValueError, "MISMATCH"):
                        read()
                page.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "MISMATCH"):
                    read()
                qc._write(directory/"native-review.call.json", dict(status="failed"))
                self.assertIsNone(read())

    def test_order_real_duration_and_uniqueness(self):
        self.assertTrue(native.passes(self.answer, self.ids))
        for field, pair in [("absorb", [3, 10]), ("lift", [14, 14]), ("press", [9, 13]),
                            ("lift", [13, 14]), ("lift", [15, 16]), ("result", [16, 29]),
                            ("pour", [False, 1]), ("press", [-1, 1]), ("result", [16, 31]),
                            *[(k, None) for k in native.KINDS]]:
            answer = deepcopy(self.answer)
            answer["phases"][field] = pair
            self.assertFalse(native.passes(answer, self.ids), (field, pair))
        for change in (dict(same_experiment=False), dict(tissue_outcome="uncertain"),
                       dict(tissue_outcome="stained"), dict(observation="")):
            self.assertFalse(native.passes(dict(self.answer, **change), self.ids))
        for first, second in ((0, 1), (8, 10), (14, 15), (16, 30), (13, 23)):
            ids = self.ids.copy()
            ids[second] = ids[first]
            self.assertFalse(native.passes(self.answer, ids))

    def test_overlap_can_only_use_one_unused_attempt(self):
        first = deepcopy(self.answer)
        first["phases"]["lift"] = [14, 28]
        self.assertFalse(native.passes(first, self.ids))
        self.assertTrue(native.overlap(first))
        self.assertFalse(native.overlap(dict(first, same_experiment=False)))
        self.assertFalse(native.overlap(dict(first, tissue_outcome="uncertain")))
        self.assertFalse(native.overlap(dict(first, phases=dict(first["phases"], absorb=None))))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            unit = dict(video_file="actual-cut.mp4", calls=["native-review"], native_review=first)
            (root / "native-review-0.jpg").write_bytes(b"page")
            receipt = dict(status="success", attempts=1, history=[{}], attempt_limit=2)
            qc._write(root / "native-review.call.json", receipt)
            qc._write(root / "native-boundary.call.json", dict(receipt, attempt_limit=1))
            with mock.patch.object(native, "sheets", return_value=([b"page"], self.ids)), \
                 mock.patch.object(qc, "_probe_video", return_value={"frames": 31}), \
                 mock.patch.object(qc, "_verify_multi", return_value=self.answer), \
                 mock.patch.object(qc, "_call_multi", return_value=self.answer) as call:
                fixed = qc._resolve_native_boundary(unit, root)
                self.assertEqual(fixed["initial_native_review"], first)
                self.assertEqual(fixed["status"], "PASS")
                self.assertEqual(call.call_args.kwargs["max_attempts"], 1)
                self.assertEqual(qc._resolve_native_boundary(unit, root, verify=True), fixed)
                self.assertIs(qc._resolve_native_boundary(fixed, root), fixed)
                qc._write(root / "native-review.call.json", dict(receipt, attempts=2, history=[{}, {}]))
                self.assertIs(qc._resolve_native_boundary(unit, root), unit)
                call.assert_called_once()

    def test_exhausted_native_response_keeps_prior_and_blocks_pass(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            unit = dict(status="UNCERTIFIED", calls=["video-review", "dense-review"], review={"verdict": "complete"})
            video = directory / "actual-cut.mp4"
            probe = dict(frames=31, fps=30)
            with mock.patch.object(native, "sheets", return_value=([b"page"], self.ids)), \
                 mock.patch.object(qc, "_verify_failed_multi", return_value=True) as ledger, \
                 mock.patch.object(qc, "_call_multi", side_effect=ValueError("QWEN_REQUEST_FAILED:SCHEMA_INVALID")) as call:
                result = qc._native_review(unit, directory, video, probe)
                self.assertIsNone(result["native_review"])
                self.assertEqual(result["review"], unit["review"])
                self.assertEqual(result["status"], "UNCERTIFIED")
                self.assertEqual(qc._native_review(unit, directory, video, probe, verify=True), result)
                self.assertIs(qc._resolve_native_boundary(result, directory), result)
                call.assert_called_once()
                ledger.return_value = False
                with self.assertRaises(ValueError):
                    qc._native_review(unit, directory, video, probe)

    def test_duplicate_ten_fps_samples_do_not_establish_duration(self):
        labels = [[0, 1], [2, 3, 4], [5, 6], [7, 8], [9, 10, 11, 12, 13]]
        dense = dict(same_experiment=True, tissue_outcome="clean",
                     checks=[dict(kind=k, frames=v) for k, v in zip(native.KINDS, labels)])
        samples = [dict(index=i, sha256=str(i)) for i in range(14)]
        mapping = {"phases": {"pour": samples, "press": samples}}
        self.assertTrue(qc._dense_pass(dense, dense, [], mapping))
        samples[-1]["sha256"] = "12"
        self.assertFalse(qc._dense_pass(dense, dense, [], mapping))

    def test_rereview_cannot_override_missing_or_conflicting_evidence(self):
        video = dict(same_experiment=True, tissue_outcome="clean", verdict="complete",
                     phases=[dict(kind=k) for k in native.KINDS])
        dense = dict(same_experiment=True, tissue_outcome="clean",
                     checks=[dict(kind=k, frames=[i]) for i, k in enumerate(native.KINDS)])
        unit = dict(status="UNCERTIFIED", scope={"kind": "group", "texts": ["不反渗"]},
                    review=video, dense_mapping={"fps": 10}, frame_review=dense)
        self.assertTrue(qc._native_candidate(unit))
        for change in (dict(review=dict(video, verdict="incomplete")), dict(status="FAIL"),
                       dict(initial_frame_review=dict(dense, same_experiment=False)),
                       dict(frame_review=dict(dense, tissue_outcome="stained")), dict(native_review=self.answer)):
            self.assertFalse(qc._native_candidate(dict(unit, **change)))
        dense["checks"][-1]["frames"] = []
        self.assertFalse(qc._native_candidate(unit))

    def test_readback_binds_original_and_new_call_and_images(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            scope = dict(kind="group", schema=qc.SCHEMA, model=qc.MODEL, texts=["不反渗"])
            key = qc._digest(scope)
            directory = root / key
            directory.mkdir()
            video = directory / "actual-cut.mp4"
            video.write_bytes(b"cut")
            qc._write(video.with_suffix(".render.json"), {})
            prior = dict(scope=scope, key=key, video_file=video.name, video_sha256=qc._file_hash(video),
                         status="UNCERTIFIED", calls=["video-review", "dense-review"])
            probe = dict(frames=31, fps=30)
            verify = qc._verify_unit
            qc._write(directory / "pre-native.unit.json", prior)
            with mock.patch.object(native, "sheets", return_value=([b"page"], self.ids)), \
                 mock.patch.object(qc, "_call_multi", return_value=self.answer), \
                 mock.patch.object(qc, "_verify_multi", return_value=self.answer), \
                 mock.patch.object(qc, "_probe_video", return_value=probe), \
                 mock.patch.object(qc, "_render_proof_valid", return_value=True), \
                 mock.patch.object(qc, "_native_candidate", return_value=True), \
                 mock.patch.object(qc, "_verify_unit", return_value=True) as original:
                result = qc._native_review(prior, directory, video, probe)
                self.assertEqual(result["status"], "PASS")
                self.assertTrue(verify(result, root))
                self.assertFalse(verify(dict(result, calls=prior["calls"]), root))
                self.assertFalse(verify(dict(result, native_review={}), root))
                original.return_value = False
                self.assertFalse(verify(result, root))
                original.return_value = True
                (directory / "native-review-0.jpg").write_bytes(b"tampered")
                self.assertFalse(verify(result, root))
