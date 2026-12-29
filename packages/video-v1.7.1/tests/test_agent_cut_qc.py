import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest import mock
import uuid

from tools.acceptance import agent_cut_qc as agent, catalog_cut_qc as cut, delivery_gate


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, JY_SLOT_DIR=str(self.home / "slots")))
        os.environ.pop("JY_CATALOG_QC_REVIEWER", None)
        os.environ.pop("JY_CONCURRENCY_POLICY_FILE", None)
        self.draft = self.home / "draft"
        self.folder = self.home / "report" / "draft"
        self.task = {"script": "到手一百多片", "product": "卫生巾", "category": "weipin",
                     "catalog_draft": {"edl": "fixture"}, "editorial_groups": [{"old": "unsupported"}],
                     "revision_feedback": "PRIVATE_SELECTION_REASON", "delivery_mode": "formal"}
        self.current = dict(draft=str(self.draft), script_sha256=cut._digest(self.task["script"]),
                            timeline_sha256="timeline", sources={"source": "identity"}, track_counts={},
                            sentences=[dict(index=1, start=0, end=1000000, text=self.task["script"])],
                            cuts=[dict(start=0, end=1000000, source_start=0, source_end=1000000,
                                       path="source", sha256="identity")])
        self.enterContext(mock.patch.object(cut, "_load_current", return_value=self.current))
        self.enterContext(mock.patch.object(agent.media, "render", return_value={"proof": "bound"}))
        self.enterContext(mock.patch.object(agent.media, "audio_levels", return_value={"Narration": [-4]}))
        self.enterContext(mock.patch.object(agent.media, "sheets", side_effect=self.sheets))
        self.run = self.enterContext(mock.patch.object(agent.runner, "run", side_effect=self.respond))
        self.row = dict(index=1, frames=[2], verdict="PASS", observed="同包装铺满桌面", reason="囤货量感",
                        rhythm="随口播转场", continuity="开箱接桌面", repair="", uncovered=["未清点总量"])
        self.zoom = True
        self.prompts = []

    def sheets(self, directory, scope, proof, dense, *, verify):
        if dense == "native":
            return dict(index=1, frames=list(range(31)), fps=30, images={"sheet.jpg": "bound"},
                        frame_ids=[f"{i:064x}" for i in range(31)])
        return dict(index=1, frames=[0, 2] if dense else [0], fps=30, images={"sheet.jpg": "bound"})

    def respond(self, prompt, images, timeout, *, schema=None):
        self.prompts.append(prompt)
        packet = json.loads(prompt.splitlines()[-1])
        zoom = self.zoom and not packet["final_only"]
        reply = dict(request=packet["request"], revisit=[1] if zoom else [],
                     sentences=[] if zoom else [self.row])
        if schema == agent.runner.WEIPIN_RESPONSE:
            reply["experiments"] = []
            if packet["final_only"] and packet["sheets"][0].get("frame_ids"):
                def phase(a, b):
                    return dict(start_cue=1, start_frame=a, end_cue=1, end_frame=b)
                reply["experiments"] = [dict(indices=[1], same_experiment=True, tissue_outcome="clean",
                    observation="同次实验", phases=dict(pour=phase(0, 4), absorb=phase(3, 11),
                    press=phase(12, 13), lift=phase(14, 15), result=phase(16, 30)))]
        events = [{"type": "thread.started", "thread_id": str(uuid.uuid4())}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(reply)}},
                  {"type": "turn.completed"}]
        return b"\n".join(json.dumps(x).encode() for x in events)

    def check(self):
        return cut.check(self.draft, self.task, self.folder)

    def status(self, report):
        return cut.report_status(report, task=self.task, draft=self.draft, report_dir=self.folder)

    def test_agent_controls_replay_and_delivery_revalidates(self):
        with mock.patch.object(cut, "_semantic_plan", side_effect=AssertionError), \
                mock.patch.object(cut.catalog_continuity, "planned", side_effect=AssertionError), \
                mock.patch.object(cut, "_sentence_status", side_effect=AssertionError):
            r = self.check()
            self.assertEqual("PASS", self.status(r))
        self.assertEqual(len(r["turns"]), 2)
        self.assertNotEqual(*[turn["thread"] for turn in r["turns"]])
        self.assertNotIn("PRIVATE_SELECTION_REASON", self.prompts[0])
        self.assertEqual([66667], r["sentences"][0]["evidence_us"])
        path = self.folder / "catalog_agent_qc.json"
        cut._write(path, r)
        done = dict(drafts=["draft"], qc_reports=[dict(report=str(path), draft="draft", status="PASS")])
        with mock.patch("tools.acceptance.catalog_draft.windows_check") as technical:
            self.assertEqual([], delivery_gate.issues(self.home, self.task, done, self.home))
            technical.assert_called_once()
            technical.side_effect = ValueError("STALE_EDL")
            self.assertIn("QC_NOT_FORMAL", delivery_gate.issues(self.home, self.task, done, self.home))
        for key in ("timeline_sha256", "sources"):
            with mock.patch.dict(self.current, {key: "changed"}):
                self.assertEqual("UNCERTIFIED", self.status(r))
        with mock.patch.dict(self.task, product="其他商品"):
            self.assertEqual("UNCERTIFIED", self.status(r))
        with mock.patch.dict(os.environ, JY_CATALOG_QC_REVIEWER="legacy"):
            self.assertEqual("PASS", self.status(r))
        altered = copy.deepcopy(r)
        altered["sentences"][0]["review"]["reason"] = "manually approved"
        self.assertEqual("UNCERTIFIED", self.status(altered))
        (self.folder / "agent" / r["attempt"] / "turn-1.jsonl").write_bytes(b"{}")
        self.assertEqual("UNCERTIFIED", self.status(r))
        self.assertEqual(2, self.run.call_count)

    def test_content_rejection_and_uncertainty(self):
        self.task.update(category="zhipin", product="抽纸")
        self.row.update(verdict="FAIL", repair="换成可读规格", reason="没有标称")
        r = self.check()
        self.assertEqual("FAIL", self.status(r))
        self.assertEqual("UNCERTIFIED", self.status(dict(r, status="PASS")))
        self.row.update(verdict="UNCERTIFIED")
        self.assertEqual("UNCERTIFIED", self.check()["status"])
        self.assertEqual("UNCERTIFIED", self.status({"schema": cut.SCHEMA, "status": "PASS"}))

    def test_uncertified_for_bad_reply_and_cli_failure(self):
        for bad in ({"frames": [False]}, {"frames": [31]}, {"frames": []}, {"index": True},
                    {"observed": ""}, {"verdict": "FAIL"}, {"verdict": "pass"}, {"injected": 0}):
            with self.subTest(bad=bad), mock.patch.dict(self.row, bad):
                self.assertEqual("UNCERTIFIED", self.check()["status"])
        for error in (subprocess.TimeoutExpired("private", 1), FileNotFoundError("private"),
                      ValueError("QC_AGENT_AUTH"), lambda *a: b"bad json"):
            self.run.side_effect = error
            r = self.check()
            self.assertEqual("UNCERTIFIED", r["status"])
            self.assertNotIn("private", str(r))
            self.assertIn("error", r)
        self.run.side_effect = self.respond
        self.assertEqual("PASS", self.check()["status"])

    def test_mixed_explicit_categories_are_task_local(self):
        from concurrent.futures import ThreadPoolExecutor
        cases = [("zhipin", agent.SCHEMA), ("weipin", agent.SCHEMA), ("纸品", agent.SCHEMA),
                 ("卫品", agent.SCHEMA), ("general", cut.SCHEMA), ("other", cut.SCHEMA),
                 ("", cut.SCHEMA), (None, cut.SCHEMA), (["weipin"], cut.SCHEMA)]
        tasks = [dict(self.task, category=category, title="卫生巾", reviewer="agent")
                 for category, _ in cases]
        with mock.patch.dict(os.environ, JY_CATALOG_QC_REVIEWER="agent"), ThreadPoolExecutor(6) as pool:
            self.assertEqual(list(pool.map(cut.selected_schema, tasks * 5)), [s for _, s in cases] * 5)
            self.assertEqual(cut.reviewer({"product": "卫生巾"}), "legacy")
            for task in tasks[4:]:
                self.assertEqual(agent.check(self.draft, task, self.folder)["error"], "QC_AGENT_OUT_OF_SCOPE")
                self.assertEqual(cut.report_status({"schema": agent.SCHEMA}, draft=self.draft, task=task,
                                                   report_dir=self.folder), "UNCERTIFIED")
        self.run.assert_not_called()

    def test_unknown_backend_and_missing_media_do_not_dispatch(self):
        with mock.patch.dict(os.environ, JY_CATALOG_QC_REVIEWER="wrong"):
            self.assertEqual("PASS", self.check()["status"])
        self.run.reset_mock()
        cut._load_current.side_effect = ValueError("VIDEO_SOURCE_MISSING:private")
        self.assertEqual("VIDEO_SOURCE_MISSING", self.check()["error"])
        self.run.assert_not_called()

    def test_explicit_paper_and_hygiene_never_downgrade(self):
        for category in ("zhipin", "weipin", "纸品", "卫品"):
            task = dict(self.task, category=category)
            for env in ("legacy", "agent", "wrong", ""):
                with self.subTest(category=category, env=env), mock.patch.dict(
                        os.environ, JY_CATALOG_QC_REVIEWER=env):
                    self.assertEqual("agent", cut.reviewer(task))
                    self.assertEqual(agent.SCHEMA, cut.selected_schema(task))
                    self.assertEqual("UNCERTIFIED", cut.report_status(
                        {"schema": cut.SCHEMA, "model": cut.MODEL, "status": "PASS"},
                        draft=self.draft, task=task, report_dir=self.folder))
        with mock.patch.dict(os.environ, JY_CATALOG_QC_REVIEWER="legacy"), \
                mock.patch.object(cut, "_semantic_plan", side_effect=AssertionError("legacy invoked")):
            self.assertEqual("PASS", self.check()["status"])
        self.assertGreater(self.run.call_count, 0)

    def test_weipin_experiment_always_gets_native_frame_review(self):
        self.task["script"] = "快速吸收后不反渗。"
        self.current["sentences"][0]["text"] = self.task["script"]
        self.row.update(frames=[0], reason="可见吸收")
        self.zoom = False
        report = self.check()
        self.assertEqual("PASS", report["status"])
        self.assertEqual(agent.WEIPIN_PROTOCOL, report["protocol"])
        self.assertEqual(2, len(report["turns"]))
        self.assertEqual([False, "native"], [call.args[3] for call in agent.media.sheets.call_args_list])
        self.assertIn("提纸结果至少可见 15 个实际播放帧", self.prompts[1])
        self.assertEqual("PASS", self.status(report))
        self.assertEqual("UNCERTIFIED", self.status(dict(report, protocol="unknown")))

    def test_single_feature_does_not_force_complete_experiment(self):
        self.task["script"] = "吸收很快。"
        self.current["sentences"][0]["text"] = self.task["script"]
        self.row["frames"] = [0]
        self.zoom = False
        report = self.check()
        self.assertEqual("PASS", report["status"])
        self.assertEqual(1, len(report["turns"]))
        self.assertEqual([False], [call.args[3] for call in agent.media.sheets.call_args_list])

    def test_native_review_preserves_initial_rejection(self):
        self.task["script"] = "快速吸收后不反渗。"
        self.current["sentences"][0]["text"] = self.task["script"]
        def respond(prompt, images, timeout, *, schema=None):
            packet = json.loads(prompt.splitlines()[-1])
            row = dict(self.row, frames=[0], verdict="PASS", reason="可见吸收")
            if not packet["final_only"]:
                row.update(verdict="FAIL", reason="错品", repair="更换商品镜头")
            events = [{"type": "thread.started", "thread_id": str(uuid.uuid4())}, {"type": "turn.started"},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(
                          dict(request=packet["request"], revisit=[], sentences=[row], experiments=[]))}},
                      {"type": "turn.completed"}]
            return b"\n".join(json.dumps(x).encode() for x in events)
        self.run.side_effect = respond
        report = self.check()
        self.assertEqual("FAIL", report["status"])
        self.assertEqual("FAIL", report["sentences"][0]["review"]["verdict"])
        self.assertEqual("FAIL", self.status(report))

    def test_prior_agent_protocol_still_replays(self):
        self.zoom = False
        self.row["frames"] = [0]
        attempt = uuid.uuid4().hex
        directory = self.folder / "agent" / attempt
        directory.mkdir(parents=True)
        old = agent._review(self.draft, self.task, directory, deadline=agent.time.monotonic() + 20)
        self.assertNotIn("protocol", old)
        self.assertEqual("PASS", self.status(old))

    def test_native_review_expands_only_adjacent_continuous_source(self):
        def scope(index, text, sha, start, end):
            return dict(indices=[index], texts=[text], windows=[dict(sha256=sha, source_start=start,
                        source_end=end, target_start=start, target_end=end)])
        scopes = [scope(1, "前段展示", "a", 0, 100), scope(2, "快速吸收", "a", 100, 200),
                  scope(3, "不反渗", "b", 200, 300), scope(4, "透气结构", "c", 300, 400)]
        self.assertEqual({1, 2, 3}, agent._native_revisit(scopes))
        self.assertEqual([[2, 3]], agent._native_groups(scopes))
        self.assertEqual(set(), agent._native_revisit(scopes[1:2]))
        self.assertEqual(set(), agent._native_revisit(scopes[3:]))

    def test_complete_experiment_gate_accumulates_phases_across_cues(self):
        scopes = [dict(indices=[1], texts=["倒液后快速吸收"], approved=None),
                  dict(indices=[2], texts=["按压后不反渗"], approved=None)]
        sheets = [dict(index=1, fps=30, frames=list(range(16)),
                       frame_ids=[f"{i:064x}" for i in range(16)]),
                  dict(index=2, fps=30, frames=list(range(15)),
                       frame_ids=[f"{i:064x}" for i in range(16, 31)])]
        def phase(a, b, c=1, d=1):
            return dict(start_cue=c, start_frame=a, end_cue=d, end_frame=b)
        experiment = dict(indices=[1, 2], same_experiment=True, tissue_outcome="clean", observation="同次",
                          phases=dict(pour=phase(0, 4), absorb=phase(3, 11), press=phase(12, 13),
                                      lift=phase(14, 15), result=phase(0, 14, 2, 2)))
        response = dict(sentences=[dict(verdict="PASS"), dict(verdict="PASS")], experiments=[experiment])
        agent._gate_native_experiments(response, sheets, scopes)
        self.assertEqual(["PASS", "PASS"], [r["verdict"] for r in response["sentences"]])
        for alter in ("missing", "short", "other_experiment", "stained", "duplicate"):
            with self.subTest(alter=alter):
                data = copy.deepcopy(response)
                frames = copy.deepcopy(sheets)
                if alter == "missing":
                    data["experiments"] = []
                elif alter == "short":
                    data["experiments"][0]["phases"]["result"]["end_frame"] = 13
                elif alter == "other_experiment":
                    data["experiments"][0]["same_experiment"] = False
                elif alter == "stained":
                    data["experiments"][0]["tissue_outcome"] = "stained"
                else:
                    frames[1]["frame_ids"][1] = frames[1]["frame_ids"][0]
                agent._gate_native_experiments(data, frames, scopes)
                self.assertEqual(["UNCERTIFIED", "UNCERTIFIED"], [r["verdict"] for r in data["sentences"]])
        self.assertEqual([], agent._native_groups([dict(indices=[1], texts=["吸收力强"], approved=None)]))
        self.assertEqual([], agent._native_groups([dict(indices=[1], texts=["透气结构"], approved=None)]))
        approved = [dict(scope, approved="指定展示") for scope in scopes]
        self.assertEqual([], agent._native_groups(approved))

    def test_native_sheets_cover_every_playback_frame_and_replay(self):
        import numpy as np
        class Capture:
            def __init__(self, changed=False):
                self.i, self.changed = 0, changed
            def read(self):
                if self.i >= 33:
                    return False, None
                value = self.i + (1 if self.changed and self.i == 10 else 0)
                self.i += 1
                return True, np.full((8, 4, 3), value, dtype=np.uint8)
            def release(self):
                pass
        scope = dict(indices=[1], start=0, windows=[dict(target_start=0, target_end=1100000)])
        proof = {"output": {"fps": 30, "frames": 33}}
        fake = SimpleNamespace(VideoCapture=lambda *_: Capture(), CAP_FFMPEG=0, COLOR_BGR2RGB=0,
                               cvtColor=lambda frame, _: frame)
        with mock.patch.dict("sys.modules", cv2=fake):
            sheet = _SHEETS(self.home, scope, proof, "native", verify=False)
            self.assertEqual(list(range(33)), sheet["frames"])
            self.assertEqual(2, len(sheet["images"]))
            self.assertEqual(sheet, _SHEETS(self.home, scope, proof, "native", verify=True))
        fake.VideoCapture = lambda *_: Capture(changed=True)
        with mock.patch.dict("sys.modules", cv2=fake):
            with self.assertRaisesRegex(ValueError, "QC_SHEET_CHANGED"):
                _SHEETS(self.home, scope, proof, "native", verify=True)

    def test_concurrent_agent_admission_and_release(self):
        released = []
        token = agent.release_build.set(lambda: released.append(True))
        try:
            with agent.slot("catalog_agent", 1, timeout=0, slot_dir=self.home / "slots") as first:
                self.assertTrue(first.acquired)
                with mock.patch.dict(os.environ, JY_VISION_SLOTS="2"):
                    result = self.check()
            self.assertEqual(released, [True])
            self.assertEqual(result["requested_model"], "gpt-6.1-terra")
            self.assertEqual(result["reasoning_effort"], "medium")
            self.assertEqual("UNCERTIFIED", self.status(dict(result, requested_model="other")))
        finally:
            agent.release_build.reset(token)

    def test_shared_agent_gate_and_task_deadline(self):
        with agent.slot("catalog_agent", 1, timeout=0, slot_dir=self.home / "slots") as held:
            self.assertTrue(held.acquired)
            with mock.patch.dict(os.environ, JY_VISION_SLOTS="1", JY_TASK_DEADLINE_TS=str(agent.time.time() + .05)):
                result = self.check()
            self.assertEqual("QC_AGENT_QUEUE_TIMEOUT", result["error"])
            self.assertEqual("UNCERTIFIED", result["status"])
            self.run.assert_not_called()
            agent.media.render.assert_not_called()
        self.assertEqual("PASS", self.check()["status"])
        self.assertIsNone(cut._media_deadline.get())

    def test_media_and_agent_timeout_are_distinct_and_retryable(self):
        timeout = subprocess.TimeoutExpired("private", 1)
        for target, code in [(agent.media.render, "QC_AGENT_RENDER_TIMEOUT_CUE_1"),
                             (agent.media.audio_levels, "QC_AGENT_AUDIO_TIMEOUT"),
                             (self.run, "QC_AGENT_TURN_0_TIMEOUT")]:
            with self.subTest(code=code):
                previous = target.side_effect
                target.side_effect = timeout
                try:
                    report = self.check()
                finally:
                    target.side_effect = previous
                self.assertEqual("UNCERTIFIED", report["status"])
                self.assertEqual(code, report["error"])
                self.assertNotIn("private", str(report))
                self.assertIsNone(cut._media_deadline.get())
        self.assertEqual("PASS", self.check()["status"])

    def test_agent_media_deadline_propagates_to_render_threads_only(self):
        observed = []
        def timed(*args, **kwargs):
            observed.append(cut._media_timeout(180))
            return {"proof": "bound"}
        agent.media.render.side_effect = timed
        with mock.patch.dict(os.environ, JY_QC_AGENT_TIMEOUT_S="30"):
            self.assertEqual("PASS", self.check()["status"])
        self.assertTrue(0 < observed[0] <= 30)
        self.assertEqual(180, cut._media_timeout(180))

    def test_cumulative_alignment_rechecks_same_window(self):
        # Use the actual render adapter and fake only the media encoder.
        with mock.patch.object(cut, "_ensure_render", side_effect=[
                ValueError("CUT_FRAME_COVERAGE_INCOMPLETE"), {"ok": True}]) as encode:
            scope = next(agent.media.scopes(self.current, self.task))
            original = copy.deepcopy(scope["windows"])
            self.assertEqual({"ok": True}, _RENDER(self.home, scope, verify=False))
            self.assertEqual(2, encode.call_count)
            self.assertEqual(original, [{k: v for k, v in w.items() if k != "source_clock"}
                                        for w in scope["windows"]])

    def test_runner_does_not_inherit_editing_tools_or_secrets(self):
        self.run.side_effect = None
        path = self.home / "sample.jpg"
        path.write_bytes(b"example")
        with mock.patch.dict(os.environ, NAS_PASSWORD="sentinel", JY_QWEN_API_KEY="sentinel"), \
                mock.patch.object(agent.runner, "executable", return_value="codex.exe"), \
                mock.patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b"ok")) as child:
            self.assertEqual(b"ok", _RUN("prompt", [path], 23))
        args = child.call_args.args[0]
        self.assertEqual(args[args.index("--model")+1], "gpt-6.1-terra")
        self.assertIn('model_reasoning_effort="medium"', args)
        self.assertIn("--ephemeral", args)
        self.assertIn("--ignore-user-config", args)
        self.assertIn("read-only", args)
        self.assertIn(str(path.resolve()), args)
        self.assertNotIn("sentinel", child.call_args.kwargs["env"].values())

    def test_runner_passes_experiment_schema_to_independent_reviewer(self):
        self.run.side_effect = None
        path = self.home / "sample.jpg"
        path.write_bytes(b"example")
        received = []
        def child(args, **kwargs):
            schema = Path(args[args.index("--output-schema") + 1])
            received.append(json.loads(schema.read_text(encoding="utf8")))
            return SimpleNamespace(returncode=0, stdout=b"ok")
        with mock.patch.object(agent.runner, "executable", return_value="codex.exe"), \
                mock.patch.object(subprocess, "run", side_effect=child):
            self.assertEqual(b"ok", _RUN("prompt", [path], 23, schema=agent.runner.WEIPIN_RESPONSE))
        self.assertEqual([agent.runner.WEIPIN_RESPONSE], received)


_RENDER = agent.media.render
_RUN = agent.runner.run
_SHEETS = agent.media.sheets
