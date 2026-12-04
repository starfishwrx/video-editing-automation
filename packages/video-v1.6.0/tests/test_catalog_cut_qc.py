import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools.acceptance import catalog_cut_qc as qc


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class CatalogCutQcTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.draft = self.root / "draft"
        self.draft.mkdir()
        self.media = [self.root / "first.mp4", self.root / "second.mp4", self.root / "voice.wav"]
        for i, path in enumerate(self.media):
            path.write_bytes(bytes([i + 1]) * 40)
        tracks = [
            {"name": "Video", "type": "video", "segments": [
                {"material_id": "v1", "target_timerange": {"start": 0, "duration": 1000000},
                 "source_timerange": {"start": 0, "duration": 1000000}},
                {"material_id": "v2", "target_timerange": {"start": 1000000, "duration": 1000000},
                 "source_timerange": {"start": 0, "duration": 1000000}}]},
            {"name": "Narration", "type": "audio", "segments": [
                {"material_id": "a", "target_timerange": {"start": 0, "duration": 2000000}}]},
            {"name": "Subtitles", "type": "text", "segments": [
                {"material_id": "t1", "target_timerange": {"start": 0, "duration": 1000000}},
                {"material_id": "t2", "target_timerange": {"start": 1000000, "duration": 1000000}}]},
        ]
        materials = {"videos": [{"id": "v1", "path": str(self.media[0])}, {"id": "v2", "path": str(self.media[1])}],
                     "audios": [{"id": "a", "path": str(self.media[2])}],
                     "texts": [{"id": "t1", "content": json.dumps({"text": "同款产品"})},
                               {"id": "t2", "content": json.dumps({"text": "趁活动囤"})}], "speeds": []}
        save(self.draft / "draft_info.json", {"id": "synthetic", "tracks": tracks, "materials": materials})
        self.task = {"script": "同款产品，趁活动囤。", "product": "示例"}
        self.report_dir = self.root / "work" / "one" / "report" / "draft"
        self.calls = []

    def fake_post(self, url, key, body, output, **kwargs):
        content = body["messages"][0]["content"]
        prompt = content[-1]["text"]
        self.calls.append(prompt)
        if "标注每句" in prompt:
            result = {"roles": [{"index": i, "role": "other", "reason": "一般介绍"} for i in (1, 2)]}
        else:
            result = {"verdict": "fail" if "趁活动囤" in prompt else "pass",
                      "kind": "cta" if "趁活动囤" in prompt else "experience",
                      "observed": "实际画面示例", "reason": "合成测试", "evidence": "display",
                      "supported_selling_points": [], "uncovered_selling_points": []}
        assert kwargs["validator"](result)
        output = Path(output)
        output.write_text("说明：\n```json\n" + json.dumps(result, ensure_ascii=False) + "\n```", encoding="utf-8")
        save(output.with_suffix(".call.json"), {"status": "success", "identity": qc.vision_client._identity(url, body),
                                               "history": [{"http_status": 200, "ok": True}]})
        return SimpleNamespace(ok=True)

    @staticmethod
    def fake_render(scope, output):
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(qc._digest(scope).encode())

    @staticmethod
    def fake_ensure(scope, directory, video):
        if not video.exists():
            CatalogCutQcTests.fake_render(scope, video)
        save(directory / "actual-cut.render.json", {"synthetic": True})

    @staticmethod
    def fake_short_sheet(directory, video, scope):
        count, raw_count = 12, 10
        for i in range(raw_count):
            (directory / f"short-frame-{i:03d}.jpg").write_bytes(bytes([i]))
        sheet = directory / "short-sheet.jpg"
        sheet.write_bytes(b"synthetic sheet")
        frames = []
        for i in range(count):
            index = round(i * (raw_count - 1) / (count - 1))
            path = directory / f"short-frame-{index:03d}.jpg"
            frames.append({"number": i + 1, "frame_index": index, "frame_count": raw_count,
                           "time_s": index / 10, "file": path.name, "sha256": qc._file_hash(path)})
        return sheet, frames

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 1))
    def test_current_evidence_bound_and_fail_is_not_reasked(self):
        with mock.patch.object(qc, "_settings", return_value={"endpoint": "https://example.test", "key": "synthetic", "model": qc.MODEL}), \
             mock.patch.object(qc, "_render", side_effect=self.fake_render), \
             mock.patch.object(qc, "_ensure_render", side_effect=self.fake_ensure), \
             mock.patch.object(qc, "_render_proof_valid", return_value=True), \
             mock.patch.object(qc, "_probe_video", return_value={"frames": 10, "duration": 1, "fps": 10}), \
             mock.patch.object(qc, "_short_sheet", side_effect=self.fake_short_sheet), \
             mock.patch.object(qc.vision_client, "post_chat", side_effect=self.fake_post):
            first = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(first["status"], "FAIL")
            self.assertEqual(qc.report_status(first, draft=self.draft, task=self.task, report_dir=self.report_dir), "FAIL")
            with mock.patch.dict(os.environ, {"JY_CATALOG_QC_WORKERS": "invalid"}):
                self.assertEqual(qc.report_status(first, draft=self.draft, task=self.task, report_dir=self.report_dir), "FAIL")

            def invalid_then_timeout(unit, cache_root):
                if unit == first["sentences"][0]:
                    return False
                raise subprocess.TimeoutExpired("ffprobe", 45)

            with mock.patch.object(qc, "_verify_unit", side_effect=invalid_then_timeout):
                self.assertEqual(qc.report_status(first, draft=self.draft, task=self.task,
                                                  report_dir=self.report_dir), "UNCERTIFIED")
            self.assertEqual(len(self.calls), 3)
            plan = {"roles": first["group_roles"], "groups": first["group_coverage"]}
            with mock.patch.object(qc, "_semantic_plan", return_value=plan):
                second = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(second["status"], "FAIL")
            self.assertEqual(len(self.calls), 3)
            self.media[0].write_bytes(b"edited-media")
            self.assertEqual(qc.report_status(first, draft=self.draft, task=self.task, report_dir=self.report_dir), "UNCERTIFIED")
            with mock.patch.object(qc, "_semantic_plan", return_value=plan):
                changed = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(len(self.calls), 4)
            self.assertEqual(changed["status"], "FAIL")
            changed["status"] = "PASS"
            self.assertEqual(qc.report_status(changed, draft=self.draft, task=self.task, report_dir=self.report_dir), "UNCERTIFIED")

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 1))
    def test_cached_review_rechecks_same_size_and_mtime_media(self):
        probe = {"frames": 10, "duration": 1, "fps": 10}

        def validate(scope, video):
            return {"schema": "catalog-render-validation-v1", "scope_sha256": qc._digest(scope),
                    "video_sha256": qc._file_hash(video), "output": probe, "window_frames": [10]}

        with mock.patch.object(qc, "_settings", return_value={"endpoint": "https://example.test", "key": "synthetic", "model": qc.MODEL}), \
             mock.patch.object(qc, "_render", side_effect=self.fake_render), \
             mock.patch.object(qc, "_validate_render", side_effect=validate), \
             mock.patch.object(qc, "_probe_video", return_value=probe), \
             mock.patch.object(qc, "_short_sheet", side_effect=self.fake_short_sheet), \
             mock.patch.object(qc.vision_client, "post_chat", side_effect=self.fake_post):
            report = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(qc.report_status(report, draft=self.draft, task=self.task, report_dir=self.report_dir), "FAIL")
            unit = report["sentences"][0]
            video = self.report_dir.parent.parent / "catalog_cut_cache" / unit["key"] / unit["video_file"]
            before = video.stat()
            video.write_bytes(b"x" * before.st_size)
            os.utime(video, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(video.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(qc.report_status(report, draft=self.draft, task=self.task, report_dir=self.report_dir), "UNCERTIFIED")

    def test_short_frame_references_are_each_checked_and_fresh(self):
        video = self.root / "actual-cut.mp4"
        video.write_bytes(b"synthetic")
        _, frames = self.fake_short_sheet(self.root, video, {"kind": "sentence"})
        probe = {"frames": 10, "duration": 1, "fps": 10}
        with mock.patch.object(qc, "_file_hash", wraps=qc._file_hash) as hasher:
            self.assertTrue(qc._short_frames_valid(frames, self.root, video, probe=probe))
            self.assertEqual(hasher.call_count, len(frames))
        group_frames = []
        for i in range(20):
            index = round(i * 9 / 19)
            frame = self.root / f"short-frame-{index:03d}.jpg"
            group_frames.append({"number": i + 1, "frame_index": index, "frame_count": 10,
                                 "time_s": index / 10, "file": frame.name, "sha256": qc._file_hash(frame)})
        self.assertTrue(qc._short_frames_valid(group_frames, self.root, video, 20, probe=probe))
        duplicate = next(i for i, row in enumerate(frames) if row["file"] in {r["file"] for r in frames[:i]})
        inconsistent = [dict(row) for row in frames]
        inconsistent[duplicate]["sha256"] = "wrong"
        self.assertFalse(qc._short_frames_valid(inconsistent, self.root, video, probe=probe))
        repeated = self.root / frames[duplicate]["file"]
        original_frame = repeated.read_bytes()
        original_hash = qc._file_hash

        def read_then_replace(path):
            value = original_hash(path)
            if path == repeated:
                path.write_bytes(b"x")
            return value

        with mock.patch.object(qc, "_file_hash", side_effect=read_then_replace):
            self.assertFalse(qc._short_frames_valid(frames, self.root, video, probe=probe))
        repeated.write_bytes(original_frame)
        frame = self.root / frames[0]["file"]
        before = frame.stat()
        frame.write_bytes(b"x" * before.st_size)
        os.utime(frame, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(qc._short_frames_valid(frames, self.root, video, probe=probe))

    def test_dense_overlapping_frames_are_rechecked_on_each_verification(self):
        video = self.root / "actual-cut.mp4"
        video.write_bytes(b"synthetic")
        review = {"phases": [{"kind": kind, "start_s": 0, "end_s": .9} for kind in qc.PHASES]}
        indices = qc._dense_indices(review, 10)
        for i in range(10):
            (self.root / f"dense-frame-{i:03d}.jpg").write_bytes(bytes([i]))
        mapping = {"frame_count": 10, "fps": qc.FPS, "phases": {
            kind: [{"index": i, "time_s": i / qc.FPS, "file": f"dense-frame-{i:03d}.jpg",
                    "sha256": qc._file_hash(self.root / f"dense-frame-{i:03d}.jpg")} for i in indices[kind]]
            for kind in qc.PHASES}}
        probe = {"frames": 10, "duration": 1, "fps": 10}
        with mock.patch.object(qc, "_file_hash", wraps=qc._file_hash) as hasher:
            self.assertTrue(qc._dense_mapping_valid(mapping, self.root, video, review, probe=probe))
            self.assertEqual(hasher.call_count, sum(len(rows) for rows in mapping["phases"].values()))
        mapping["phases"]["result"][0]["sha256"] = "wrong"
        self.assertFalse(qc._dense_mapping_valid(mapping, self.root, video, review, probe=probe))
        mapping["phases"]["result"][0]["sha256"] = mapping["phases"]["pour"][0]["sha256"]
        frame = self.root / mapping["phases"]["pour"][0]["file"]
        before = frame.stat()
        frame.write_bytes(b"x" * before.st_size)
        os.utime(frame, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(qc._dense_mapping_valid(mapping, self.root, video, review, probe=probe))

    def test_legacy_phase_review_remains_verifiable_and_rejects_changed_frame(self):
        phases = [{"kind": k, "start_s": a, "end_s": b, "observation": "合成测试"}
                  for k, a, b in [("pour", 0., .5), ("absorb", .5, 1.), ("press", 1., 1.5),
                                  ("lift", 1.5, 1.8), ("result", 1.8, 2.4)]]
        review = {"verdict": "complete", "same_experiment": True, "tissue_outcome": "clean",
                  "observation": "合成", "phases": phases}
        frame_review = {"tissue_outcome": "clean", "checks": [
            {"kind": kind, "visible": True, "observation": "合成帧"} for kind in qc.PHASES]}
        scope = {"schema": qc.SCHEMA, "model": qc.MODEL, "kind": "group", "texts": ["不反渗"],
                 "start": 0, "end": 2500000}
        key = qc._digest(scope)
        directory = self.root / key
        directory.mkdir()
        video = directory / "actual-cut.mp4"
        video.write_bytes(b"synthetic video")
        save(video.with_suffix(".render.json"), {"synthetic": True})
        save(directory / "video-review.request.json", {"prompt": "unused"})
        frames = []
        for phase in phases:
            for number, fraction in enumerate((.2, .8), 1):
                point = phase["start_s"] + (phase["end_s"] - phase["start_s"]) * fraction
                path = directory / f"frame-{phase['kind']}-{number}.jpg"
                path.write_bytes(b"synthetic frame")
                frames.append({"kind": phase["kind"], "number": number, "time_s": round(point, 6),
                               "file": path.name, "sha256": qc._file_hash(path)})
        unit = {"scope": scope, "key": key, "video_file": video.name, "video_sha256": qc._file_hash(video),
                "calls": ["video-review", "frame-review"], "review": review, "frame_review": frame_review,
                "frames": frames, "status": "PASS"}

        def verify_call(directory, name, **kwargs):
            return review if name == "video-review" else frame_review

        with mock.patch.object(qc, "_probe_video", return_value={"frames": 25, "duration": 2.5, "fps": 10}), \
             mock.patch.object(qc, "_render_proof_valid", return_value=True), \
             mock.patch.object(qc, "_verify_call", side_effect=verify_call):
            self.assertTrue(qc._verify_unit(unit, self.root))
            (directory / frames[0]["file"]).write_bytes(b"changed")
            self.assertFalse(qc._verify_unit(unit, self.root))

    def test_paper_performance_still_needs_sentence_qc_without_weipin_group(self):
        task = {**self.task, "category": "纸品"}
        sentence = {"index": 1, "text": "吸水能力强", "start": 0, "end": 1000000}
        current = {"sentences": [sentence], "script_sha256": "script",
                   "timeline_sha256": "timeline", "sources": [], "track_counts": {}}
        scope = {"kind": "sentence", "indices": [1]}
        with mock.patch.object(qc, "_load_current", return_value=current), \
             mock.patch.object(qc, "_settings"), \
             mock.patch.object(qc, "_semantic_plan") as plan, \
             mock.patch.object(qc, "_scope", return_value=scope), \
             mock.patch.object(qc, "_review", return_value={"scope": scope, "status": "FAIL"}), \
             mock.patch.object(qc, "_verify_unit", return_value=True):
            report = qc.check(self.draft, task, self.report_dir)
            plan.assert_not_called()
            self.assertEqual(report["groups"], [])
            self.assertEqual(report["sentences"][0]["status"], "FAIL")
            self.assertEqual(qc.report_status(report, draft=self.draft, task=task, report_dir=self.report_dir), "FAIL")
            report["group_coverage"] = [[1]]
            self.assertEqual(qc.report_status(report, draft=self.draft, task=task, report_dir=self.report_dir), "UNCERTIFIED")

    def test_absorption_group_uses_semantics_and_covers_explicit_statement(self):
        sentences = [{"index": i, "text": t} for i, t in enumerate(
            ["中凸吸收芯", "量大那几天", "也不用担心", "一吸到底", "不反渗", "活动囤货"], 1)]
        roles = [{"role": role} for role in ("other", "bridge", "bridge", "other", "rewet", "other")]
        self.assertEqual(qc._groups(sentences, roles), [[2, 3, 4, 5]])
        self.assertEqual(qc._lexical_role("中凸吸收芯"), "other")
        named = [{"index": 1, "text": "这款蓝芯瞬吸卫生巾"}, {"index": 2, "text": "让你一吸到底"}]
        self.assertEqual(qc._groups(named, [{"role": "absorption"}, {"role": "absorption"}]), [[2]])

    def test_multiple_claims_can_pass_with_one_supported_and_remainder_listed(self):
        response = {"verdict": "pass", "kind": "claim", "observed": "可见面层", "reason": "支持面层",
                    "evidence": "visible_action", "supported_selling_points": ["面层"],
                    "uncovered_selling_points": ["20倍"]}
        self.assertTrue(qc._sentence_valid(response))
        self.assertEqual(qc._sentence_status(response), "PASS")
        response["supported_selling_points"] = []
        self.assertEqual(qc._sentence_status(response), "FAIL")

    def test_group_needs_all_phases_order_and_tissue_result(self):
        phases = [{"kind": k, "start_s": a, "end_s": b, "observation": "合成测试"}
                  for k, a, b in [("pour", 0., .5), ("absorb", .5, 1.), ("press", 1., 1.5),
                                  ("lift", 1.5, 1.8), ("result", 1.8, 2.4)]]
        result = {"verdict": "complete", "same_experiment": True, "tissue_outcome": "clean",
                  "observation": "合成", "phases": phases}
        self.assertTrue(qc._group_valid(result, 2.5))
        self.assertTrue(qc._phase_pass(result, ["不反渗"]))
        result["phases"] = phases[:-1]
        self.assertFalse(qc._phase_pass(result, ["不反渗"]))
        result["phases"] = phases
        result["tissue_outcome"] = "stained"
        self.assertFalse(qc._phase_pass(result, ["不反渗"]))

    def test_dense_frames_settle_overlapping_coarse_times(self):
        phases = [{"kind": k, "start_s": a, "end_s": b, "observation": "合成测试"}
                  for k, a, b in [("pour", 0., .5), ("absorb", .5, 1.), ("press", 1., 1.5),
                                  ("lift", 1.5, 2.), ("result", 1.5, 2.)]]
        earlier = {"verdict": "complete", "same_experiment": True, "tissue_outcome": "clean", "phases": phases}
        self.assertTrue(qc._phase_candidate(earlier))
        dense = {"same_experiment": True, "tissue_outcome": "clean", "checks": [
            {"kind": k, "frames": f, "observation": "合成测试"} for k, f in
            [("pour", [0, 1]), ("absorb", [5, 6, 7]), ("press", [10, 11]),
             ("lift", [12, 13]), ("result", [14, 15, 16, 17, 18])]]}
        self.assertTrue(qc._dense_pass(dense, earlier, ["不反渗"]))
        dense["checks"][-1]["frames"] = [14, 15, 17, 18]
        self.assertFalse(qc._dense_pass(dense, earlier, ["不反渗"]))

    def test_dense_response_cannot_cite_a_frame_not_in_sent_images(self):
        mapping = {"phases": {k: [{"index": 2}, {"index": 3}] for k in qc.PHASES}}
        reply = {"same_experiment": True, "tissue_outcome": "clean", "checks": [
            {"kind": k, "frames": [2, 3], "observation": "合成帧"} for k in qc.PHASES]}
        self.assertTrue(qc._dense_valid(reply, mapping))
        reply["checks"][0]["frames"] = [2, 4]
        self.assertFalse(qc._dense_valid(reply, mapping))
        stage = {"kind": "pour", "frames": [2, 3], "observation": "合成帧", "tissue_outcome": "uncertain"}
        self.assertTrue(qc._stage_valid(stage, "pour", mapping))
        stage["frames"] = [2, 4]
        self.assertFalse(qc._stage_valid(stage, "pour", mapping))

    def test_composition_bridge_only_when_actual_window_continues(self):
        first = {"index": 1, "text": "添加了吸水因子", "windows": [{"sha256": "a", "source_end": 3}]}
        second = {"index": 2, "text": "吸收速度快", "windows": [{"sha256": "b", "source_start": 3}]}
        roles = [{"role": "bridge"}, {"role": "absorption"}]
        self.assertEqual(qc._groups([first, second], roles), [[2]])
        second["windows"][0]["sha256"] = "a"
        self.assertEqual(qc._groups([first, second], roles), [[1, 2]])

    def test_spoken_seconds_are_not_a_stopwatch_gate(self):
        response = {"verdict": "fail", "kind": "numeric", "observed": "倒入液体后被吸收", "reason": "未见秒表",
                    "evidence": "none", "supported_selling_points": [], "uncovered_selling_points": ["15秒"]}
        scope = {"texts": ["15秒超瞬吸科技"]}
        self.assertEqual(qc._sentence_status(response, scope), "PASS")
        self.assertEqual(qc._rule_adjustment(response, scope)["uncovered"], "具体秒数未证明")
        response["observed"] = "未见倒液或吸收"
        self.assertEqual(qc._sentence_status(response, scope), "FAIL")

    def test_partial_effect_requires_observed_before_after_frames(self):
        response = {"verdict": "fail", "kind": "numeric", "observed": "倒蓝色液体后纸巾按压",
                    "reason": "未见对比", "evidence": "none", "supported_selling_points": [],
                    "uncovered_selling_points": ["20倍"]}
        scope = {"texts": ["20倍吸收力嘎嘎能吸"]}
        frames = [{"number": i} for i in range(1, 13)]
        partial = {"verdict": "visible", "before_frame": 1, "after_frame": 4, "observation": "液体减少"}
        self.assertTrue(qc._partial_valid(partial, frames))
        self.assertEqual(qc._sentence_status(response, scope, partial), "PASS")
        self.assertEqual(qc._rule_adjustment(response, scope, partial)["uncovered"], "具体倍数未证明")
        partial["after_frame"] = 13
        self.assertFalse(qc._partial_valid(partial, frames))

    def test_fractional_source_start_keeps_current_displayed_frame(self):
        item = {"path": "synthetic", "sha256": "identity", "source_start": 353734, "source_end": 566667}
        with mock.patch.object(qc, "_source_timing", return_value=qc._SourceClock(30., 1.)):
            seek, offset, _ = qc._source_seek(item, 2.5)
        self.assertAlmostEqual(seek, 10 / 30)
        self.assertAlmostEqual(offset, (.353734 - 10/30) * 2.5)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_vfr_cut_uses_the_frame_displayed_inside_a_long_gap(self):
        source = self.root / "vfr.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x96:r=10:d=1",
                        "-vf", "drawbox=color=blue:t=fill:enable='gte(n,4)',select='eq(n,0)+gte(n,4)'",
                        "-fps_mode", "vfr", "-c:v", "libx264", "-an", str(source)], check=True)
        for start, colors in ((100000, [0, 0, 0]), (399000, [0, 2, 2]), (400000, [2, 2, 2])):
            item = {"path": str(source), "sha256": qc._file_hash(source), "target_start": 0, "target_end": 100000,
                    "source_start": start, "source_end": start + 200000, "source_clock": "presentation-times-v1"}
            scope = {"start": 0, "end": 100000, "windows": [item]}
            output = self.root / f"cut-{start}.mp4"
            proof = qc._ensure_render(scope, self.root, output)
            self.assertEqual(proof["output"]["frames"], 3)
            pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-vf", "scale=1:1",
                                              "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            self.assertEqual(len(pixels), 9)
            for index, color in enumerate(colors):
                pixel = 3 * index
                self.assertGreater(pixels[pixel + color], 200)
                self.assertLess(pixels[pixel + 2 - color], 30)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_one_dropped_frame_seeks_the_displayed_frame_and_rekeys_only_affected_qc(self):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=48x80:r=30:d=67",
                        "-vf", "drawbox=color=blue:t=fill:enable='gte(n,900)',select='not(eq(n,900))'",
                        "-fps_mode", "vfr", "-c:v", "libx264", str(self.media[0])], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=48x80:r=30:d=1",
                        "-c:v", "libx264", str(self.media[1])], check=True)
        current = qc._load_current(self.draft, self.task)
        legacy = dict(current, cuts=[{k: v for k, v in row.items() if k != "source_clock"} for row in current["cuts"]])
        for index, changed in ((1, True), (2, False)):
            scope = qc._scope(self.task, current, [index], "sentence")
            self.assertEqual(scope != qc._scope(self.task, legacy, [index], "sentence"), changed)
        window = dict(current["sentences"][0]["windows"][0], target_end=100000, source_start=30010000,
                      source_end=30110000)
        output = self.root / "rare-cut.mp4"
        qc._ensure_render({"start": 0, "end": 100000, "windows": [window]}, self.root, output)
        pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-vf", "scale=1:1",
                                          "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
        self.assertEqual(len(pixels), 9)
        self.assertGreater(pixels[0], 200)
        self.assertGreater(pixels[5], 200)

    def test_truncated_source_window_cannot_supply_full_cut(self):
        scope = {"start": 0, "end": 1000000, "windows": [{"target_start": 0, "target_end": 1000000,
                 "source_start": 0, "source_end": 1000000, "path": str(self.media[0])}]}
        output = SimpleNamespace(returncode=0, stdout=b"frame=1\nprogress=end\n")
        with mock.patch.object(qc, "_probe_video", return_value={"frames": 10, "duration": 1, "fps": 10}), \
             mock.patch.object(qc, "_source_seek", return_value=(0, 0, 1)), \
             mock.patch.object(qc.shutil, "which", return_value="ffmpeg"), \
             mock.patch.object(qc.subprocess, "run", return_value=output):
            with self.assertRaisesRegex(ValueError, "CUT_SOURCE_WINDOW_FRAME_COVERAGE_INCOMPLETE"):
                qc._validate_render(scope, self.media[0])

    def test_short_frame_sheet_rejects_incomplete_decode(self):
        output = SimpleNamespace(returncode=0)
        (self.root / "short-frame-000.jpg").write_bytes(b"incomplete")
        video = self.root / "actual-cut.mp4"
        video.write_bytes(b"synthetic")
        with mock.patch.object(qc, "_probe_video", return_value={"frames": 10, "duration": 1, "fps": 10}), \
             mock.patch.object(qc.shutil, "which", return_value="ffmpeg"), \
             mock.patch.object(qc.subprocess, "run", return_value=output):
            with self.assertRaisesRegex(ValueError, "SHORT_FRAME_EXTRACTION_FAILED"):
                qc._short_sheet(self.root, video, {"kind": "sentence"})


if __name__ == "__main__":
    unittest.main()
