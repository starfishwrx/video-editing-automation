"""Independent, finite bot runs. Share resources per stage and ownership per record."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from tools import batch_dispatch as common, first_pass
from tools.workflow import ledger, group_worker, runtime_routes
from tools.acceptance.delivery_gate import requested_mode


def table(task):
    a, b = (str(task.get(k) or "").strip() for k in ("lark_table_id", "table_id"))
    if a and b and a != b:
        raise ValueError("TASK_TABLE_MISMATCH")
    value = a or b or os.environ.get("LARK_TABLE_ID", "").strip()
    if requested_mode(task) == "formal" and not value:
        raise ValueError("TASK_TABLE_REQUIRED")
    return value


def bind(task, work):
    task = common.edit_plan.bind(task, work)
    if not task.get("lark_table_id") and task.get("table_id"):
        task = dict(task, lark_table_id=table(task))
    return task


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def state_at(path):
    state = ledger._read(path) if path.exists() else {"schema_version": 1, "records": {}}
    if state.get("schema_version") != 1 or not isinstance(state.get("records"), dict):
        raise ValueError("PIPELINE_STATE_INVALID")
    records = {k.casefold(): v for k, v in state["records"].items()}
    if len(records) != len(state["records"]):
        raise ValueError("PIPELINE_STATE_RECORD_CASE_COLLISION")
    state["records"] = records
    return state


def plan(task, work):
    protected = common.ROOT / "local" / "grouped-bots" / "legacy.json"
    prior_order = None
    if protected.is_file():
        prior_order = ledger._read(protected).get(digest(table(task), task["record_id"].casefold()))
        if prior_order and (work.resolve() != Path(prior_order["work"]).resolve()
                            or Path(os.environ["JY_DRAFT_ROOT"]).resolve() != Path(prior_order["draft_root"]).resolve()
                            or digest(task.get("task_id") or task["record_id"]) != prior_order["task_digest"]):
            raise ValueError("LEGACY_ORDER_USE_ORIGINAL_RUN")
    root = first_pass.revision_work_root(task, work)
    prior = state_at(root / "pipeline_state.json")["records"].get(task["record_id"].casefold(), {})
    stage, reason = ledger._plan(task, root, prior)
    if prior_order and root == work:
        if (stage == "build" and reason == "NEW_TASK"
                and prior_order.get("blocked_input") == ledger._input_key(task)):
            return root, prior, None, "MATERIAL_REPAIR_REQUIRED"
    if stage in {"delivery", "qc"} and os.environ.get("JY_SKIP_SHIP", "").strip() == "1":
        done = ledger._read(root / task["record_id"] / "done.json")
        if stage == "delivery" or (done.get("status") == "PREVIEW_READY" and group_worker.ready(task, done)):
            return root, prior, None, "LOCAL_ONLY"
    return root, prior, stage, reason


def note_attempt(task, root, stage, reason, **updates):
    rid = task["record_id"].casefold()
    path = root / "pipeline_state.json"
    root.mkdir(exist_ok=True, parents=True)
    with common.file_lock(path):
        state = state_at(path)
        row = state["records"].setdefault(rid, {"input_key": ledger._input_key(task)})
        if stage and reason == "PREFLIGHT_ONLY":
            key = stage + "_attempts"
            row[key] = max(0, int(row.get(key, 0)) - 1)
            row["retryable"] = True
        elif stage:
            if reason == "OPERATOR_BGM_AUTO_AFTER_PREFLIGHT":
                from tools.workflow.bgm_preflight_recovery import authorized_amendment
                change = authorized_amendment(task, root, row)
                if not change:
                    raise ValueError("BGM_PREFLIGHT_AMENDMENT_CHANGED")
                row.setdefault("input_amendments", []).append({**change, "applied_at": ledger._now()})
                row["input_key"] = change["new_input_key"]
            if reason == "CATALOG_NEW_DRAFT_REVISION":
                row["input_key"] = ledger._input_key(task)
            key = stage + "_attempts"
            row[key] = int(row.get(key, 0)) + 1
            row.update(last_stage=stage, last_attempt_at=ledger._now(), retryable=False)
        row.update(updates)
        # Concurrent Windows readers can briefly prevent replacement. Retry
        # the same atomic write under the lock, never the QC or delivery job.
        common.atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return row.get(str(stage) + "_attempts")


def preflight(task, stage):
    if stage == "build" and "catalog_draft" not in task:
        raise ValueError("EDIT_PLAN_REQUIRED")
    if stage == "build" and common.edit_plan.planned(task):
        error = common._voice_error(task) or common._bgm_error(task)
        if error:
            raise ValueError(error)
    result = common._production_preflight(task, check_narration=stage == "build")
    if not result.get("ready"):
        raise ValueError("ENVIRONMENT_PRECHECK_FAILED: " + str(result.get("reason")))
    return result.get("runtime")


def launch(path, stage, env, policy):
    log = path.parent / ("dispatch_delivery.log" if stage == "delivery" else "dispatch_worker.log")
    with log.open("a", encoding="utf8") as stream:
        result = subprocess.run([sys.executable, "-X", "utf8", "-m", "tools.workflow.group_worker",
                                 str(path), stage], cwd=common.ROOT, env=env,
                                stdout=stream, stderr=subprocess.STDOUT, timeout=2 * policy.task_timeout + 60)
    if result.returncode:
        raise RuntimeError(f"{stage} failed ({result.returncode}), see {log}")


class Groups:
    def __init__(self, work, run_id):
        self.work, self.run_id = work, run_id
        from dataclasses import replace
        configured = common.load_policy()
        default = common.RuntimePolicy()
        self.policy = replace(configured, task_workers=min(configured.task_workers, default.task_workers),
                              prep_workers=min(configured.prep_workers, default.prep_workers),
                              vision_slots=min(configured.vision_slots, default.vision_slots), delivery_workers=1)
        self.slots = Path(self.policy.slot_dir)
        self.policy_path = work / "group_runs" / run_id / "policy.json"
        self.guard = threading.Lock()
        self.delivery = ThreadPoolExecutor(max_workers=1, thread_name_prefix="delivery")
        self.pending = []

    def event(self, row, stage, status, **fields):
        entry = dict(record_id=row["record_id"], group=row["group"], stage=stage,
                     status=status, at=time.time(), run_id=self.run_id, **fields)
        row.setdefault("results", []).append(entry)
        path = self.work / "batch_dispatch_progress.jsonl"
        with common.file_lock(path):
            with path.open("a", encoding="utf8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def claim(self, task, stack):
        rid = task["record_id"].casefold()
        scope = table(task)
        identity = digest(scope, rid)
        default = Path(os.environ.get("JY_PIPE_ROOT", self.slots)) / "work" / "group_records"
        owners = runtime_routes.registry(common.ROOT, default)
        owners.mkdir(parents=True, exist_ok=True)
        for key in (identity, digest(str(self.work).casefold(), rid)):
            stack.enter_context(common.file_lock(owners / key, timeout=0))
        path = owners / (identity + ".json")
        location = owners / (digest(str(self.work).casefold(), rid) + ".json")
        if location.exists() and ledger._read(location).get("identity") != identity:
            raise ValueError("WORK_RECORD_BOUND_TO_ANOTHER_TABLE")
        expected = dict(work=str(self.work), draft_root=str(Path(os.environ["JY_DRAFT_ROOT"]).resolve()),
                        task_id=task.get("task_id") or task["record_id"], category=task.get("category"))
        if path.exists():
            owner = ledger._read(path)
            if owner != expected:
                raise ValueError("ORDER_ALREADY_BOUND: " + str(owner.get("work")))
        return path, expected, location, identity

    def environment(self, task, root):
        env = common._child_env(self.policy_path, self.policy, task)
        env.update(JY_WORK_ROOT=str(root), JY_EVIDENCE_BATCH_ID=self.run_id,
                   JY_FIRST_PASS_RECORD=task["record_id"], LARK_TABLE_ID=table(task))
        for key in ("JY_SHARED_ANALYSIS_FILE", "JY_GROUP_DEFER", "JY_DISPATCH_DELIVERY_RUN"):
            env.pop(key, None)
        return env

    def deliver(self, stack, task, root, row, run):
        with stack:
            try:
                path = root / task["record_id"] / "task.json"
                saved = ledger._read(path)
                done = ledger._read(path.with_name("done.json"))
                if (saved.get("record_id") != task["record_id"] or table(saved) != table(task)
                        or not group_worker.ready(saved, done) or done["run_id"] != run
                        or done.get("resume_stage") != "delivery"):
                    raise ValueError("INVALID_FROZEN_DELIVERY")
                env = self.environment(task, root)
                env["JY_DISPATCH_DELIVERY_RUN"] = run
                self.event(row, "delivery", "QUEUED")
                launch(path, "delivery", env, self.policy)
                receipt = ledger._read(path.with_name("done.json"))
                from tools.workflow.closed_loop import digest as task_digest
                proof = ledger._read(path.with_name("table_update_receipt.json"))
                if (proof.get("ok") is not True or proof.get("status") != "TABLE_UPDATE_VERIFIED"
                        or proof.get("record_id") != task["record_id"]
                        or proof.get("task_id") != (task.get("task_id") or task["record_id"])
                        or proof.get("write_acknowledged") is not True or proof.get("readback_verified") is not True
                        or proof.get("task_identity") != task_digest(saved)):
                    raise ValueError("TABLE_RECEIPT_UNVERIFIED")
                count = common.formal_delivery_count(receipt, saved)
                if (receipt.get("status") != "OK" or receipt.get("terminal_state") != "DELIVERED"
                        or receipt.get("record_id") != task["record_id"] or receipt.get("run_id") != run
                        or count != int(task.get("count") or 1)):
                    raise ValueError("FORMAL_RECEIPT_INCOMPLETE")
                row.update(status="DISPATCHED", formal_deliveries=count)
                self.event(row, "delivery", "OK", formal_deliveries=count, verified_draft_deliveries=count)
            except Exception as exc:
                row.update(status="ERROR", error=str(exc), resume_stage="delivery")
                self.event(row, "delivery", "ERROR", error=str(exc), formal_deliveries=0)

    def one(self, task, row):
        stage = "preflight"
        with ExitStack() as stack:
            try:
                task = bind(task, self.work)
                owner, identity, location, binding = self.claim(task, stack)
                version_root = first_pass.revision_work_root(task, self.work)
                route = runtime_routes.resolve(common.ROOT, task, self.work, version_root, binding)
                if route:
                    if "skip" in route:
                        row.update(status="SKIPPED", reason=route["skip"])
                        return
                    row.update(bound_runtime=route["runtime"], bound_entry=route["entry"])
                    if route["entry"].endswith("run_pipeline.ps1"):
                        stack.enter_context(common.file_lock(version_root / "pipeline_state.json"))
                    row.update(runtime_routes.run(route, task, self.work))
                    return
                root, prior, stage, reason = plan(task, self.work)
                rid = task["record_id"]
                row.update(stage=stage, reason=reason, work_root=str(root))
                if not stage:
                    row.update(status="SKIPPED")
                    return
                explicit_ship = os.environ.get("CATALOG_BOT_STAGE") == "ship"
                if stage not in {"build", "qc", "delivery"}:
                    raise ValueError("INVALID_STAGE")
                if explicit_ship and stage != "delivery":
                    raise ValueError("SHIP_REQUIRES_REVIEWED_DRAFT")
                path = root / rid / "task.json"
                done_path = path.with_name("done.json")
                previous = ledger._read(done_path) if done_path.exists() else {}
                frozen = ledger._read(path) if stage != "build" else task
                if frozen.get("record_id") != rid or table(frozen) != table(task):
                    raise ValueError("TASK_SNAPSHOT_IDENTITY_CHANGED")
                skip = (not explicit_ship or os.environ.get("JY_SKIP_SHIP", "").strip() == "1"
                        or requested_mode(task) != "formal")
                if stage == "delivery" and skip:
                    row.update(status="SKIPPED", reason="LOCAL_ONLY")
                    return
                if stage == "build" and "catalog_draft" not in task:
                    raise ValueError("EDIT_PLAN_REQUIRED")
                row["runtime"] = preflight(frozen, stage)
                if not owner.exists():
                    ledger._write(owner, identity)
                if not location.exists():
                    ledger._write(location, {"identity": binding})
                env = self.environment(task, root)
                cohort = first_pass.recovered_cohort(task, previous) or self.run_id
                env["JY_FIRST_PASS_COHORT"] = cohort
                row["attempt"] = note_attempt(task, root, stage, reason)
                if stage != "delivery":
                    if stage == "build":
                        if "catalog_draft" in task:
                            path = path.with_name("catalog_candidate.json")
                        ledger._write(path, task)
                    env.update(JY_SKIP_SHIP="1", JY_GROUP_DEFER="0" if skip else "1")
                    self.event(row, stage, "QUEUED")
                    launch(path, stage, env, self.policy)
                    done = ledger._read(done_path)
                    if done.get("record_id") != rid:
                        raise ValueError("RECEIPT_RECORD_MISMATCH")
                    status = done.get("status", "UNCERTIFIED")
                    if status == "ERROR" and any(f.get("preflight_only") for f in done.get("failures") or []):
                        row["preflight_only"] = True
                        note_attempt(task, root, stage, "PREFLIGHT_ONLY")
                    else:
                        note_attempt(task, root, None, None, retryable=done.get("retryable") is True)
                    self.event(row, stage, status, formal_deliveries=0)
                    if (done.get("failure_code") == "QC_MODULE_REMOVED" and done.get("drafts")
                            and done.get("terminal_state") == "UNCERTIFIED"):
                        row.update(status="DISPATCHED", distribution_status="LOCAL_UNCERTIFIED",
                                   reason="QC_MODULE_REMOVED", formal_deliveries=0)
                        return
                    if status != "PREVIEW_READY":
                        row.update(status="ERROR", error=done.get("failure_code") or status)
                        return
                    if skip:
                        row.update(status="DISPATCHED", distribution_status="LOCAL_ONLY")
                        return
                    if done.get("terminal_state") != "QC_READY_FOR_DELIVERY":
                        raise ValueError("QC_NOT_FORMAL")
                else:
                    done = previous
                # Only this record's locks follow the handoff. Return the build lane now.
                owned = stack.pop_all()
                try:
                    job = self.delivery.submit(self.deliver, owned, task, root, row, done["run_id"])
                    with self.guard:
                        self.pending.append(job)
                except Exception:
                    owned.close()
                    raise
            except Exception as exc:
                row.update(status="ERROR", error=str(exc))
                self.event(row, stage or "preflight", "BLOCKED", error=str(exc), formal_deliveries=0)

    def execute(self, pairs):
        ledger._write(self.policy_path, self.policy.to_dict())
        workers = min(len(pairs), 8, self.policy.task_workers)
        groups = (workers + 1) // 2
        with self.delivery, ExitStack() as pools:
            # Extra supervisors can wait on reviews. Group workers still enforce the
            # original per-batch and global production limits across processes.
            spare = min(len(pairs) - workers, self.policy.vision_slots)
            lanes = [pools.enter_context(ThreadPoolExecutor(
                         max_workers=min(2, workers - i * 2) + (spare + groups - 1 - i) // groups))
                     for i in range(groups)]
            jobs = []
            for i, (task, row) in enumerate(pairs):
                lane = i % workers // 2
                row["group"] = lane + 1
                jobs.append(lanes[lane].submit(self.one, task, row))
            for job in jobs:
                job.result()
            for job in self.pending:
                job.result()


def run_once(queue_path, work_root, *, dry_run=False, record_id=None):
    if (common.ROOT / ".runtime-switch").exists():
        raise RuntimeError("RUNTIME_SWITCH_IN_PROGRESS")
    work = Path(work_root).resolve()
    run = uuid.uuid4().hex
    rows = []
    summary = dict(schema_version=1, engine="grouped", run_id=run, started_at=ledger._now(),
                   queue_path=str(Path(queue_path).resolve()), work_root=str(work), dry_run=dry_run,
                   tasks=rows, dispatch_results=[], status="OK")
    try:
        raw = json.loads(Path(queue_path).read_text(encoding="utf-8-sig"))
        tasks = raw.get("tasks") if isinstance(raw, dict) else raw
        if not isinstance(tasks, list):
            raise ValueError("QUEUE_TASK_LIST_REQUIRED")
        if record_id is not None:
            tasks = [t for t in tasks if isinstance(t, dict)
                     and str(t.get("record_id")).casefold() == record_id.casefold()]
            if not ledger._safe_name(record_id) or len(tasks) != 1:
                raise ValueError("PIPELINE_RECORD_NOT_UNIQUE_OR_MISSING")
        pairs, seen = [], set()
        for task in tasks:
            rid = task.get("record_id") if isinstance(task, dict) else None
            row = dict(record_id=rid, status="SKIPPED", formal_deliveries=0)
            rows.append(row)
            if not ledger._safe_name(rid) or any(str(k).startswith("_dispatch_") for k in task):
                row.update(status="ERROR", reason="INVALID_TASK")
            elif rid.casefold() in seen:
                row.update(reason="DUPLICATE_RECORD_ID")
            else:
                seen.add(rid.casefold())
                if dry_run:
                    try:
                        task = bind(task, work)
                        identity = digest(table(task), rid.casefold())
                        route = runtime_routes.resolve(common.ROOT, task, work,
                                                       first_pass.revision_work_root(task, work), identity)
                        if route:
                            if "skip" in route:
                                row.update(status="SKIPPED", reason=route["skip"])
                            else:
                                row.update(status="PLANNED", stage="pinned", bound_runtime=route["runtime"],
                                           bound_entry=route["entry"])
                            continue
                        root, _, stage, reason = plan(task, work)
                        if stage == "build" and "catalog_draft" not in task:
                            raise ValueError("EDIT_PLAN_REQUIRED")
                        row.update(stage=stage, reason=reason, status="PLANNED" if stage else "SKIPPED")
                    except Exception as exc:
                        row.update(status="ERROR", reason=str(exc))
                else:
                    pairs.append((task, row))
        if pairs:
            Groups(work, run).execute(pairs)
        for row in rows:
            summary["dispatch_results"].extend(row.get("results", []))
            if row["status"] == "ERROR":
                summary["status"] = "ERROR"
    except Exception as exc:
        summary.update(status="ERROR", error=str(exc))
    summary["finished_at"] = ledger._now()
    if not dry_run:
        ledger._write(work / "dispatch_runs" / (run + ".json"), {
            "started_at": summary["started_at"], "finished_at": summary["finished_at"],
            "results": summary["dispatch_results"], "run_id": run})
        path = work / "pipeline_runs" / (run + ".json")
        summary["summary_path"] = str(path)
        ledger._write(path, summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--queue", dest="queue_path", required=True)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--record-id")
    parser.add_argument("--dry-run", action="store_true")
    result = run_once(**vars(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(int(result["status"] == "ERROR"))
