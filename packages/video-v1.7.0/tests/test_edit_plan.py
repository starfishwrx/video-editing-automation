"""Only chosen windows enter the draft. No production credentials or services."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import batch_dispatch, edit_plan
from tools.acceptance import evaluation as pe
from tools.workflow import catalog_intake, ledger as scheduled
from orchestrator.application import cli
from orchestrator.vision import material_cache
import batch_worker


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.source = self.root / "指定.avi"
        self.cues = [{"text": text, "shots": [{"source": self.source.name, "start_s": start}]}
                     for text, start in (("打开包装。", 0.25), ("展开看看。", 2))]
        self.task = dict(record_id="plan1", title="试剪", script="打开包装。展开看看。", product="试用",
                         category="weipin", material_dir=str(self.root), voice="憨熊1.2",
                         delivery_mode="preview", catalog_draft={"plan": self.cues})

    def test_no_plan_cannot_start_a_build_or_automatic_analysis(self):
        bare = {k: v for k, v in self.task.items() if k != "catalog_draft"}
        queue = self.root / "queue.json"
        queue.write_text(json.dumps([bare, dict(self.task, record_id="plan2")]), encoding="utf8")
        with mock.patch.object(material_cache, "analyze_source", side_effect=AssertionError("unexpected analysis")), \
                mock.patch.object(Path, "rglob", side_effect=AssertionError("unexpected inventory")):
            result = scheduled.run_once(queue, self.work, dry_run=True)
            self.assertEqual(result["tasks"][0]["reason"], "EDIT_PLAN_REQUIRED")
            self.assertEqual(result["tasks"][1]["status"], "PLANNED")
            self.assertFalse((self.work / "plan2").exists())
            self.assertEqual(batch_dispatch.dispatch([bare], work=self.work, dry_run=True)[0]["error"],
                             "EDIT_PLAN_REQUIRED")
            for files in ([str(self.root)], [str(self.source), "unused.mp4"]):
                result = cli._analyze_source({"material_sources": files}, self.root, self.root / "report", vision=True)
                self.assertEqual(result["pending_items"][0]["type"], "SINGLE_VIDEO_FILE_REQUIRED")

    def test_only_allowed_selected_files_and_complete_script_are_admitted(self):
        self.source.write_bytes(b"fixture")
        task = dict(self.task, material_sources=[str(self.source), str(self.root / "unused.mp4")])
        bound = edit_plan.bind(task, self.work)
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("unexpected inventory")):
            self.assertEqual(edit_plan.sources(bound), {self.source.name: self.source})
        with self.assertRaisesRegex(ValueError, "SOURCE_NOT_ALLOWED"):
            edit_plan.sources(dict(task, material_sources=[str(self.root / "different.mp4")]))
        with self.assertRaisesRegex(ValueError, "SCRIPT_MISMATCH"):
            edit_plan.bind(dict(task, script="打开包装。"), self.work)
        for shot, error in (({"source": "../other.mov"}, "OUTSIDE_PRODUCT"), ({"start_s": -1}, "INVALID_NUMBER"),
                            ({"end_s": .1}, "INVALID_END"), ({"speed": 1.1, "end_s": 1}, "INVALID_END")):
            broken = copy.deepcopy(task)
            broken["catalog_draft"]["plan"][0]["shots"][0].update(shot)
            with self.subTest(shot=shot), self.assertRaisesRegex(ValueError, error):
                edit_plan.bind(broken, self.work)
        self.assertFalse(self.work.exists())

    def test_window_correction_keeps_order_identity_before_first_draft(self):
        old = edit_plan.bind(copy.deepcopy(self.task), self.work)
        prior = {"input_key": scheduled._input_key(old), "build_attempts": 1}
        directory = self.work / "plan1"
        directory.mkdir(parents=True)
        (directory / "catalog_candidate.json").write_text(json.dumps(old))
        (directory / "done.json").write_text(json.dumps({
            "status": "ERROR", "error": "EDIT_PLAN_WINDOW_OUT_OF_RANGE:1.1:source.mp4"}))
        self.cues[0]["shots"][0]["start_s"] = .5
        revised = edit_plan.bind(self.task, self.work)
        self.assertEqual(scheduled._plan(revised, self.work, prior), ("build", "CATALOG_NEW_DRAFT_REVISION"))
        changed = edit_plan.bind(dict(self.task, delivery_mode="formal"), self.work)
        self.assertEqual(scheduled._plan(changed, self.work, prior)[1], "TASK_INPUT_CHANGED_REQUIRES_RESET")

    def test_incomplete_audio_is_never_filled_by_estimation(self):
        self.cues[0]["audio"] = str(self.root / "one.wav")
        with self.assertRaisesRegex(ValueError, "PARTIAL_AUDIO"):
            edit_plan.bind(self.task, self.work)
        del self.cues[0]["audio"]
        with mock.patch.object(cli, "_pre_synthesize_narration", return_value={"rows": [], "estimated_count": 2}), \
                self.assertRaisesRegex(ValueError, "REAL_NARRATION_REQUIRED"):
            edit_plan._speech(self.task, self.root, self.cues)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires real media tools")
    def test_real_preview_revises_windows_without_new_audio_or_distribution(self):
        from tools.native_drafts import timeline
        audio, music = self.root / "cue.wav", self.root / "music.wav"
        for source, target, options in [
                ("testsrc2=s=64x96:r=30:d=5", self.source, ["-an", "-c:v", "mpeg4"]),
                ("sine=frequency=600:duration=1", audio, []), ("sine=frequency=300:duration=4", music, [])]:
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, *options, str(target)], check=True)
        self.task.update(bgm=str(music), voice_tempo=1.1)
        for cue in self.cues:
            cue["audio"] = str(audio)
        self.cues[0]["shots"].append(dict(source=self.source.name, start_s=1.45, end_s=1.95))
        runtime = dict(tool_version="test", visual_policy_version="test",
                       package_sha256="a"*64, visual_policy_sha256="b"*64)
        def inspect_cut(media, folder):
            folder.mkdir()
            answer = dict(overview="开包、展示", missing=False, unclear=[], issues=[])
            pe.write_once(folder / "answer.json", answer)
            return dict(answer=answer, seconds=.01)
        reviewer = self.enterContext(mock.patch("tools.acceptance.review_agent.inspect_cut", side_effect=inspect_cut))
        drafts = self.root / "drafts"
        with mock.patch.object(batch_worker, "WORK", self.work), mock.patch.object(batch_worker, "DRAFTS", drafts), \
                mock.patch.object(batch_worker, "SKIP_SHIP", False), \
                mock.patch.object(batch_worker, "_runtime_facts", return_value={}), \
                mock.patch.object(batch_worker, "finalize_closed_loop") as ship, \
                mock.patch.object(pe, "runtime_identity", return_value=runtime), \
                mock.patch("tools.workflow.runtime_routes.guard_direct"), \
                mock.patch.object(cli.voice_tts, "generate_batch", side_effect=AssertionError("unexpected TTS")), \
                mock.patch.dict(os.environ, {"JY_MEDIA_CACHE_DIR": str(self.root / "cache")}):
            first_task = edit_plan.bind(copy.deepcopy(self.task), self.work)
            first = catalog_intake.process(first_task, stage="build", worker=batch_worker)
            self.assertEqual(first["status"], "PREVIEW_READY", first)
            self.assertEqual((first["terminal_state"], first["qc_reports"][0]["status"]),
                             ("PREVIEW_LOCAL_ONLY", "PASS"))
            self.assertEqual(reviewer.call_count, 1)
            edl = pe.read(Path(first_task["catalog_draft"]["edl"]))
            self.assertEqual([s["duration_us"] for s in edl["shots"]], [500000, 500000, 1000000])
            self.assertEqual(edl["provenance"]["voice_tempo"], 1.1)
            self.cues[1]["shots"][0]["start_s"] = 4.9
            with self.assertRaisesRegex(ValueError, "WINDOW_OUT_OF_RANGE:2.1"):
                edit_plan.compile_edl(edit_plan.bind(self.task, self.work), self.work)
            self.cues[1]["shots"][0]["start_s"] = 3
            revised = edit_plan.bind(self.task, self.work)
            self.assertTrue(catalog_intake.revision_allowed(revised, self.work / "plan1", first))
            with mock.patch("orchestrator.audio.final_bgm.prepare_task_bgm", side_effect=AssertionError("new BGM")):
                second = catalog_intake.process(revised, stage="build", worker=batch_worker)
            self.assertEqual(second["status"], "PREVIEW_READY", second)
            self.assertEqual(second["distribution_status"], "LOCAL_ONLY")
            self.assertEqual(second["terminal_state"], "PREVIEW_LOCAL_ONLY")
            self.assertEqual(reviewer.call_count, 2)
            edited = pe.read(Path(revised["catalog_draft"]["edl"]))
            self.assertEqual(edited["provenance"], edl["provenance"])
            self.assertEqual(edited["shots"][:2], edl["shots"][:2])
            self.assertEqual(edited["shots"][2]["source_start_us"], 3000000)
            output = timeline(drafts / second["drafts"][0])
            self.assertEqual(output["materials"]["videos"][0]["duration"], 5000000)
            self.assertNotEqual(first["drafts"], second["drafts"])
            ship.assert_not_called()
            from tools.acceptance import delivery_gate
            task_dir = self.work / revised["record_id"]
            self.assertEqual(delivery_gate.qc_statuses(task_dir, second, drafts, task=revised), ["PASS"])
            self.assertIn("PREVIEW_NOT_FORMAL", delivery_gate.issues(task_dir, revised, second, drafts))
            self.source.write_bytes(b"changed source")
            self.assertEqual(delivery_gate.qc_statuses(task_dir, second, drafts, task=revised), ["UNCERTIFIED"])
