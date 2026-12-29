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
    try:
        return (delivery_gate.supported_task(task)
                and not delivery_gate.preview_requested(task, done)
                and task.get("record_id") == done.get("record_id")
                and bool(done.get("run_id"))
                and len(drafts) == len(reports) == int(task.get("count") or 1) == 1
                and all(ledger._safe_name(name) for name in drafts)
                and all(isinstance(row, dict) and row.get("draft") in drafts
                        and row.get("status") == "PASS"
                        and Path(str(row.get("report") or "")).name == "lean_review.json"
                        for row in reports))
    except (TypeError, ValueError):
        return False


def invoke(task, stage, folder):
    import batch_worker as worker
    path = folder / "done.json"
    if not isinstance(task.get("catalog_draft"), dict):
        raise ValueError("EDIT_PLAN_REQUIRED")
    if stage != "build" and not delivery_gate.supported_task(task):
        raise ValueError("REVIEW_SCOPE_UNSUPPORTED")
    if stage == "delivery":
        done = ledger._read(path)
        if (os.environ.get("CATALOG_BOT_STAGE") != "ship" or worker.SKIP_SHIP
                or not ready(task, done) or not os.environ.get("JY_DISPATCH_DELIVERY_RUN")
                or done.get("run_id") != os.environ.get("JY_DISPATCH_DELIVERY_RUN")
                or done.get("resume_stage") != "delivery"):
            raise ValueError("DELIVERY_HANDOFF_CHANGED")
        if delivery_gate.issues(folder, task, done, worker.DRAFTS):
            raise ValueError("DELIVERY_EVIDENCE_INVALID")
    elif stage in {"build", "qc"}:
        if not worker.SKIP_SHIP:
            raise ValueError("BUILD_MUST_BE_LOCAL")
    else:
        raise ValueError("INVALID_STAGE")
    from tools.workflow import catalog_intake
    result = catalog_intake.process(task, stage=stage, worker=worker)
    if result.get("attempt_error") or result.get("error"):
        raise RuntimeError(result.get("attempt_error") or result["error"])
    if stage == "delivery":
        done = ledger._read(path)
        if done.get("status") != "OK" or done.get("terminal_state") != "DELIVERED":
            raise RuntimeError("DELIVERY_INCOMPLETE")


def run(path, stage):
    policy = common.load_policy()
    shipping = stage == "delivery"
    name = "production_delivery" if shipping else "production_task"
    limit = 1 if shipping else policy.task_workers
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
        invoke(task, stage, path.parent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("stage", choices=("build", "qc", "delivery"))
    args = parser.parse_args()
    run(args.path, args.stage)
