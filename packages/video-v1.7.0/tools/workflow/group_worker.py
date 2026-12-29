"""One independent process. The OS releases its resource slot even on a crash."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from contextlib import ExitStack

from tools import batch_dispatch as common
from tools.workflow import ledger
from tools.acceptance import delivery_gate


def ready(task, done):
    drafts = done.get("drafts") or []
    reports = done.get("qc_reports") or []
    return (task["record_id"] == done.get("record_id") and done.get("run_id")
            and not delivery_gate.preview_requested(task, done)
            and len(drafts) == len(reports) == int(task.get("count") or 1)
            and len(set(drafts)) == len(drafts)
            and all(ledger._safe_name(n) for n in drafts)
            and {r.get("draft") for r in reports if r.get("status") == "PASS" and r.get("report")} == set(drafts))


def invoke(task, stage, folder):
    import batch_worker as worker
    path = folder / "done.json"
    if stage == "delivery":
        done = ledger._read(path)
        if not os.environ.get("JY_DISPATCH_DELIVERY_RUN"):
            raise ValueError("DELIVERY_RUN_REQUIRED")
        if (worker.SKIP_SHIP or not ready(task, done)
                or done.get("run_id") != os.environ.get("JY_DISPATCH_DELIVERY_RUN")
                or done.get("resume_stage") != "delivery"):
            raise ValueError("DELIVERY_HANDOFF_CHANGED")
        if "catalog_draft" in task and done.get("status") == "PARTIAL":
            # A failed distribution has its own terminal state. Use the normal
            # catalog retry path only after rechecking the retained run binding.
            from tools.acceptance import evaluation
            contract = ledger._read(folder / "eval" / "active_contract.json")
            evaluation.verify_contract(contract)
            if contract.get("run_id") != done["run_id"] or evaluation.digest(task) != contract.get("task_sha256"):
                raise ValueError("DELIVERY_RETRY_CONTRACT_CHANGED")
            os.environ.pop("JY_DISPATCH_DELIVERY_RUN")
        # Recheck the actual files even for an earlier, verified QC receipt.
        if delivery_gate.issues(folder, task, done, worker.DRAFTS):
            raise ValueError("DELIVERY_EVIDENCE_INVALID")
    if stage != "delivery" and not worker.SKIP_SHIP:
        raise ValueError("BUILD_MUST_BE_LOCAL")
    if "catalog_draft" in task:
        from tools.workflow import catalog_intake
        result = catalog_intake.process(task, stage=stage, worker=worker)
        if result.get("attempt_error") or result.get("error"):
            raise RuntimeError(result.get("attempt_error") or result["error"])
    elif stage == "build":
        raise ValueError("EDIT_PLAN_REQUIRED")
    else:
        worker.resume_task_qc(task, delivery_only=stage == "delivery")
    done = ledger._read(path)
    if stage == "delivery":
        if done.get("status") != "OK" or done.get("terminal_state") != "DELIVERED":
            raise RuntimeError("DELIVERY_INCOMPLETE")
    elif (os.environ.get("JY_GROUP_DEFER") == "1" and done.get("status") == "PREVIEW_READY"
          and ready(task, done) and "catalog_draft" not in task):
        # Only the internally deferred formal build may discard its local-only note.
        issues = done.get("failures") or []
        if any(item.get("type") != "local_only" for item in issues):
            raise RuntimeError("BUILD_HAS_UNRESOLVED_FAILURES")
        frozen = ledger._read(folder / "task.json")
        if delivery_gate.issues(folder, frozen, done, worker.DRAFTS):
            raise RuntimeError("QC_EVIDENCE_INVALID")
        done.update(failures=[], terminal_state="QC_READY_FOR_DELIVERY", resume_stage="delivery",
                    distribution_status="PENDING_ACCEPTANCE")
        ledger._write(path, done)


def run(path, stage):
    policy = common.load_policy()
    shipping = stage == "delivery"
    name = "production_delivery" if shipping else "production_task"
    limit = 1 if shipping else policy.task_workers
    from tools.acceptance.agent_cut_qc import release_build
    with ExitStack() as leases:
        policy_file = os.environ.get("JY_CONCURRENCY_POLICY_FILE")
        if not shipping and policy_file:
            batch = leases.enter_context(common.slot("batch_build", min(8, limit),
                                         slot_dir=Path(policy_file).parent, timeout=policy.task_timeout))
            if not batch.acquired:
                raise TimeoutError("BATCH_BUILD_WAIT_TIMEOUT")
        admission = leases.enter_context(common.slot(name, limit, slot_dir=Path(policy.slot_dir),
                                         timeout=policy.task_timeout, prefer_high=True))
        if not admission.acquired:
            raise TimeoutError("RESOURCE_WAIT_TIMEOUT")
        import time
        deadline = str(time.time() + policy.task_timeout)
        os.environ.update(JY_TASK_DEADLINE_TS=deadline, JY_TASK_DEADLINE_EPOCH=deadline)
        task = ledger._read(path)
        if task["record_id"] != path.parent.name:
            raise ValueError("TASK_SNAPSHOT_RECORD_MISMATCH")
        token = release_build.set(None if shipping else leases.close)
        try:
            invoke(task, stage, path.parent)
        finally:
            release_build.reset(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("stage", choices=("build", "qc", "delivery"))
    args = parser.parse_args()
    run(args.path, args.stage)
