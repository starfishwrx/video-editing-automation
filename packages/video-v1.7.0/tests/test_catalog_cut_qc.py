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
    def test_paper_sheet_count_checks_layout_in_video_and_short_frame_review(self):
        current = {"sentences": [{"start": 0, "end": 2000000, "text": "到手七百抽足足用一年"}],
                   "cuts": [], "script_sha256": "fixture"}
        # Scope creation uses the current timeline windows; the layout is a per-sentence observation.
        current["cuts"] = [{"start": 0, "end": 2000000, "source_start": 0, "source_end": 2000000,
                            "path": "stack.mp4", "sha256": "fixture"}]
        scope = qc._scope({"category": "纸品"}, current, [1], "sentence")
        review = {"verdict": "pass", "kind": "numeric", "evidence": "readable_label",
                  "observed": "五包与同款单包的标称", "reason": "可数清五包，每包140抽",
                  "supported_selling_points": ["700抽"], "uncovered_selling_points": []}
        self.assertEqual(qc._sentence_status(review, scope), "UNCERTIFIED")
        self.assertEqual(qc._sentence_status(dict(review, layout="split"), scope), "FAIL")
        self.assertEqual(qc._sentence_status(dict(review, layout="full_frame"), scope), "PASS")
        self.assertIn("full_frame", qc._sentence_prompt(scope))
        self.assertIn("full_frame", qc._short_prompt(scope, []))
        self.assertNotIn("quantity_layout", qc._scope({"category": "卫品"}, current, [1], "sentence"))

    def setUp(self):
        # These fixtures exercise historical-Qwen evidence, not new-order routing.
        self.enterContext(mock.patch.object(qc, "reviewer", return_value="legacy"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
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
            self.assertEqual(len(self.calls), 2)
            second = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(second["status"], "FAIL")
            self.assertEqual(len(self.calls), 2)
            self.media[0].write_bytes(b"edited-media")
            self.assertEqual(qc.report_status(first, draft=self.draft, task=self.task, report_dir=self.report_dir), "UNCERTIFIED")
            changed = qc.check(self.draft, self.task, self.report_dir)
            self.assertEqual(len(self.calls), 3)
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

    def test_only_hygiene_tasks_get_experiment_review(self):
        current = {"sentences": [{"text": "这款能吸三倍水", "start": 0, "end": 1000000}],
                   "script_sha256": "fixture", "cuts": [
                       {"start": 0, "end": 1000000, "source_start": 0, "source_end": 1000000,
                        "path": "product.mp4", "sha256": "fixture"}]}
        failed = {"verdict": "fail", "observed": "倒了水"}
        cases = [
            ({"product": "厨房纸"}, False),
            ({"category": "纸品", "product": "卫生巾"}, False),
            ({"category": "general", "product": "卫生巾"}, False),
            ({"product": "示例"}, False),
            ({"product": "卫生巾"}, True),
            ({"category": "卫品", "product": "示例"}, True),
        ]
        for task, expected in cases:
            with self.subTest(task=task):
                scope = qc._scope(task, current, [1], "sentence")
                self.assertEqual(qc._uses_weipin_groups(task), expected)
                self.assertEqual("另由整组核验" in qc._sentence_prompt(scope), expected)
                self.assertEqual(qc._partial_applicable(failed, scope), expected)
                self.assertEqual("另由整组核验" in qc._short_prompt(scope, []), expected)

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

    def test_experience_cannot_pass_a_missing_or_ambiguous_feature(self):
        target = {"claim": "不会磨腿", "show": "看清腿口接触边缘"}
        scope = {"visual_targets": [target], "texts": ["不会磨腿"], "product": "安睡裤"}
        response = {"verdict": "pass", "kind": "experience", "observed": "手捏一条松紧边",
                    "reason": "展示同款", "evidence": "display", "supported_selling_points": [],
                    "uncovered_selling_points": ["不会磨腿"], "matched_visual_targets": []}
        self.assertEqual(qc._sentence_status(response, scope), "FAIL")
        response.update(matched_visual_targets=[1], evidence="visible_action", observed="手拉腰围/腿部松紧带")
        self.assertEqual(qc._sentence_status(response, scope), "UNCERTIFIED")
        either = {"visual_targets": [{"claim": "弹力很大", "show": "拉伸腰围或腿口的松紧带"}], "texts": ["弹力很大"]}
        self.assertEqual(qc._sentence_status(response, either), "PASS")
        response.update(observed="手指沿完整腿口接触边轻抚")
        self.assertEqual(qc._sentence_status(response, scope), "PASS")
        for matches in ([True], [2], [1, 1], None):
            self.assertFalse(qc._sentence_valid({**response, "matched_visual_targets": matches}, scope))

    def test_purchase_display_requires_a_matched_visual_and_no_product_claim(self):
        scope = {"texts": ["闭眼冲了"], "visual_targets": [{"claim": "闭眼冲了", "show": "整箱展示"}]}
        response = {"verdict": "pass", "kind": "cta", "observed": "从整箱拿起一包", "reason": "同款整箱展示",
                    "evidence": "display", "supported_selling_points": [], "uncovered_selling_points": [],
                    "matched_visual_targets": [1]}
        self.assertEqual(qc._sentence_status(response, scope), "PASS")
        self.assertEqual(qc._sentence_status({**response, "matched_visual_targets": []}, scope), "FAIL")
        for words in ("你看才多少钱", "到手多少钱呢？", "赶紧退掉"):
            promo = {"texts": [words], "visual_targets": [{"claim": words, "show": "同款多包展示"}]}
            self.assertEqual(qc._sentence_status(response, promo), "PASS")
            self.assertEqual(qc._sentence_status({**response, "verdict": "fail"}, promo), "FAIL")
            self.assertEqual(qc._sentence_status({**response, "matched_visual_targets": []}, promo), "FAIL")
            self.assertFalse(qc._purchase_cue(words))
        for words in ("现在只要19元", "买两包送三包", "赶紧退掉因为它会侧漏", "你看才多少钱还吸得快"):
            claim = {"texts": [words], "visual_targets": [{"claim": words, "show": "整箱展示"}]}
            self.assertEqual(qc._sentence_status(response, claim), "FAIL")
        scope["texts"] = ["面层很柔软"]
        self.assertEqual(qc._sentence_status(response, scope), "FAIL")
        scope.update(texts=["一点也不会磨腿"], neighbor_texts=["柔软亲肤", "一点也不会磨腿"],
                     visual_targets=[{"claim": "一点也不会磨腿", "show": "腿口接触边"}])
        self.assertEqual(qc._sentence_status({**response, "kind": "display", "observed": "仅显示商品外包装"}, scope), "FAIL")

    def test_tissue_result_can_be_held_after_lift(self):
        scope = {"texts": ["不反渗"], "visual_targets": [{"claim": "不反渗", "show": "展示按压后的干纸巾"}]}
        result = {"verdict": "pass", "kind": "claim", "observed": "提起后展开洁白纸巾", "reason": "结果可见",
                  "evidence": "display", "supported_selling_points": ["不反渗"], "uncovered_selling_points": [],
                  "matched_visual_targets": [1]}
        self.assertEqual(qc._sentence_status(result, scope), "PASS")
        self.assertEqual(qc._sentence_status({**result, "observed": "展示蓝白色商品纸盒"}, scope), "FAIL")
        self.assertEqual(qc._sentence_status({**result, "observed": "手持白色纸巾盖在裤体上，尚未提起，看不到纸面结果"}, scope), "FAIL")

    def test_goal_plan_binds_claims_without_using_the_selected_picture(self):
        task = {"category": "卫品", "product": "安睡裤", "script": "吸收力很强穿着不闷"}
        current = {"script_sha256": "script", "cuts": [{"start": 0, "end": 2000000, "source_start": 0,
                   "source_end": 2000000, "path": "source", "sha256": "source"}],
                   "sentences": [{"index": 1, "text": "吸收力很强", "start": 0, "end": 1000000},
                                 {"index": 2, "text": "穿着不闷", "start": 1000000, "end": 2000000}]}
        roles = [{"index": 1, "role": "absorption", "reason": "吸收", "visual_targets": []},
                 {"index": 2, "role": "other", "reason": "体验", "visual_targets": []}]
        rules = qc.rulepack.weipin_match_rules(task)
        self.assertTrue(qc._roles_valid({"roles": roles}, current["sentences"], rules))
        missing = [{k: v for k, v in role.items() if k != "visual_targets"} for role in roles]
        self.assertFalse(qc._roles_valid({"roles": missing}, current["sentences"], rules))
        self.assertFalse(qc._targets_valid([{"claim": "别的产品", "show": "提起包装"}], "穿着不闷"))
        self.assertNotEqual(qc._plan_directory(self.root, current), qc._plan_directory(self.root, current, rules))
        for i, expected in ((1, "吸收"), (2, "孔洞")):
            scope = qc._scope(task, current, [i], "sentence", roles)
            self.assertIn(expected, scope["visual_targets"][0]["show"])
            self.assertIn("matched_visual_targets", qc._sentence_prompt(scope))
            self.assertIn(expected, qc._short_prompt(scope, []))

    def test_display_approval_records_unmeasured_quantity(self):
        scope = {"texts": ["穿到170斤不成问题"], "approved_visual": {"mode": "display"},
                 "visual_targets": [{"claim": "穿到170斤不成问题", "show": "腰头回弹"}]}
        review = {"verdict": "pass", "kind": "experience", "observed": "手松开腰头后回弹",
                  "reason": "拉伸和回弹可见", "evidence": "visible_action", "matched_visual_targets": [1],
                  "supported_selling_points": ["穿到170斤不成问题"], "uncovered_selling_points": []}
        self.assertEqual(qc._rule_adjustment(review, scope)["uncovered_selling_points"], ["170斤未获实测证实"])

    def test_pad_peel_is_distinct_from_sealed_pack_and_paper_quantity(self):
        cut = {"start": 0, "end": 1_000_000, "source_start": 0, "source_end": 1_000_000,
               "path": "source", "sha256": "source"}
        def scope(task, text):
            current = {"script_sha256": "script", "cuts": [cut],
                       "sentences": [{"index": 1, "text": text, "start": 0, "end": 1_000_000}]}
            roles = [{"role": "other", "visual_targets": [{"claim": text, "show": "普通展示"}]}]
            return qc._scope(task, current, [1], "sentence", roles)
        pad = {"category": "卫品", "product": "片装卫生巾"}
        peel = scope(pad, "采用一体式剥离设计")
        self.assertEqual(peel["pad_peel_policy"], "integrated")
        self.assertIn("离型纸", peel["visual_targets"][0]["show"])
        self.assertIn("一次揭离", qc._sentence_prompt(peel))
        sealed = scope(pad, "每片都是独立密封包装")
        self.assertIn("包装完好", sealed["visual_targets"][0]["show"])
        self.assertEqual(sealed["visual_target_protocol"], "weipin-sealed-pack-targets-v1")
        self.assertEqual(scope(pad, "一体式高分子吸水因子")["pad_peel_policy"], "unrelated")
        for other in ({"category": "卫品", "product": "裤型卫生巾"}, {"category": "纸品", "product": "湿巾"}):
            self.assertNotIn("pad_peel_policy", scope(other, "一体式剥离设计"))

    def test_waist_copy_overrides_a_generic_suggested_view(self):
        task = {"category": "卫品", "product": "萌睡裤"}
        text = "穿到170斤不成问题"
        cut = {"start": 0, "end": 1_000_000, "source_start": 0, "source_end": 1_000_000,
               "path": "source", "sha256": "source"}
        current = {"script_sha256": "script", "cuts": [cut],
                   "sentences": [{"index": 1, "text": text, "start": 0, "end": 1_000_000}]}
        roles = [{"role": "other", "visual_targets": [{"claim": text, "show": "看清包装"}]}]
        scope = qc._scope(task, current, [1], "sentence", roles)
        self.assertIn("腰口两侧", scope["visual_targets"][0]["show"])
        text = "每片都是独立密封包装"
        current["sentences"][0]["text"] = text
        roles[0]["visual_targets"] = [{"claim": text, "show": "打开每片的包装"}]
        scope = qc._scope(task, current, [1], "sentence", roles)
        self.assertIn("包装完好时直接展示", scope["visual_targets"][0]["show"])
        self.assertNotIn("packaging_action_protocol", scope)
        current["sentences"][0]["text"] = "撕开外袋取出产品"
        action_scope = qc._scope(task, current, [1], "sentence", roles)
        self.assertIn("packaging_action_protocol", action_scope)
        self.assertIn("物品离开包装", qc._sentence_prompt(action_scope))

    def test_continuity_is_bound_to_the_ordered_cuts_and_each_spoken_cue(self):
        from orchestrator.policy import continuity
        from tools.acceptance import catalog_continuity as joint
        plan = [{"indices": [1, 2], "action": "举起面层后继续透光"}]
        self.assertEqual(continuity.editorial_groups({"groups": plan}, 2), plan)
        with self.assertRaises(ValueError):
            continuity.editorial_groups({"groups": [{"indices": [1, 3], "action": "跳句"}]}, 3)
        cut = {"start": 0, "end": 1000000, "source_start": 0, "source_end": 1000000, "path": "a", "sha256": "a"}
        current = {"sentences": [{"index": 1, "start": 0, "end": 1000000, "text": "它很薄"},
                                 {"index": 2, "start": 1000000, "end": 2000000, "text": "也透气"}],
                   "script_sha256": "script", "cuts": [cut, dict(cut, start=1000000, end=2000000)]}
        scope, = joint.scopes({}, current, plan)
        answer = {"flow": "continues", "transition": "继续举灯", "members": [
            {"index": 1, "fit": "yes", "at_s": .3, "observed": "拿起裤体"},
            {"index": 2, "fit": "yes", "at_s": 1.4, "observed": "光透过面层"}]}
        self.assertTrue(joint.valid(answer, scope))
        self.assertEqual(joint.status(answer, scope), "FAIL")
        current["cuts"][1].update(source_start=1000000, source_end=2000000)
        scope, = joint.scopes({}, current, plan)
        self.assertEqual(joint.status(answer, scope), "PASS")
        answer["members"][1]["at_s"] = .4
        self.assertFalse(joint.valid(answer, scope))

    def test_text_planned_groups_exclude_the_experiment_and_replay_the_same_plan(self):
        from tools.acceptance import catalog_continuity as joint
        current = {"sentences": [{"index": i, "text": text} for i, text in enumerate(
            ("打开外袋", "拿出独立小包", "倒水", "压纸看结果"), 1)]}
        task = {"category": "卫品", "product": "萌睡裤"}
        plan = [{"indices": [1, 2], "action": "外袋到内包"}, {"indices": [3, 4], "action": "倒水到压纸"}]
        with mock.patch.object(qc, "_call", return_value={"groups": plan}) as create:
            self.assertEqual(joint.planned(task, current, [[3, 4]], self.root), plan[:1])
        with mock.patch.object(qc, "_verify_call", return_value={"groups": plan}) as verify:
            self.assertEqual(joint.planned(task, current, [[3, 4]], self.root, verify=True), plan[:1])
        self.assertEqual(create.call_args.args[0], verify.call_args.args[0])
        self.assertEqual(create.call_args.args[3], verify.call_args.kwargs["expected_prompt"])
        self.assertIn("json", create.call_args.args[3].lower())
        explicit = dict(task, editorial_groups=plan)
        for readback in (False, True):
            self.assertEqual(joint.planned(explicit, current, [[3, 4]], self.root, verify=readback), plan[:1])

    def test_confirmed_rapid_release_uses_denser_actual_frames(self):
        scope = {"kind": "sentence", "approved_visual": {"mode": "display", "show": "撑开腰口后松手回弹"}}
        self.assertEqual(qc._sheet_count(scope), 24)
        scope["approved_visual"]["show"] = "捏住腰口"
        self.assertEqual(qc._sheet_count(scope), 12)
        group = {"kind": "continuity", "members": [{}, {"approved_visual": "松手后腰头回弹"}]}
        self.assertEqual(qc._sheet_count(group), 32)

    def test_result_continuation_requires_the_same_tissue_still_visible_inside_the_target(self):
        task = {"category": "卫品", "product": "萌睡裤"}
        texts = ["吸收力强", "不会反渗", "不会黏腻"]
        cuts = [{"start": 0, "end": 3_000_000, "source_start": 0, "source_end": 3_000_000, "path": "x", "sha256": "f"}]
        current = {"script_sha256": "script", "cuts": cuts, "sentences": [
            {"index": i, "text": s, "start": (i-1)*1_000_000, "end": i*1_000_000} for i, s in enumerate(texts, 1)]}
        roles = [{"role": role, "visual_targets": [{"claim": s, "show": goal}]} for role, s, goal in zip(
            ("absorption", "rewet", "rewet"), texts, ("倒液", "纸巾按压", "延续纸巾干爽的结果画面"))]
        scope = qc._scope(task, current, [3], "sentence", roles)
        self.assertEqual(scope["result_continuation"], {"group_indices": [1, 2, 3], "sampling": "numbered-actual-frames",
                                                        "start_s": 2., "end_s": 3.})
        answer = {"verdict":"pass", "kind":"experience", "observed":"手持已提起的干净白色纸巾", "reason":"仍有测试纸面",
                  "evidence":"visible_action", "supported_selling_points":["纸面干净"], "uncovered_selling_points":["穿着体感"],
                  "matched_visual_targets":[1], "same_tissue":True, "press_s":.7, "lift_s":1.35, "target_result_s":2.4}
        self.assertTrue(qc._sentence_valid(answer, scope))
        self.assertFalse(qc._sentence_valid({**answer, "target_result_s": 1.8}, scope))
        self.assertFalse(qc._sentence_valid({**answer, "same_tissue": False}, scope))
        frames = [{"time_s": t} for t in (.701, 1.35, 2.4)]
        self.assertTrue(qc._result_frames_match(scope, answer, frames))
        self.assertFalse(qc._result_frames_match(scope, {**answer, "target_result_s": 2.5}, frames))

    def test_reencoded_movement_is_distinct_from_a_static_result(self):
        from PIL import Image
        from tools.acceptance import catalog_continuity as joint
        moving = [Image.new("L", (32, 48), 45) for _ in range(12)]
        for i, frame in enumerate(moving):
            frame.paste(180, (i, 8, i + 12, 38))
        slowed_copy = [image.copy() for image in moving[2:] for _ in range(2)]
        match = joint._matching_motion(moving + slowed_copy, (0, 12), (12, 32), 2)
        self.assertTrue(match)
        self.assertTrue(all(a < b for a, b in zip(match["second_frames"], match["second_frames"][1:])))
        static = [moving[4]] * 32
        self.assertIsNone(joint._matching_motion(static, (0, 12), (12, 32), 2))

    def test_rewet_result_continues_same_group_and_audience_does_not_start_an_experiment(self):
        sentences = [{"index": i, "text": text} for i, text in enumerate(
            ("吸收能力超强", "还不会反渗", "吸收完是很干爽的那种", "不会黏腻", "全方位防侧漏设计",
             "量大的姐妹也不用担心", "快来囤货"), 1)]
        roles = [{"role": x} for x in ("absorption", "rewet", "absorption", "absorption", "other", "absorption", "other")]
        self.assertEqual(qc._groups(sentences, roles), [[1, 2, 3, 4]])

    def test_group_follows_the_same_result_shot_only_into_a_closing_cta(self):
        cut = {"start": 0, "end": 1300, "source_start": 0, "source_end": 1300, "path": "a", "sha256": "a"}
        next_cut = dict(cut, start=1300, end=1900, source_end=600, path="b", sha256="b")
        current = {"sentences": [{"index": 1, "start": 0, "end": 1000, "text": "吸收能力强"},
                                 {"index": 2, "start": 1000, "end": 1900, "text": "闭眼冲了"}],
                   "cuts": [cut, next_cut], "script_sha256": "script"}
        self.assertEqual(qc._scope({}, current, [1], "group")["end"], 1300)
        self.assertEqual(qc._scope({}, current, [1], "sentence")["end"], 1000)
        current["sentences"][1]["text"] = "很柔软"
        self.assertEqual(qc._scope({}, current, [1], "group")["end"], 1000)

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
        response["matched_visual_targets"] = []
        scope["visual_targets"] = [{"claim": "吸收力", "show": "倒液后发生吸收"}]
        self.assertEqual(qc._sentence_status(response, scope, partial), "PASS")
        scope["visual_targets"] = [{"claim": "倍数", "show": "包装上的可读标签"}]
        self.assertEqual(qc._sentence_status(response, scope, partial), "FAIL")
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

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 2))
    def test_truncated_sentence_has_one_structured_repair_bound_to_original_attempt(self):
        current = qc._load_current(self.draft, self.task)
        scope = qc._scope(self.task, current, [1], "sentence")
        scope["end"] = 2000000
        scope["windows"][0].update(target_end=2000000, source_end=2000000)
        requests = []

        def post(url, key, body, output, **kwargs):
            requests.append(body)
            output = Path(output)
            if "response_format" not in body:
                failure = {"ok": False, "http_status": 200, "error_code": "OUTPUT_TRUNCATED", "finish_reason": "length"}
                save(output.with_suffix(".call.json"), {"schema": 1, "status": "failed", "attempts": 1,
                     "attempt_limit": 2, "history": [failure], "last_result": failure,
                     "identity": qc.vision_client._identity(url, body)})
                return SimpleNamespace(ok=False, error_code="OUTPUT_TRUNCATED")
            self.assertEqual(kwargs["max_attempts"], 1)
            result = self.fake_post(url, key, body, output, **kwargs)
            path = output.with_suffix(".call.json")
            ledger = json.loads(path.read_text(encoding="utf-8"))
            ledger.update(schema=1, attempts=1, attempt_limit=1)
            save(path, ledger)
            return result

        cache = self.root / "repair-cache"
        with mock.patch.object(qc, "_settings", return_value={"endpoint": "https://example.test", "key": "synthetic", "model": qc.MODEL}), \
             mock.patch.object(qc, "_ensure_render", side_effect=self.fake_ensure), \
             mock.patch.object(qc, "_render_proof_valid", return_value=True), \
             mock.patch.object(qc, "_probe_video", return_value={"frames": 60, "duration": 2, "fps": 30}), \
             mock.patch.object(qc.vision_client, "post_chat", side_effect=post):
            result = qc._review(scope, cache)
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(len(requests), 2)
            self.assertTrue(qc._verify_unit(result, cache))
            self.assertEqual(qc._review(scope, cache), result)
            self.assertEqual(len(requests), 2)
            directory = cache / result["key"]
            parent_path = directory / "video-review.call.json"
            parent = json.loads(parent_path.read_text(encoding="utf-8"))
            for update in ({"attempts": 2}, {"history": [{"ok": False, "http_status": 503,
                                                        "error_code": "OUTPUT_TRUNCATED", "finish_reason": "length"}]},
                           {"identity": "different-input"}):
                save(parent_path, {**parent, **update})
                self.assertFalse(qc._verify_unit(result, cache))
            save(parent_path, parent)
            repair_path = directory / "video-json-review.call.json"
            repair = json.loads(repair_path.read_text(encoding="utf-8"))
            save(repair_path, {**repair, "attempts": 2})
            self.assertFalse(qc._verify_unit(result, cache))

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 2))
    def test_contradictory_cached_verdict_gets_one_clarification_and_can_remain_fail(self):
        scope = qc._scope(self.task, qc._load_current(self.draft, self.task), [1], "sentence")
        scope["end"] = 2000000
        scope["windows"][0].update(target_end=2000000, source_end=2000000)
        prior = {"verdict": "fail", "kind": "numeric", "evidence": "readable_label",
                 "observed": "规格标示清晰", "reason": "数量全部有对应证据",
                 "supported_selling_points": ["20包"], "uncovered_selling_points": []}
        self.assertFalse(qc._sentence_valid(prior, scope))
        for verdict, legacy in (("pass", False), ("fail", False), ("pass", True), ("fail", True)):
            with self.subTest(verdict=verdict, legacy=legacy):
                cache = self.root / ("consistency-" + verdict + str(legacy))
                key = qc._digest(scope)
                directory = cache / key
                directory.mkdir(parents=True)
                video = directory / "actual-cut.mp4"
                self.fake_ensure(scope, directory, video)
                prompt = qc._sentence_prompt(scope, legacy=legacy)
                endpoint = "https://example.test"
                save(directory / "video-review.request.json", {"model": qc.MODEL, "endpoint": endpoint,
                     "kind": "video", "prompt": prompt, "media_file": video.name, "media_sha256": qc._file_hash(video)})
                save(directory / "video-review.json", prior)
                parent = {"schema": 1, "status": "success", "attempts": 1, "attempt_limit": 2,
                          "history": [{"ok": True, "http_status": 200}],
                          "identity": qc.vision_client._identity(endpoint + "/chat/completions", qc._body("video", prompt, video.read_bytes()))}
                save(directory / "video-review.call.json", parent)
                save(directory / "unit.json", {"scope": scope, "key": key, "status": "FAIL", "review": prior,
                     "video_sha256": qc._file_hash(video), "video_file": video.name, "calls": ["video-review"], "short_frames": []})

                def post(url, api_key, body, output, **kwargs):
                    self.assertEqual(kwargs["max_attempts"], 1)
                    self.assertEqual(body["response_format"], {"type": "json_object"})
                    value = {**prior, "verdict": verdict,
                             "uncovered_selling_points": ["对象不符"] if verdict == "fail" else []}
                    save(Path(output), value)
                    save(Path(output).with_suffix(".call.json"), {"schema": 1, "status": "success", "attempts": 1,
                         "attempt_limit": 1, "history": [{"ok": True, "http_status": 200}],
                         "identity": qc.vision_client._identity(url, body)})
                    return SimpleNamespace(ok=True)

                with mock.patch.object(qc, "_settings", return_value={"endpoint": endpoint, "key": "synthetic", "model": qc.MODEL}), \
                     mock.patch.object(qc, "_ensure_render", side_effect=self.fake_ensure), \
                     mock.patch.object(qc, "_render_proof_valid", return_value=True), \
                     mock.patch.object(qc, "_probe_video", return_value={"frames": 60, "duration": 2, "fps": 30}), \
                     mock.patch.object(qc.vision_client, "post_chat", side_effect=post) as request:
                    result = qc._review(scope, cache)
                    self.assertEqual(result["status"], verdict.upper())
                    self.assertEqual(request.call_count, 1)
                    self.assertTrue(qc._verify_unit(result, cache))
                    self.assertEqual(qc._review(scope, cache), result)
                    self.assertEqual(request.call_count, 1)
                    self.assertTrue((directory / "pre-consistency.unit.json").is_file())
                    self.assertEqual(json.loads((directory / "video-review.json").read_text(encoding="utf-8")), prior)
                    parent_request_path = directory / "video-review.request.json"
                    parent_request = json.loads(parent_request_path.read_text(encoding="utf-8"))
                    save(parent_request_path, {**parent_request, "prompt": prompt + " changed"})
                    self.assertFalse(qc._verify_unit(result, cache))
                    save(parent_request_path, parent_request)
                    save(directory / "video-review.call.json", {**parent, "attempts": 2})
                    self.assertFalse(qc._verify_unit(result, cache))

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 2))
    def test_quantity_layout_failure_is_preserved_without_consistency_reask(self):
        scope = qc._scope(self.task, qc._load_current(self.draft, self.task), [1], "sentence")
        scope.update(end=2000000, quantity_layout="full-frame-v1")
        scope["windows"][0].update(target_end=2000000, source_end=2000000)
        for layout in ("split", "uncertain", None):
            with self.subTest(layout=layout):
                review = {"verdict": "fail", "kind": "numeric", "evidence": "readable_label",
                          "observed": "数量标示可读，但不是已确认的全屏画面", "reason": "数量构图要求未通过",
                          "supported_selling_points": ["数量标称"], "uncovered_selling_points": []}
                if layout is not None:
                    review["layout"] = layout
                self.assertTrue(qc._sentence_valid(review, scope))
                self.assertEqual(qc._sentence_status(review, scope), "FAIL")

                def post(url, key, body, output, **kwargs):
                    self.assertTrue(kwargs["validator"](review))
                    save(Path(output), review)
                    save(Path(output).with_suffix(".call.json"), {"schema": 1, "status": "success", "attempts": 1,
                         "attempt_limit": 2, "history": [{"ok": True, "http_status": 200}],
                         "identity": qc.vision_client._identity(url, body)})
                    return SimpleNamespace(ok=True)

                cache = self.root / ("layout-" + str(layout))
                with mock.patch.object(qc, "_settings", return_value={"endpoint": "https://example.test", "key": "synthetic", "model": qc.MODEL}), \
                     mock.patch.object(qc, "_ensure_render", side_effect=self.fake_ensure), \
                     mock.patch.object(qc, "_render_proof_valid", return_value=True), \
                     mock.patch.object(qc, "_probe_video", return_value={"frames": 60, "duration": 2, "fps": 30}), \
                     mock.patch.object(qc.vision_client, "post_chat", side_effect=post) as request:
                    result = qc._review(scope, cache)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertTrue(qc._verify_unit(result, cache))
                    self.assertEqual(qc._review(scope, cache), result)
                    self.assertEqual(request.call_count, 1)

    def test_explicit_paper_groups_are_reviewed_and_remain_bound_to_cue_onset_policy(self):
        from tools.acceptance import catalog_continuity as joint
        task = {"category": "纸品", "product": "棉柔巾", "cue_aligned_scene_changes": True,
                "editorial_groups": [{"indices": [1, 2], "action": "同一次抽取到展示结果"}]}
        current = {"sentences": [{"index": 1, "text": "抽出一张", "start": 0, "end": 1000000},
                                  {"index": 2, "text": "直接使用", "start": 1000000, "end": 2000000}],
                   "cuts": [{"start": 0, "end": 2000000, "source_start": 0, "source_end": 2000000,
                             "path": "synthetic", "sha256": "same"}], "script_sha256": "script"}
        with mock.patch.object(qc, "_call") as request:
            groups = joint.planned(task, current, [], self.root)
            scopes = joint.scopes(task, current, groups)
        request.assert_not_called()
        self.assertEqual(scopes[0]["continuity_protocol"], "ordinary-narration-cue-onset-v2")
        self.assertIn("从每句的起点检查", joint.prompt(scopes[0]))
        self.assertEqual(joint.planned({"category": "纸品"}, current, [], self.root), [])

    @mock.patch.object(qc, "_source_timing", new=lambda *_: qc._SourceClock(30, 3))
    def test_actual_scene_change_after_new_cue_started_is_rejected(self):
        task = dict(self.task, cue_aligned_scene_changes=True)
        qc._load_current(self.draft, task)
        path = self.draft / "draft_info.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["tracks"][0]["segments"][0]["target_timerange"]["duration"] = 1300000
        data["tracks"][0]["segments"][1]["target_timerange"] = {"start": 1300000, "duration": 700000}
        save(path, data)
        qc._load_current(self.draft, self.task)
        with self.assertRaisesRegex(ValueError, "SCENE_CHANGE_INSIDE_NARRATION_CUE"):
            qc._load_current(self.draft, task)

    def test_cue_scene_policy_allows_continuous_source_retiming_but_rejects_a_source_jump(self):
        from tools.acceptance import catalog_continuity as joint
        current = {"sentences": [{"start": 0, "end": 1000000}], "cuts": [
            {"start": 0, "end": 600000, "source_start": 0, "source_end": 1000000, "sha256": "same"},
            {"start": 600000, "end": 1000000, "source_start": 1000000, "source_end": 1400000, "sha256": "same"}]}
        joint.validate_scene_boundaries({"cue_aligned_scene_changes": True}, current)
        current["cuts"][1]["source_start"] = 1300000
        with self.assertRaisesRegex(ValueError, "SCENE_CHANGE_INSIDE_NARRATION_CUE"):
            joint.validate_scene_boundaries({"cue_aligned_scene_changes": True}, current)
        with self.assertRaisesRegex(ValueError, "CUE_SCENE_POLICY_INVALID"):
            joint.validate_scene_boundaries({"cue_aligned_scene_changes": "true"}, current)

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
