"""Run catalog draft admission and recovery through the normal worker."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
import uuid

from tools.acceptance import evaluation as pe
from tools.acceptance.catalog_draft import (QC_VERSION, is_catalog, spec, selected_inputs,
                                             windows_check, qc_status)


def adopt(task: dict, task_dir: Path, draft_root: Path) -> Path:
    """Use a root-local draft or collect an external one without overwriting."""
    source, _, _ = spec(task)
    draft_root = draft_root.resolve()
    draft_root.mkdir(parents=True, exist_ok=True)
    if source.parent == draft_root:
        return source
    rid = str(task.get("record_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid):
        raise ValueError("CATALOG_RECORD_ID_UNSAFE")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source.name).strip(" .")
    if not name:
        raise ValueError("CATALOG_DRAFT_NAME_UNSAFE")
    task_key = pe.digest(task)
    target = draft_root / ("catalog-" + rid + "-" + task_key[:10] + "-" + name)
    state_file = task_dir / "catalog_adoptions" / (task_key + ".json")
    identity = pe.output_identity([source])
    intent = {"schema": "catalog-adoption-v1", "source": str(source), "target": str(target),
              "source_identity": identity, "task_sha256": pe.digest(task)}
    if state_file.exists():
        previous = pe.read(state_file)
        if any(previous.get(k) != v for k, v in intent.items()):
            raise ValueError("CATALOG_ADOPTION_INPUT_DRIFT")
    else:
        if target.exists():
            raise ValueError("CATALOG_ADOPTION_DESTINATION_EXISTS")
        pe.write_once(state_file, dict(intent, status="INTENT"))
    if not target.exists():
        from tools.draft_delivery import archive_shared_copy
        archive_shared_copy(source, target)
    # A crash after import but before completion is safe to resume, but only
    # when the actual imported timeline and selected media still match.
    if pe.output_identity([source]) != identity:
        raise ValueError("CATALOG_ADOPTION_SOURCE_CHANGED")
    windows_check(task, target)
    return target


def _undelivered(done: dict) -> bool:
    return (str(done.get("status") or "").upper() != "OK"
            and not done.get("distribution_receipts") and not done.get("nas_links")
            and not done.get("table_update_receipt")
            and str(done.get("distribution_status") or "").upper() not in {"SHIPPED_VERIFIED", "SHIPPED_PARTIAL"})


def revision_allowed(task: dict, task_dir: Path, done: dict) -> bool:
    """Permit a new selected draft only for the identical, undelivered order."""
    try:
        task = {key: value for key, value in task.items() if not key.startswith("_dispatch_")}
        if not is_catalog(task) or not _undelivered(done):
            return False
        pending_path = task_dir / "catalog_revision_pending.json"
        pending = pe.read(pending_path) if pending_path.is_file() else {}
        if pending.get("status") == "PENDING":
            return pending.get("task_sha256") == pe.digest(task)
        old = pe.read(task_dir / "task.json")
        active = pe.read(task_dir / "eval" / "active_contract.json")
        pe.verify_contract(active)
        if pe.digest(old) != active.get("task_sha256") or not is_catalog(old):
            return False
        old_spec, new_spec = old.get("catalog_draft"), task.get("catalog_draft")
        if not isinstance(old_spec, dict) or not isinstance(new_spec, dict):
            return False
        for key in ("draft", "edl"):
            if not old_spec.get(key) or not new_spec.get(key) or Path(old_spec[key]).resolve() == Path(new_spec[key]).resolve():
                return False
        return ({k: v for k, v in old.items() if k != "catalog_draft"}
                == {k: v for k, v in task.items() if k != "catalog_draft"})
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _activate(task: dict, task_dir: Path, run_id: str, worker, previous: dict) -> dict:
    """Freeze first; a pending marker makes a two-file revision resumable."""
    from orchestrator.runtime.file_safety import atomic_write_text
    active = task_dir / "eval" / "active_contract.json"
    pending_path = task_dir / "catalog_revision_pending.json"
    pending = pe.read(pending_path) if pending_path.is_file() else {}
    runtime_root = Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(worker.PIPE_ROOT)))
    if pending.get("status") == "PENDING":
        if not revision_allowed(task, task_dir, previous):
            raise ValueError("CATALOG_REVISION_PENDING_CONFLICT")
        frozen = pe.read(task_dir / "eval" / pending["run_id"] / "contract.json")
        pe.verify_contract(frozen)
        if frozen["task_sha256"] != pe.digest(task):
            raise ValueError("CATALOG_REVISION_TASK_DRIFT")
    elif active.exists():
        old = pe.read(active)
        pe.verify_contract(old)
        if old.get("task_sha256") == pe.digest(task):
            return old
        if not revision_allowed(task, task_dir, previous):
            raise ValueError("CATALOG_REVISION_NOT_ALLOWED")
        old_task = pe.read(task_dir / "task.json")
        pe.write_once(task_dir / "eval" / old["run_id"] / "catalog_prior_task.json", old_task)
        pe.write_once(task_dir / "eval" / old["run_id"] / "catalog_prior_done.json", previous)
        frozen = pe.freeze(task, run_id, selected_inputs(task), pe.runtime_identity(runtime_root), mode="enforce")
        pe.write_once(task_dir / "eval" / run_id / "contract.json", frozen)
        atomic_write_text(pending_path, json.dumps({"status": "PENDING", "run_id": run_id,
            "task_sha256": frozen["task_sha256"], "prior_contract_hash": old["contract_hash"]}, ensure_ascii=False, indent=2))
    else:
        frozen = pe.freeze(task, run_id, selected_inputs(task), pe.runtime_identity(runtime_root), mode="enforce")
        pe.write_once(task_dir / "eval" / run_id / "contract.json", frozen)
    # A crash between these writes is repaired by the pending record above.
    worker._save_frozen_task(task_dir, task, frozen)
    atomic_write_text(active, json.dumps(frozen, ensure_ascii=False, indent=2))
    return frozen


def process(task: dict, *, stage: str, worker) -> dict:
    """Run one catalog task in the regular worker, preserving frozen recovery."""
    from orchestrator.runtime.file_safety import atomic_write_text
    from tools.acceptance import catalog_cut_qc

    rid = str(task.get("record_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid):
        raise ValueError("CATALOG_RECORD_ID_UNSAFE")
    task_dir = worker.WORK / rid
    task_dir.mkdir(parents=True, exist_ok=True)
    report_root = task_dir / "report"
    report_root.mkdir(parents=True, exist_ok=True)
    run_id = rid + "-catalog-" + uuid.uuid4().hex
    attempt_id = uuid.uuid4().hex
    lock_id = run_id
    lock = worker._acquire_record_lock(task_dir, lock_id)
    previous = worker._read_json(task_dir / "done.json")
    parent = str(previous.get("run_id") or "").strip() or None
    runtime = worker._runtime_facts(task)
    runtime["delivery_mode"] = "formal"
    frozen_path = task_dir / "eval" / "active_contract.json"
    output = None
    reports = []
    prior_active = frozen_path.is_file()
    activated = False
    try:
        if stage in {"qc", "delivery"}:
            frozen = pe.read(frozen_path)
            pe.verify_contract(frozen)
            if pe.digest(task) != frozen.get("task_sha256"):
                raise ValueError("CATALOG_FROZEN_TASK_DRIFT")
            names = previous.get("drafts") or []
            if len(names) != 1 or Path(str(names[0])).name != names[0]:
                raise ValueError("CATALOG_RETAINED_DRAFT_MISSING")
            output = worker.DRAFTS / names[0]
            parent = str(previous.get("parent_run_id") or "").strip() or None
        else:
            if frozen_path.is_file():
                active = pe.read(frozen_path)
                pe.verify_contract(active)
                if active.get("task_sha256") != pe.digest(task) and not revision_allowed(task, task_dir, previous):
                    raise ValueError("CATALOG_REVISION_NOT_ALLOWED")
            output = adopt(task, task_dir, worker.DRAFTS)
            windows_check(task, output)
            frozen = _activate(task, task_dir, run_id, worker, previous)
            activated = True
            if previous.get("run_id") == frozen["run_id"]:
                parent = str(previous.get("parent_run_id") or "").strip() or None
        run_id = frozen["run_id"]
        if not frozen.get("inputs") or any(pe.file_hash(Path(item["path"])) != item["sha256"]
                                           for item in frozen["inputs"]):
            raise ValueError("CATALOG_FROZEN_INPUT_DRIFT")
        if pe.runtime_identity(Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(worker.PIPE_ROOT)))) != frozen["runtime"]:
            raise ValueError("CATALOG_RUNTIME_DRIFT")
        # The current draft is validated again before any QC reuse or delivery.
        checked = windows_check(task, output)
        report_dir = report_root / output.name
        report_dir.mkdir(parents=True, exist_ok=True)
        qc_file = report_dir / "catalog_cut_qc.json"
        report = worker._read_json(qc_file)
        status = qc_status(report, draft=output, task=task, report_dir=report_dir) if report else "UNCERTIFIED"
        if stage != "delivery" and status not in {"PASS", "FAIL"}:
            report = catalog_cut_qc.check(output, task, report_dir)
            atomic_write_text(qc_file, json.dumps(report, ensure_ascii=False, indent=2))
            status = qc_status(report, draft=output, task=task, report_dir=report_dir)
        reports = [{"draft": output.name, "status": status, "report": str(qc_file)}]
        qc_failures = ([{"phase": "qc", "type": "qc", "message": "CATALOG_QC_" + status,
                        "failure_code": "QC_OBSERVATION_UNVERIFIED", "failure_class": "vision",
                        "retryable": status != "FAIL", "resume_stage": "qc"}] if status != "PASS" else [])
        receipt = worker._batch_result_contract(
            "PARTIAL" if status != "PASS" else "PREVIEW_READY", run_id=run_id,
            failures=qc_failures,
            parent_run_id=parent, task_id=str(task.get("task_id") or rid),
            manifest_sha256=worker._payload_sha256(task), runtime=runtime, task_log=str(report_root))
        if previous.get("run_id") and previous.get("run_id") != run_id:
            previous = {k: v for k, v in previous.items() if k not in {
                "eval_receipt", "distribution_receipts", "nas_links", "closed_loop_receipts",
                "table_update_receipt", "failure_notification", "error"}}
        payload = dict(previous, **receipt, record_id=rid, status="PARTIAL" if status != "PASS" else "PREVIEW_READY",
                       delivery_mode="formal", drafts=[output.name], local_only_drafts=[output.name],
                       qc_reports=reports, failures=qc_failures,
                       distribution_status=previous.get("distribution_status") or "PENDING_ACCEPTANCE",
                       catalog_windows_check=checked, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if status == "PASS":
            payload.update(resume_stage="delivery", terminal_state="QC_READY_FOR_DELIVERY")
        atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        pending_path = task_dir / "catalog_revision_pending.json"
        pending = worker._read_json(pending_path)
        if pending.get("status") == "PENDING" and pending.get("run_id") == run_id:
            atomic_write_text(pending_path, json.dumps(dict(pending, status="COMPLETED"), ensure_ascii=False, indent=2))
        if status == "PASS" and not worker.SKIP_SHIP:
            result = worker.finalize_closed_loop(task_dir, task, [output.name], reports)
            payload = worker._read_json(task_dir / "done.json")
            if result.get("ok"):
                payload.update(worker._batch_result_contract("OK", run_id=run_id, parent_run_id=parent,
                    task_id=str(task.get("task_id") or rid), manifest_sha256=worker._payload_sha256(task),
                    runtime=runtime, task_log=str(report_root)))
                payload.update(status="OK", delivery_mode="formal", terminal_state="DELIVERED",
                               resume_stage=None, catalog_windows_check=checked)
            else:
                failure = {"phase": "closed_loop", "type": "delivery_or_table_gate", "detail": result,
                           "message": str(result), "retryable": True, "resume_stage": "delivery"}
                payload.update(worker._batch_result_contract("PARTIAL", run_id=run_id, failures=[failure],
                    parent_run_id=parent, task_id=str(task.get("task_id") or rid),
                    manifest_sha256=worker._payload_sha256(task), runtime=runtime, task_log=str(report_root)))
                payload.update(status="PARTIAL", failures=[failure], resume_stage="delivery")
            atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        # This receipt describes the real catalog run, not a simulated build.
        result_dir = report_root / ("catalog-run-" + run_id + "-" + attempt_id)
        result_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(result_dir / "result.json", json.dumps(payload, ensure_ascii=False, indent=2))
        atomic_write_text(result_dir / "events.jsonl", json.dumps({"event": "task_finished", "run_id": run_id,
            "status": payload.get("status"), "ts": time.time()}, ensure_ascii=False) + "\n")
        return payload
    except Exception as exc:
        # Preserve any retained draft and receipt; an exception is never a
        # successful production outcome and does not trigger a replacement cut.
        failure = {"phase": "catalog_intake", "type": "error", "message": str(exc),
                   "retryable": False}
        receipt = worker._batch_result_contract("PARTIAL" if output else "ERROR", run_id=run_id,
            failures=[failure], error=str(exc), parent_run_id=parent,
            task_id=str(task.get("task_id") or rid), manifest_sha256=worker._payload_sha256(task),
            runtime=runtime, task_log=str(report_root))
        payload = dict(previous, **receipt, record_id=rid, status="PARTIAL" if output else "ERROR",
                       delivery_mode="formal", drafts=[output.name] if output and output.is_dir() else [],
                       local_only_drafts=[output.name] if output and output.is_dir() else [],
                       qc_reports=reports, failures=[failure], error=str(exc),
                       finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if not (stage == "build" and prior_active and not activated):
            atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        result_dir = report_root / ("catalog-run-" + run_id + "-" + attempt_id)
        result_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(result_dir / "result.json", json.dumps(payload, ensure_ascii=False, indent=2))
        atomic_write_text(result_dir / "events.jsonl", json.dumps({"event": "task_finished", "run_id": run_id,
            "status": payload["status"], "ts": time.time()}, ensure_ascii=False) + "\n")
        return previous if stage == "build" and prior_active and not activated else payload
    finally:
        worker._release_record_lock(lock, lock_id)
