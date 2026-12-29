from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from tools.acceptance import lean_review as qc, review_agent, evaluation as pe


class IndependentReviewTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.plan = {"shots": [{"source": str(self.folder / "clip")}],
                     "music": {"file": str(self.folder / "clip")}, "voice": {"file": str(self.folder / "clip")}}
        (self.folder / "clip").write_bytes(b"video")
        self.enterContext(patch.object(qc.catalog_draft, "spec", return_value=(None, None, self.plan)))
        self.timeline = {"tracks": []}
        self.enterContext(patch.object(qc.native_drafts, "timeline", return_value=self.timeline))
        self.enterContext(patch.object(qc.selection_preview, "video_rows", return_value=[]))
        self.enterContext(patch.object(qc.selection_preview, "render", side_effect=self.render))
        self.frames = self.enterContext(patch.object(qc.review_media, "prepare_review", side_effect=self.prepare))
        self.adapter = review_agent.inspect_cut
        self.calls = self.enterContext(patch.object(qc.review_agent, "inspect_cut", side_effect=self.inspect))
        self.ok = dict(overview="倒液后提纸，另有整箱多包", issues=[], missing=False, unclear=[])
        self.answers = [self.ok]
        self.task = dict(category="weipin", record_id="one")
        self.timing = dict(status="PASS", voice_verified=True, issues=[], video_s=3.)
        self.sentences = [dict(index=i, text=t, start_s=i-1, end_s=i) for i, t in enumerate(
            ["开箱", "几倍吸收力", "22包"], 1)]

    def render(self, path, folder, **options):
        folder.mkdir()
        (folder / "review.mp4").write_bytes(b"preview")
        return dict(output=str(folder / "review.mp4"))

    def prepare(self, video, plan, folder, **options):
        folder.mkdir()
        sheet = folder / "cuts.jpg"
        sheet.write_bytes(b"frames")
        return dict(sheets=[str(sheet)], sentences=self.sentences, cuts=[],
                    timing=self.timing, sampling={"limited": False})

    def inspect(self, media, folder, **options):
        folder.mkdir()
        answer = self.answers.pop(0)
        pe.write_once(folder / "answer.json", answer)
        return dict(answer=answer, seconds=1.)

    def review(self):
        result = qc.check(self.folder, self.task, self.folder)
        pe.write_once(self.folder / qc.FILENAME, result)
        self.assertEqual(result["status"], self.status(result), result)
        return result

    def status(self, report):
        return qc.report_status(report, draft=self.folder, task=self.task, report_dir=self.folder)

    def test_one_call_for_all_lines_and_recheck_is_local(self):
        result = self.review()
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(self.status(result), "PASS")
        self.calls.assert_called_once()
        self.assertEqual(self.status(dict(status="PASS")), "UNCERTIFIED")
        self.task["record_id"] = "other"
        self.assertEqual(self.status(result), "UNCERTIFIED")
        self.task["record_id"] = "one"
        (self.folder / "clip").write_bytes(b"changed media")
        self.assertEqual(self.status(result), "UNCERTIFIED")

    def test_report_does_not_outlive_observation(self):
        result = self.review()
        (self.folder / result["attempt"] / "first/answer.json").write_bytes(b"{}")
        self.assertEqual(self.status(result), "UNCERTIFIED")

    def test_one_local_followup_only_for_unclear_action(self):
        self.answers = [dict(self.ok, unclear=[2]), self.ok]
        result = self.review()
        self.assertEqual((result["status"], result["calls"]), ("PASS", 2), result)
        self.assertEqual(self.frames.call_args.kwargs["focus"], (.6, 2.4))
        self.assertEqual(self.calls.call_args.kwargs["focus"], [2])

    def test_unresolved_action_is_not_rejected(self):
        self.answers = [dict(self.ok, unclear=[2])] * 2
        self.assertEqual(self.review()["status"], "UNCERTIFIED")
        self.assertEqual(self.calls.call_count, 2)

    def test_only_five_kinds_and_valid_lines(self):
        for kind in review_agent.KINDS:
            issue = dict(kind=kind, lines=[1, 2], observed="1.0 秒切换背景", repair="重接同场镜头")
            self.assertEqual(qc._decision(dict(self.ok, issues=[issue]), self.sentences)[0], [issue])
        for other in (dict(kind="数字未显示"), dict(lines=[0]), dict(lines=[4]), dict(lines=[]),
                      dict(lines=[True]), dict(observed="")):
            with self.assertRaises(ValueError):
                qc._decision(dict(self.ok, issues=[{**issue, **other}]), self.sentences)

    def test_wrong_experiment_is_actionable(self):
        issue = dict(kind="实验断裂", lines=[2, 3], observed="1.7 秒换了实验桌", repair="换成同场提纸")
        self.answers = [dict(self.ok, issues=[issue])]
        result = self.review()
        self.assertEqual((result["status"], result["issues"]), ("FAIL", [issue]))
        self.calls.assert_called_once()

    def test_timeout_is_not_a_content_failure(self):
        self.calls.side_effect = subprocess.TimeoutExpired("review", 30)
        result = self.review()
        self.assertEqual((result["status"], result["error"]), ("UNCERTIFIED", "REVIEW_TIMEOUT"))

    def test_timing_failure_needs_no_model(self):
        self.timing.update(status="FAIL", issues=[{"message": "第2句末尾无画面"}])
        self.assertEqual(self.review()["status"], "FAIL")
        self.calls.assert_not_called()

    def test_unsupported_transform_never_certified(self):
        self.timeline["materials"] = {"transitions": [{}]}
        self.assertEqual(self.review()["status"], "UNCERTIFIED")
        self.calls.assert_not_called()

    def test_no_image_and_bad_answer_never_certified(self):
        self.answers = [dict(self.ok, missing=True)]
        self.assertEqual(self.review()["status"], "UNCERTIFIED")

    def test_reviewer_receives_script_and_visual_evidence_without_editor_context(self):
        import os
        def run(cmd, **kwargs):
            self.assertIn("--no-subagents", cmd)
            self.assertIn("--ignore-rules", cmd)
            self.assertIn("--no-read-memories", cmd)
            self.assertNotIn("NAS_PASSWORD", kwargs["env"])
            prompt = kwargs["input"].decode()
            self.assertIn("几倍吸收力", prompt)
            self.assertIn("不数包", prompt)
            self.assertNotIn("选镜理由", prompt)
            self.assertIn("-i", cmd)
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(self.ok))
            return subprocess.CompletedProcess(cmd, 0)
        with patch.object(review_agent, "_codex", return_value="codex"), patch.dict(
                os.environ, NAS_PASSWORD="example"), patch.object(subprocess, "run", side_effect=run):
            self.calls.side_effect = None
            media = self.prepare(None, None, self.folder / "input")
            media["explanation"] = "选镜理由"
            # Call the CLI adapter through its actual function, bypassing just the fixture's mock.
            answer = self.adapter(media, self.folder / "run")
            self.assertEqual(answer["answer"], self.ok)
