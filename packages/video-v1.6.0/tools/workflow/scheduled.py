"""Bounded single-run Windows pipeline entrypoint for a local task queue.

Scheduling selects work; batch_dispatch owns analysis, build, QC and delivery.
This module never generates drafts or upgrades delivery evidence itself.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

MAX_BUILD_ATTEMPTS = 2
MAX_QC_ATTEMPTS = 2


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("JSON_OBJECT_REQUIRED:" + path.name)
    return value


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def _pipeline_lock(work: Path):
    work.mkdir(parents=True, exist_ok=True)
    with (work / ".pipeline.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TimeoutError("PIPELINE_ALREADY_RUNNING") from exc
        try:
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b"\0")
                stream.flush()
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _safe_name(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip().rstrip("."):
        return False
    if value in {".", ".."} or re.search(r'[\\/:*?"<>|\x00-\x1f]', value):
        return False
    return value.split(".", 1)[0].upper() not in {
        "CON", "PRN", "AUX", "NUL", *("COM%d" % n for n in range(1, 10)),
        *("LPT%d" % n for n in range(1, 10)),
    }


def _input_key(task: dict) -> str:
    return hashlib.sha256(json.dumps(task, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def _active_task(task_dir: Path) -> bool:
    path = task_dir / ".task_run.lock"
    if not path.exists():
        return False
    from tools.process_liveness import assert_process_alive
    try:
        owner = _read(path)
        pid = int(owner["pid"])
        if pid <= 0:
            return True
        assert_process_alive(pid, owner.get("process_created_at"))
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError, KeyError):
        return True
    return True


def _interrupted_selection_parent(task: dict, work: Path, prior: dict) -> str | None:
    """Find the parent of a vanished worker with an unspent selection recovery."""
    from tools.acceptance import evaluation
    from tools.process_liveness import assert_process_alive

    rid = task["record_id"]
    directory = work / rid
    name = str(task.get("title") or rid).strip()
    if (str(task.get("delivery_mode") or "").strip().lower() != "formal"
            or not _safe_name(name) or int(task.get("count") or 1) != 1
            or task.get("force_rebuild") or task.get("parent_run_id")
            or int(prior.get("build_attempts", 0)) != 1 or prior.get("last_stage") != "build"
            or prior.get("input_key") != _input_key(task) or (directory / "done.json").exists()):
        return None
    report = directory / "report" / name
    if not report.resolve().is_relative_to(directory.resolve()):
        return None
    if any((report / artifact).exists() for artifact in ("selection_recovery_state.json", "last_result.json")):
        return None
    try:
        worker = _read(directory / ".task_run.lock")
        inner = _read(report / ".task_run.lock")
        if not worker.get("process_created_at"):
            # Legacy outer locks do not establish an exact process identity.
            return None
        for owner in (worker, inner):
            if int(owner["pid"]) <= 0 or not _safe_name(owner.get("run_id")):
                return None
            try:
                assert_process_alive(int(owner["pid"]), owner.get("process_created_at"))
            except ProcessLookupError:
                pass
            else:
                return None
        contract = _read(directory / "eval" / "active_contract.json")
        evaluation.verify_contract(contract)
        frozen_task = _read(directory / "task.json")
        if (contract["mode"] != "enforce" or contract["run_id"] != worker["run_id"]
                or contract["task_id"] != (task.get("task_id") or rid)
                or frozen_task.get("record_id") != rid
                or contract["task_sha256"] != evaluation.digest(frozen_task)):
            return None
        snapshot = _read(report / "selection_resume.json")
        if (snapshot.get("run_id") != inner["run_id"] or not snapshot.get("audio_files")
                or not isinstance(snapshot.get("input_manifest"), dict)
                or not isinstance(snapshot.get("manifest"), dict) or not isinstance(snapshot.get("timing"), dict)):
            return None
        plan = _read(report / "ai_editor" / "plan.json")
        if (plan.get("attempt_run_id") != inner["run_id"] or plan.get("ok") is not False
                or plan.get("phase") not in {"selection_candidate_review", "selection_edit"}
                or plan.get("issues") != []):
            return None
        journal = report / "tasks" / inner["run_id"] / "events.jsonl"
        with journal.open(encoding="utf-8-sig") as stream:
            events = [json.loads(line) for line in stream if line.strip()]
        if (not events or not all(isinstance(event, dict) for event in events)
                or events[0].get("event") != "task_started" or events[0].get("run_id") != inner["run_id"]
                or any(event.get("event") == "task_finished" for event in events)):
            return None
        analysis = _read(report / "shot_candidates.json")
        if analysis.get("ok") is True and analysis.get("shots"):
            return worker["run_id"]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return None


def _plan(task: dict, work: Path, prior: dict) -> tuple[str | None, str]:
    rid = task["record_id"]
    directory = work / rid
    if directory.resolve().parent != work:
        return None, "TASK_PATH_OUTSIDE_WORK_ROOT"
    if _active_task(directory):
        return None, "TASK_ALREADY_RUNNING"
    mode = str(task.get("delivery_mode") or "preview").strip().lower()
    if mode not in {"formal", "preview"}:
        return None, "INVALID_DELIVERY_MODE"
    if task.get("manifest") is not None and not isinstance(task["manifest"], dict):
        return None, "INVALID_TASK_MANIFEST"
    if int(task.get("count") or 1) < 1:
        return None, "INVALID_TASK_COUNT"
    done_path = directory / "done.json"
    done = _read(done_path) if done_path.exists() else {}
    from tools.first_pass import revision_work_root
    if revision_work_root(task, work) != work:
        return "build", "NEW_SCRIPT_REVISION"
    if "catalog_draft" in task and (directory / "eval" / "active_contract.json").exists():
        from tools.workflow import catalog_intake
        task_path = directory / "task.json"
        frozen_task = _read(task_path) if task_path.is_file() else {}
        pending_path = directory / "catalog_revision_pending.json"
        pending = _read(pending_path) if pending_path.is_file() else {}
        differs = _input_key(frozen_task) != _input_key(task)
        if (differs or pending.get("status") == "PENDING") and catalog_intake.revision_allowed(task, directory, done):
            return "build", "CATALOG_NEW_DRAFT_REVISION"
    amendment = None
    if prior and prior.get("input_key") != _input_key(task):
        from tools.workflow.bgm_preflight_recovery import authorized_amendment
        amendment = authorized_amendment(task, work, prior)
        # A scheduled tick is not permission to overwrite a frozen run. Queue
        # edits require a new record or explicit, targeted recovery/reset.
        if not amendment:
            return None, "TASK_INPUT_CHANGED_REQUIRES_RESET"
    if done.get("status") == "OK":
        return None, "ALREADY_COMPLETED"
    contract_missing = "catalog_draft" in task and not (directory / "eval" / "active_contract.json").is_file()
    if done.get("drafts") and not contract_missing:
        drafts = done["drafts"]
        if not isinstance(drafts, list) or not all(_safe_name(name) for name in drafts):
            return None, "INVALID_RETAINED_DRAFT_NAMES"
        if len(drafts) < max(1, int(task.get("count") or 1)):
            return None, "PARTIAL_BUILD_REQUIRES_RECOVERY"
        if mode == "formal" and done.get("resume_stage") == "delivery":
            if int(prior.get("delivery_attempts", 0)) >= MAX_QC_ATTEMPTS:
                return None, "DELIVERY_RETRY_LIMIT"
            return "delivery", "REUSE_VERIFIED_QC"
        refs = done.get("qc_reports") or []
        if not isinstance(refs, list):
            return None, "INVALID_QC_REFERENCES"
        statuses = [str(row.get("status") or "").upper() for row in refs if isinstance(row, dict)]
        if "FAIL" in statuses:
            return None, "QC_FAILED_REQUIRES_RECOVERY"
        if (mode == "preview" and done.get("resume_stage") != "qc"
                and "UNCERTIFIED_TIMEOUT" not in statuses):
            return None, "PREVIEW_LOCAL_ONLY"
        if int(prior.get("qc_attempts", 0)) >= MAX_QC_ATTEMPTS:
            return None, "QC_RETRY_LIMIT"
        return "qc", "REUSE_LOCAL_DRAFTS"
    attempts = int(prior.get("build_attempts", 0))
    if not done and attempts == 1 and _interrupted_selection_parent(task, work, prior):
        return "build", "RESUME_INTERRUPTED_SELECTION"
    repair = False
    if done or attempts:
        retryable = done.get("retryable") is True or prior.get("retryable") is True or bool(amendment)
        if not retryable:
            from tools.workflow import selection_recovery
            name = str(task.get("title") or rid).strip()
            # A missing scheduling ledger cannot be treated as a fresh retry.
            if attempts == 1 and int(task.get("count") or 1) == 1 and _safe_name(name):
                repair = selection_recovery.classification_repair_requested(directory / "report" / name)
            if not repair:
                return None, "FAILED_OR_ATTEMPTED_REQUIRES_RECOVERY"
    if attempts >= MAX_BUILD_ATTEMPTS:
        return None, "BUILD_RETRY_LIMIT"
    return "build", ("OPERATOR_BGM_AUTO_AFTER_PREFLIGHT" if amendment else
                     "OPERATOR_CLASSIFICATION_REPAIR" if repair else
                     "NEW_TASK" if not attempts else "BOUNDED_TRANSIENT_RETRY")


def _default_dispatcher(tasks: list[dict], **kwargs) -> list[dict]:
    from tools.batch_dispatch import dispatch
    return dispatch(tasks, **kwargs)


def _execute(queue_path: Path, work: Path, summary: dict, dispatcher, record_id: str | None = None,
             *, history_root: Path | None = None) -> None:
    raw = json.loads(queue_path.read_text(encoding="utf-8-sig"))
    tasks = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(tasks, list):
        raise ValueError("QUEUE_TASK_LIST_REQUIRED")
    from tools.first_pass import queue_identity
    batch = queue_identity([task for task in tasks if isinstance(task, dict)])
    history_root = history_root or work.resolve()
    if record_id is not None:
        if not _safe_name(record_id):
            raise ValueError("INVALID_RECORD_ID")
        tasks = [task for task in tasks if isinstance(task, dict) and
                 str(task.get("record_id") or "").casefold() == record_id.casefold()]
        if len(tasks) != 1:
            raise ValueError("PIPELINE_RECORD_NOT_UNIQUE_OR_MISSING")
    state_path = work / "pipeline_state.json"
    state = _read(state_path) if state_path.exists() else {"schema_version": 1, "records": {}}
    if state.get("schema_version") != 1 or not isinstance(state.get("records"), dict):
        raise ValueError("PIPELINE_STATE_INVALID")
    records = {}
    for rid, prior in state["records"].items():
        key = rid.casefold()
        if key in records:
            raise ValueError("PIPELINE_STATE_RECORD_CASE_COLLISION")
        records[key] = prior
    state["records"] = records
    groups = {"delivery": [], "qc": [], "build": []}
    seen = set()
    for task in tasks:
        rid = task.get("record_id") if isinstance(task, dict) else None
        row = {"record_id": rid if isinstance(rid, str) else None, "status": "SKIPPED"}
        summary["tasks"].append(row)
        if not _safe_name(rid):
            row["reason"] = "INVALID_RECORD_ID"
            continue
        if rid.casefold() in seen:
            row["reason"] = "DUPLICATE_RECORD_ID"
            continue
        seen.add(rid.casefold())
        try:
            prior = records.get(rid.casefold()) or {}
            if not isinstance(prior, dict):
                raise ValueError("TASK_STATE_INVALID")
            stage, reason = _plan(task, work, prior)
            if reason == "NEW_SCRIPT_REVISION":
                from tools.first_pass import revision_work_root
                revision_root = revision_work_root(task, work)
                revised = {**summary, "tasks": [], "dispatch_results": []}
                _execute(queue_path, revision_root, revised, dispatcher, record_id=rid, history_root=history_root)
                row.update(revised["tasks"][0], revision_work_root=str(revision_root))
                summary["dispatch_results"].extend(revised["dispatch_results"])
                continue
            row.update(stage=stage, reason=reason)
            if stage:
                row["status"] = "PLANNED"
                groups[stage].append((dict(task), row))
        except Exception as exc:
            row.update(status="ERROR", reason="TASK_INSPECTION_FAILED", error=str(exc))
    if summary["dry_run"]:
        return
    dispatcher = dispatcher or _default_dispatcher
    for stage, selected in groups.items():
        if not selected:
            continue
        rows_by_id = {task["record_id"]: row for task, row in selected}
        tasks_by_id = {task["record_id"]: task for task, _ in selected}
        def record_start(task, actual_stage, phase="worker"):
            rid = task["record_id"]
            row = rows_by_id[rid]
            if phase == "material":
                row["material_started"] = True
            if "attempt" in row:
                return
            prior = records.setdefault(rid.casefold(), {"input_key": _input_key(tasks_by_id[rid])})
            if row.get("reason") == "RESUME_INTERRUPTED_SELECTION":
                parent = _interrupted_selection_parent(tasks_by_id[rid], work, prior)
                if phase != "worker" or not parent or row.get("parent_run_id") != parent:
                    raise ValueError("INTERRUPTED_SELECTION_CHANGED")
            if row.get("reason") == "OPERATOR_BGM_AUTO_AFTER_PREFLIGHT":
                from tools.workflow.bgm_preflight_recovery import authorized_amendment
                amendment = authorized_amendment(tasks_by_id[rid], work, prior)
                if not amendment:
                    raise ValueError("BGM_PREFLIGHT_AMENDMENT_CHANGED")
                prior.setdefault("input_amendments", []).append({**amendment, "applied_at": _now()})
                prior["input_key"] = amendment["new_input_key"]
            if actual_stage == "build" and row.get("reason") == "CATALOG_NEW_DRAFT_REVISION":
                prior["input_key"] = _input_key(tasks_by_id[rid])
            key = actual_stage + "_attempts"
            prior[key] = int(prior.get(key, 0)) + 1
            prior.update(last_stage=actual_stage, last_attempt_at=_now(), retryable=False)
            rows_by_id[rid]["attempt"] = prior[key]
            _write(state_path, state)
        try:
            kwargs = {"work": work}
            if stage in {"qc", "delivery"}:
                kwargs["resume_stage"] = stage
            dispatch_tasks = []
            for task, row in selected:
                if row.get("reason") == "RESUME_INTERRUPTED_SELECTION":
                    row["parent_run_id"] = _interrupted_selection_parent(task, work, records[task["record_id"].casefold()])
                    if not row["parent_run_id"]:
                        raise ValueError("INTERRUPTED_SELECTION_CHANGED")
                    task = dict(task, parent_run_id=row["parent_run_id"])
                dispatch_tasks.append(task)
            if dispatcher is _default_dispatcher:
                kwargs["on_task_start"] = record_start
            else:
                for task, _ in selected:
                    record_start(task, stage)
            submitted = [dict(task, _dispatch_edit_batch=batch, _dispatch_history_root=str(history_root))
                         for task in dispatch_tasks] if dispatcher is _default_dispatcher else dispatch_tasks
            result = dispatcher(submitted, **kwargs)
            if not isinstance(result, list):
                raise ValueError("DISPATCH_RESULT_LIST_REQUIRED")
            summary["dispatch_results"].extend(result)
            for task, row in selected:
                outcomes = [item for item in result if isinstance(item, dict)
                            and item.get("record_id") == task["record_id"]]
                row.update(status="DISPATCHED" if outcomes else "UNKNOWN", results=outcomes)
                prior = records.setdefault(task["record_id"].casefold(), {"input_key": _input_key(task)})
                prior["retryable"] = any(
                    item.get("retryable") is True for item in outcomes)
                control_outcomes = [item for item in outcomes if not (
                    item.get("stage") == "material" and item.get("status") == "READY")]
                if (control_outcomes and all((item.get("stage") == "preflight" and item.get("status") == "BLOCKED")
                        or (item.get("preflight_only") is True and item.get("status") == "ERROR")
                        for item in control_outcomes)):
                    prior = records[task["record_id"].casefold()]
                    attempt_key = stage + "_attempts"
                    if "attempt" in row and not row.get("material_started"):
                        prior[attempt_key] = max(0, int(prior.get(attempt_key, 0)) - 1)
                    prior["retryable"] = True
                    row["preflight_only"] = True
        except Exception as exc:
            for _, row in selected:
                row.update(status="ERROR", reason="DISPATCH_FAILED", error=str(exc))
        _write(state_path, state)


def run_once(queue_path, work_root, *, dry_run: bool = False, dispatcher=None,
             record_id: str | None = None) -> dict:
    queue_path, work = Path(queue_path).resolve(), Path(work_root).resolve()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:12]
    summary = {"schema_version": 1, "run_id": run_id, "started_at": _now(),
               "queue_path": str(queue_path), "work_root": str(work), "dry_run": bool(dry_run),
               "status": "OK", "tasks": [], "dispatch_results": []}
    try:
        if dry_run:
            _execute(queue_path, work, summary, dispatcher, record_id)
        else:
            with _pipeline_lock(work):
                previous_batch = os.environ.get("JY_EVIDENCE_BATCH_ID")
                os.environ["JY_EVIDENCE_BATCH_ID"] = run_id
                try:
                    _execute(queue_path, work, summary, dispatcher, record_id)
                finally:
                    if previous_batch is None:
                        os.environ.pop("JY_EVIDENCE_BATCH_ID", None)
                    else:
                        os.environ["JY_EVIDENCE_BATCH_ID"] = previous_batch
        if any(row["status"] in {"ERROR", "UNKNOWN"} for row in summary["tasks"]):
            summary["status"] = "ERROR"
        if any(isinstance(row, dict) and (row.get("rc", 0) != 0 or row.get("status") in {
                "ERROR", "BLOCKED", "PARTIAL", "UNCERTIFIED", "UNCERTIFIED_TIMEOUT"})
               for row in summary["dispatch_results"]):
            summary["status"] = "ERROR"
    except TimeoutError as exc:
        summary.update(status="SKIPPED", reason=str(exc))
    except Exception as exc:
        summary.update(status="ERROR", reason="PIPELINE_RUN_FAILED", error=str(exc))
    evidence_db = os.environ.get("JY_MATERIAL_EVIDENCE_DB", "")
    if evidence_db and Path(evidence_db).is_file() and not dry_run:
        import sqlite3
        from contextlib import closing
        try:
            with closing(sqlite3.connect(evidence_db, timeout=60)) as conn:
                summary["material_evidence"] = [
                    {"event": event, "kind": kind, "count": count} for event, kind, count in
                    conn.execute("""SELECT stage,coalesce(json_extract(detail,'$.request_kind'),
                       json_extract(detail,'$.basis'),''),count(*) FROM usage WHERE run=?
                       GROUP BY 1,2""", (run_id,))]
                summary["material_evidence_gap_requests"] = [
                    {"evidence_id":eid,"missing":json.loads(missing),"http_requests":count,
                     "successful_responses":ok} for eid, missing, count, ok in
                    conn.execute("""SELECT json_extract(detail,'$.gap.id'),json_extract(detail,'$.gap.missing'),
                       count(*),sum(json_extract(detail,'$.ok')) FROM usage
                       WHERE run=? AND stage='model_http' AND json_extract(detail,'$.gap.id') IS NOT NULL
                       GROUP BY 1,2""", (run_id,))]
        except sqlite3.Error as exc:
            summary["material_evidence_warning"] = str(exc)
    summary["finished_at"] = _now()
    summary["summary_path"] = str(work / "pipeline_runs" / (run_id + ".json"))
    _write(Path(summary["summary_path"]), summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--record-id")
    args = parser.parse_args(argv)
    cache = os.environ.setdefault("JY_VISION_CACHE_DIR", str(Path(__file__).resolve().parents[2] / "work" / ".cache"))
    os.environ.setdefault("JY_MATERIAL_EVIDENCE_DB", str(Path(cache) / "material_evidence.sqlite3"))
    result = run_once(args.queue, args.work_root, dry_run=args.dry_run, record_id=args.record_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
