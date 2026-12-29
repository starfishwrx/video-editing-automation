"""Offline subprocess fixtures. No credentials, external I/O or production worker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.workflow import grouped as g, group_worker as child


def fake_child(path, stage):
    task = g.ledger._read(path)
    rid = task["record_id"]
    home = Path(os.environ["TEST_GROUP_HOME"])
    log = home / "events"
    done = path.with_name("done.json")

    def trace(kind):
        with g.common.file_lock(log):
            with log.open("a", encoding="utf8") as stream:
                stream.write(json.dumps([time.time(), os.getpid(), rid, stage, kind]) + "\n")

    def build(t, **kw):
        assert os.environ["JY_SKIP_SHIP"] == "1"
        assert os.environ["LARK_TABLE_ID"] == t["lark_table_id"]
        trace("start")
        if rid.startswith("W"):
            limit = time.time() + 12
            while not (home / "paper-start").exists() and time.time() < limit:
                time.sleep(.03)
        if rid == "P":
            (home / "paper-start").touch()
        time.sleep(.25)
        passed = rid != "qc-fail"
        status = "PASS" if passed else "FAIL"
        report = path.parent / "report" / rid / "lean_review.json"
        g.ledger._write(report, dict(status=status, draft=rid))
        g.ledger._write(done, dict(record_id=rid, run_id="run-" + rid, delivery_mode=t["delivery_mode"],
                                   status="PREVIEW_READY" if passed else "PARTIAL", drafts=[rid],
                                   failures=[dict(type="local_only")],
                                   qc_reports=[dict(draft=rid, status=status, report=str(report))]))
        trace("end")

    def resume(t, *, delivery_only):
        assert delivery_only and stage == "delivery" and os.environ.get("JY_SKIP_SHIP") != "1"
        trace("start")
        time.sleep(.12)
        receipt = g.ledger._read(done)
        if rid == "retry" and not (home / "retry").exists():
            (home / "retry").touch()
            trace("fail")
            raise RuntimeError("simulated delivery outage")
        receipt.update(status="OK", terminal_state="DELIVERED", distribution_status="SHIPPED_VERIFIED",
                       distribution_receipts=[dict(draft_name=rid, nas_target="offline", status="VERIFIED",
                                                   shared_media_references_verified=True)])
        from tools.workflow.closed_loop import digest
        g.ledger._write(done.with_name("table_update_receipt.json"),
                        dict(ok=True, status="TABLE_UPDATE_VERIFIED", record_id=rid, task_id=rid,
                             task_identity=digest(t), write_acknowledged=True, readback_verified=True))
        g.ledger._write(done, receipt)
        trace("end")

    fake = types.SimpleNamespace(SKIP_SHIP=os.environ.get("JY_SKIP_SHIP") == "1",
                                 DRAFTS=home, process_task=build, resume_task_qc=resume)
    def catalog(t, *, stage, worker):
        if stage == "build":
            g.ledger._write(done.with_name("task.json"), t)
            g.ledger._write(done.parent / "eval/active_contract.json", {})
            build(t)
            receipt = g.ledger._read(done)
            if receipt["status"] == "PREVIEW_READY" and t["delivery_mode"] == "formal":
                receipt.update(failures=[], terminal_state="QC_READY_FOR_DELIVERY", resume_stage="delivery")
                g.ledger._write(done, receipt)
        else:
            resume(t, delivery_only=True)
        return {}
    with patch.dict(sys.modules, batch_worker=fake), patch.object(child.delivery_gate, "issues", return_value=[]), \
         patch("tools.workflow.catalog_intake", types.SimpleNamespace(process=catalog), create=True):
        child.run(path, stage)


def simulation(queue, work):
    def launch(path, stage, env, policy):
        subprocess.run([sys.executable, __file__, "child", str(path), stage], check=True, env=env, timeout=45)

    with (patch.object(g, "launch", launch), patch.object(g, "preflight", return_value={}),
          patch("tools.workflow.catalog_intake.qc_status", lambda report, **kw: report["status"])):
        print(json.dumps(g.run_once(queue, work)))


def task(rid):
    group = "weipin" if rid.startswith("W") else "zhipin"
    return dict(record_id=rid, task_id=rid, category=group, lark_table_id="test-" + group,
                catalog_draft={"edl": "example"}, script="offline", delivery_mode="preview" if rid == "preview" else "formal")


class GroupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("JY_", "LARK_", "NAS_"))}
        self.env.update(TEST_GROUP_HOME=temp.name, JY_SLOT_DIR=str(self.home / "slots"),
                        JY_DRAFT_ROOT=str(self.home / "drafts"), PYTHONUTF8="1")

    def start(self, name, ids, **extra):
        queue = self.home / (name + ".json")
        queue.write_text(json.dumps([task(r) for r in ids]), encoding="utf8")
        return subprocess.Popen([sys.executable, __file__, "batch", str(queue), str(self.home / name)],
                                cwd=ROOT, env={**self.env, **extra}, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf8")

    def result(self, p):
        out, err = p.communicate(timeout=180)
        self.assertEqual(p.returncode, 0, err)
        return json.loads(out)

    def events(self):
        path = self.home / "events"
        return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []

    def test_qc_attempt_retries_only_atomic_replace(self):
        order = task("retry")
        path = self.home / "pipeline_state.json"
        g.note_attempt(order, self.home, "build", "NEW_TASK")
        replace = os.replace
        attempts = []

        def busy_once(src, dst):
            attempts.append((src, dst))
            if len(attempts) == 1:
                raise PermissionError("busy")
            replace(src, dst)

        with patch.object(os, "replace", busy_once):
            self.assertEqual(1, g.note_attempt(order, self.home, "qc", "REUSE_LOCAL_DRAFTS"))
        self.assertEqual(2, len(attempts))
        self.assertEqual(attempts[0], attempts[1])
        before = path.read_bytes()
        self.assertEqual(1, g.state_at(path)["records"]["retry"]["qc_attempts"])
        with patch.object(os, "replace", side_effect=PermissionError("busy")), patch.object(time, "sleep"):
            with self.assertRaises(PermissionError):
                g.note_attempt(order, self.home, "qc", "REUSE_LOCAL_DRAFTS")
        self.assertEqual(before, path.read_bytes())
        self.assertFalse(list(self.home.glob("*.tmp")))

    def test_concurrent(self):
        big = self.start("large", ["W%02d" % i for i in range(20)])
        deadline = time.time() + 30
        while time.time() < deadline and len(self.events()) < 8 and big.poll() is None:
            time.sleep(.05)
        small = self.start("small", ["P"])
        dup = self.start("dup", ["W00"])
        a, b, c = [self.result(p) for p in (big, small, dup)]
        self.assertEqual(a["status"], "OK", a)
        self.assertEqual(b["status"], "OK", b)
        self.assertEqual(c["status"], "ERROR", c)
        events = self.events()
        active = {"build": 0, "delivery": 0}
        peak = active.copy()
        for t, pid, rid, stage, event in events:
            active[stage] += 1 if event == "start" else -1
            peak[stage] = max(peak[stage], active[stage])
        paper = next(t for t, _, rid, stage, kind in events if (rid, stage, kind) == ("P", "build", "start"))
        finish = max(t for t, _, rid, stage, kind in events if rid.startswith("W") and stage == "build")
        self.assertLess(paper, finish)
        self.assertEqual(peak, {"build": 9, "delivery": 0})
        self.assertEqual(sum(e[3:] == ["build", "start"] for e in events), 21)
        self.assertEqual(sum(e[3:] == ["delivery", "end"] for e in events), 0)
        self.assertEqual(len(set(row["group"] for row in a["tasks"])), 4)
        shipped = self.result(self.start("large", ["W%02d" % i for i in range(20)], CATALOG_BOT_STAGE="ship"))
        shipped_paper = self.result(self.start("small", ["P"], CATALOG_BOT_STAGE="ship"))
        self.assertEqual(shipped["status"], "OK", shipped)
        self.assertEqual(shipped_paper["status"], "OK", shipped_paper)
        events = self.events()
        active_delivery = peak_delivery = 0
        for _, _, _, stage, event in events:
            if stage == "delivery":
                active_delivery += 1 if event == "start" else -1
                peak_delivery = max(peak_delivery, active_delivery)
        self.assertEqual(peak_delivery, 1)
        self.assertEqual(sum(e[3:] == ["delivery", "end"] for e in events), 21)
        print(json.dumps(dict(pids=[big.pid, small.pid], paper_start=paper, last_build=finish,
                              peak=peak, events=events)))

    def test_rejected_stage_preserves_receipt(self):
        order = task("forged")
        folder = self.home / "forged"
        saved = dict(record_id="forged", run_id="run", status="PREVIEW_READY",
                     delivery_mode="formal", drafts=["D"], resume_stage="delivery",
                     qc_reports=[dict(draft="D", status="PASS", report=str(self.home / "lean_review.json"))])
        g.ledger._write(folder / "done.json", saved)
        fake = types.SimpleNamespace(SKIP_SHIP=False, DRAFTS=self.home)
        with patch.dict(sys.modules, batch_worker=fake), patch.dict(os.environ, JY_DISPATCH_DELIVERY_RUN="run",
                                                                  CATALOG_BOT_STAGE="ship"):
            with self.assertRaisesRegex(ValueError, "DELIVERY_EVIDENCE_INVALID"):
                child.invoke(order, "delivery", folder)
        self.assertEqual(g.ledger._read(folder / "done.json"), saved)

    def test_isolation_replay_and_retry(self):
        rows = ["qc-fail", "preview", "retry", "valid", "valid"]
        first = self.result(self.start("batch", rows, JY_TASK_WORKERS="2"))
        self.assertEqual([t["status"] for t in first["tasks"]],
                         ["ERROR", "DISPATCHED", "DISPATCHED", "DISPATCHED", "SKIPPED"], first)
        shipped = self.result(self.start("batch", rows, CATALOG_BOT_STAGE="ship"))
        self.assertEqual([shipped["tasks"][i]["status"] for i in (2, 3)], ["ERROR", "DISPATCHED"])
        replay = self.result(self.start("batch", rows, CATALOG_BOT_STAGE="ship"))
        self.assertEqual(replay["tasks"][2]["formal_deliveries"], 1, replay)
        self.assertEqual(replay["tasks"][0]["reason"], "QC_FAILED_REQUIRES_RECOVERY")
        self.assertEqual(replay["tasks"][3]["reason"], "ALREADY_COMPLETED")
        self.result(self.start("held", ["skip"], JY_SKIP_SHIP="1"))
        held = self.result(self.start("held", ["skip"], JY_SKIP_SHIP="1"))
        self.assertEqual(held["tasks"][0]["reason"], "LOCAL_ONLY")
        self.result(self.start("other", ["valid"]))
        deliveries = [rid for _, _, rid, s, k in self.events() if s == "delivery" and k == "start"]
        self.assertCountEqual(deliveries, ["valid", "retry", "retry"])
        self.assertEqual(sum(s == "build" and k == "start" for _, _, _, s, k in self.events()), 5)

    def test_saturated_processes_and_table_identity(self):
        a = self.start("first", ["a", "b", "c"], JY_TASK_WORKERS="2")
        b = self.start("second", ["d", "e", "f"], JY_TASK_WORKERS="2")
        self.assertEqual(self.result(a)["status"], "OK")
        self.assertEqual(self.result(b)["status"], "OK")
        active = peak = 0
        for _, _, _, stage, what in self.events():
            if stage == "build":
                active += 1 if what == "start" else -1
                peak = max(peak, active)
        self.assertLessEqual(peak, 2)
        self.assertEqual(active, 0)
        with self.assertRaisesRegex(ValueError, "TABLE_MISMATCH"):
            g.table(dict(task("a"), table_id="another"))
        self.assertFalse(child.ready(task("a"), dict(record_id="a", run_id="a", drafts=["a"],
                         delivery_mode="formal", qc_reports=[dict(draft="a", status="FAIL", report="x")])))

    def test_legacy_resume(self):
        order = task("old")
        work = self.home / "work"
        path = self.home / "local/grouped-bots/legacy.json"
        legacy_key = g.digest(order["lark_table_id"], "old")
        g.ledger._write(path, {legacy_key:dict(work=str(work), draft_root=self.env["JY_DRAFT_ROOT"],
                                              task_digest=g.digest("old"))})
        g.ledger._write(work / "pipeline_state.json", dict(schema_version=1, records={
            "old":dict(input_key=g.ledger._input_key(order), retryable=True)}))
        with patch.dict(os.environ, self.env), patch.object(g.common, "ROOT", self.home):
            self.assertEqual(g.plan(order, work)[2:], ("build", "NEW_TASK"))
            with self.assertRaisesRegex(ValueError, "LEGACY_ORDER"):
                g.plan(order, self.home / "other")
            prior = dict(input_key=g.ledger._input_key(order), build_attempts=1,
                         last_stage="build", last_attempt_at="paused")
            g.ledger._write(work / "pipeline_state.json", dict(schema_version=1, records={"old":prior}))
            legacy = g.ledger._read(path)
            legacy[legacy_key]["material_pause"] = dict(at="paused", input_key=prior["input_key"])
            g.ledger._write(path, legacy)
            (self.home / "drafts").mkdir()
            (work / "batch_dispatch_progress.jsonl").touch()
            g.ledger._write(work / "products" / "test" / "manifest.json", {})
            self.assertIsNone(g.plan(order, work)[2])
            g.ledger._write(work / "old/eval/active_contract.json", {})
            g.ledger._write(work / "old/task.json", order)
            g.ledger._write(work / "old/done.json", dict(drafts=["old"], status="PARTIAL",
                            qc_reports=[dict(status="FAIL")]))
            self.assertEqual(g.plan(order, work)[2:], (None, "QC_FAILED_REQUIRES_RECOVERY"))

    def test_skill_entry(self):
        for cat, ids in [("zhipin", ["P"]), ("weipin", ["W1", "W2"])]:
            queue = self.home / (cat + ".json")
            queue.write_text(json.dumps([dict(task(i), catalog_draft={"edl": "example"}) for i in ids]))
            cmd = ["pwsh", "-NoProfile", "-File", str(ROOT / "scripts/run_grouped.ps1"),
                   "-WorkRoot", str(self.home / cat), "-DraftRoot", str(self.home / "drafts"),
                   "-PythonPath", sys.executable, "-QueuePath", str(queue), "-DryRun"]
            if cat == "zhipin":
                cmd += ["-RecordId", "P"]
            result = json.loads(subprocess.check_output(cmd, cwd=self.home, env=self.env, encoding="utf8"))
            self.assertEqual(result["engine"], "grouped")
            self.assertEqual([r["status"] for r in result["tasks"]], ["PLANNED"] * len(ids))
            self.assertFalse((self.home / cat).exists())


if __name__ == "__main__":
    if sys.argv[1:2] == ["batch"]:
        simulation(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:2] == ["child"]:
        fake_child(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
