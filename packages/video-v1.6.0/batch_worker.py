# -*- coding: utf-8 -*-
from __future__ import annotations

from tools.process_liveness import assert_process_alive as _assert_process_alive
from tools.process_liveness import process_created_at

import json
import hashlib
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from tools import production_eval, first_pass
from tools.queueing import contracts as queue_contracts
from tools.acceptance import task_review
from tools.delivery_identity import tree_identity
from tools.draft_delivery import verify_shared
from tools.delivery_runtime import require_ship_dependencies
from tools.acceptance import finalization as acceptance_finalization
from tools.acceptance.finalization import DeliveryContext
from tools.acceptance.delivery_gate import requested_mode

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

PIPE_ROOT = pathlib.Path(os.environ.get("JY_PIPE_ROOT", pathlib.Path(__file__).resolve().parent))
WORK = pathlib.Path(os.environ.get("JY_WORK_ROOT", str(PIPE_ROOT / "work")))
def _worker_skill_root() -> pathlib.Path:
    explicit = os.environ.get("JY_ORCHESTRATOR_ROOT", "").strip()
    if explicit:
        return pathlib.Path(explicit)
    legacy = os.environ.get("JY_SKILL_ROOT", "").strip()
    if legacy:
        root = pathlib.Path(legacy)
        for candidate in (root, root / "doubao-jianying-orchestrator", root.parent / "doubao-jianying-orchestrator"):
            if (candidate / "orchestrator" / "cli.py").is_file():
                return candidate
    return PIPE_ROOT / "doubao-jianying-orchestrator"


SKILL = _worker_skill_root()
DRAFTS = pathlib.Path(os.environ.get("JY_DRAFT_ROOT", str(PIPE_ROOT / "drafts")))
PY = os.environ.get("JY_PYTHON_EXE", sys.executable)
POST_DRAFT_QC = SKILL / "orchestrator" / "draft_visual_qc.py"
PROGRESS = WORK / "batch_progress.jsonl"
STATUS_SNAPSHOT = WORK / "task_status_snapshot.json"
LOG = WORK / "batch_worker.log"
VIDEO_EXTS = (".mp4", ".mov", ".m4v")
SKIP_SHIP = os.environ.get("JY_SKIP_SHIP", "").strip() == "1"
_OUTPUT_LOCK = threading.Lock()
ACTIVE_RECORD_ID = ""
PIPE = PIPE_ROOT
CLOSED_LOOP_TOOL = PIPE / "tools" / "closed_loop.py"
CLOSED_LOOP_POLICY = PIPE / "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json"


def _pipeline_version() -> str:
    try:
        return (SKILL / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


def _runtime_facts(task: dict | None = None) -> dict:
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    from orchestrator.runtime.task_log import runtime_facts
    overrides = queue_contracts.task_runtime_overrides(task or {})
    return {
        **runtime_facts(overrides),
        "python": str(PY),
        "skill_root": str(SKILL),
        "worker_path": str(pathlib.Path(__file__).resolve()),
        "pipeline_version": _pipeline_version(),
    }


def _payload_sha256(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _batch_result_contract(status: str, *, run_id: str, failures: list[dict] | None = None,
                           error: str = "", parent_run_id: str | None = None,
                           task_id: str | None = None,
                           manifest_sha256: str | None = None,
                           runtime: dict | None = None,
                           task_log: str | None = None) -> dict:
    return queue_contracts.batch_result_contract(
        status, pipeline_version=_pipeline_version(), run_id=run_id,
        failures=failures, error=error, parent_run_id=parent_run_id,
        task_id=task_id, manifest_sha256=manifest_sha256, runtime=runtime,
        task_log=task_log)


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


BUILD_TIMEOUT_SECONDS = _env_int("JY_BUILD_TIMEOUT_S", 7200, 60)
MAX_DRAFT_ATTEMPTS = _env_int("JY_MAX_DRAFT_ATTEMPTS", 3, 1)
TASK_BUDGET_SECONDS = _env_int("JY_TASK_BUDGET_S", 1200, 60)
TIMEOUT_ESCALATION_MULT = _env_int("JY_TIMEOUT_ESCALATION", 2, 1)


def log(*args):
    line = " ".join(str(a) for a in args)
    with _OUTPUT_LOCK:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%m-%d %H:%M:%S')}] {line}\n")
        try:
            print(line, flush=True)
        except (OSError, UnicodeError):
            try:
                sys.stdout.write(line.encode("unicode_escape", errors="backslashreplace").decode("ascii") + "\n")
                sys.stdout.flush()
            except (OSError, UnicodeError):
                pass


def progress(entry: dict):
    entry["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    from orchestrator.file_safety import file_lock
    with _OUTPUT_LOCK, file_lock(PROGRESS):
        with PROGRESS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    try:
        _write_status_snapshot()
    except Exception as exc:  # noqa: BLE001
        log("STATUS_SNAPSHOT_WARN %s" % exc)


def _read_json(path: pathlib.Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _acquire_record_lock(task_dir: pathlib.Path, run_id: str) -> pathlib.Path:
    lock_path = task_dir / ".task_run.lock"
    payload = {"pid": os.getpid(), "process_created_at": process_created_at(os.getpid()), "run_id": run_id,
               "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "pipeline_version": _pipeline_version()}
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            return lock_path
        except FileExistsError:
            current = _read_json(lock_path)
            pid = current.get("pid")
            alive = False
            try:
                if pid and int(pid) == os.getpid():
                    alive = True
                elif pid:
                    _assert_process_alive(int(pid), current.get("process_created_at"))
                    alive = True
            except (OSError, TypeError, ValueError, ProcessLookupError):
                alive = False
            if alive:
                raise RuntimeError("TASK_ALREADY_RUNNING: record_id=%s run_id=%s pid=%s" % (
                    task_dir.name, current.get("run_id") or "unknown", pid))
            try:
                lock_path.unlink()
            except OSError:
                raise RuntimeError("TASK_LOCK_STALE_UNCLEAR: record_id=%s" % task_dir.name)
    raise RuntimeError("TASK_ALREADY_RUNNING: record_id=%s" % task_dir.name)


def _release_record_lock(lock_path: pathlib.Path | None, run_id: str) -> None:
    if not lock_path:
        return
    current = _read_json(lock_path)
    if current.get("run_id") == run_id:
        try:
            lock_path.unlink()
        except OSError:
            pass


def _qc_state(task_dir: pathlib.Path, drafts: list[str], done: dict) -> tuple[str, int, list[str]]:
    reports = []
    qc_refs = done.get("qc_reports") or []
    for index, draft in enumerate(drafts, 1):
        report_path = None
        if index <= len(qc_refs) and isinstance(qc_refs[index - 1], dict):
            report_ref = str(qc_refs[index - 1].get("report") or "")
            parts = pathlib.PureWindowsPath(report_ref).parts
            lowered = [part.lower() for part in parts]
            try:
                work_index = lowered.index("work")
                if work_index + 1 < len(parts) and parts[work_index + 1] == task_dir.name:
                    report_path = task_dir.joinpath(*parts[work_index + 2:])
            except ValueError:
                pass
        if report_path is None:
            report_dir = task_dir / "report" / (str(draft) if index == 1 else "report_%d" % index)
            report_path = report_dir / "draft_visual_qc.json"
        payload = _read_json(report_path)
        reports.append(str(payload.get("status") or "UNCERTIFIED").upper() if payload else "MISSING")
    if not reports:
        return "UNCERTIFIED", 0, reports
    if all(item == "PASS" for item in reports):
        return "CERTIFIED", len(reports), reports
    if any(item == "FAIL" for item in reports):
        return "FAIL", len(reports), reports
    return "UNCERTIFIED", len(reports), reports


def _record_lock_is_live(task_dir: pathlib.Path) -> bool:
    owner = _read_json(task_dir / ".task_run.lock")
    try:
        pid = int(owner.get("pid") or 0)
        if pid <= 0:
            return False
        _assert_process_alive(pid, owner.get("process_created_at"))
        return True
    except (OSError, TypeError, ValueError, ProcessLookupError):
        return False


def _write_status_snapshot() -> None:
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    from orchestrator.file_safety import file_lock
    with file_lock(STATUS_SNAPSHOT):
        _write_status_snapshot_locked()


def _write_status_snapshot_locked() -> None:
    latest: dict[str, dict] = {}
    if PROGRESS.is_file():
        for raw in PROGRESS.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(raw)
            except (ValueError, TypeError):
                continue
            rid = str(row.get("record_id") or "").strip()
            if rid:
                latest[rid] = row
    tasks = {}
    for task_dir in sorted(WORK.iterdir() if WORK.exists() else []):
        if not task_dir.is_dir():
            continue
        rid = task_dir.name
        event = latest.get(rid, {})
        done_path = task_dir / "done.json"
        done = _read_json(done_path) if done_path.is_file() else {}
        drafts = [str(item) for item in (done.get("drafts") or [])]
        qc_status, qc_count, qc_rows = _qc_state(task_dir, drafts, done)
        terminal = str(done.get("status") or "").upper()
        done_finished_at = str(done.get("finished_at") or "")
        live_worker = rid == ACTIVE_RECORD_ID or _record_lock_is_live(task_dir)
        active_event = str(event.get("event") or "").lower() in {"start", "draft_written", "draft_qc"}
        current_run, saved_run = event.get("run_id"), done.get("run_id")
        fresh = (current_run != saved_run if current_run and saved_run
                 else str(event.get("ts") or "") > done_finished_at)
        new_attempt = live_worker and active_event and fresh
        if new_attempt:
            state, source = "RUNNING", "live_worker_new_attempt"
        elif done_path.is_file() and terminal in {"OK", "PARTIAL", "PREVIEW_READY", "ERROR", "DEFERRED"}:
            state, source = terminal, "done.json"
        elif active_event and live_worker:
            state, source = "RUNNING", "live_worker_event"
        elif event:
            state, source = "STALE_ORPHANED", "historical_progress_only"
        else:
            state, source = "NOT_STARTED", "no_evidence"
        if new_attempt:
            done, terminal = {}, ""
            qc_status, qc_count, qc_rows = "PENDING", 0, []
        tasks[rid] = {
            "record_id": rid,
            "state": state,
            "terminal_status": terminal or None,
            "terminal_state": done.get("terminal_state"),
            "run_id": done.get("run_id") or event.get("run_id"),
            "parent_run_id": done.get("parent_run_id") or event.get("parent_run_id"),
            "failure_class": done.get("failure_class") or event.get("failure_class"),
            "failure_code": done.get("failure_code") or event.get("failure_code"),
            "retryable": bool(done.get("retryable", event.get("retryable", False))),
            "safe_to_continue": bool(done.get("safe_to_continue", event.get("safe_to_continue", False))),
            "next_action": done.get("next_action") or event.get("next_action"),
            "certification": qc_status,
            "qc_report_count": qc_count,
            "qc_reports": qc_rows,
            "done_path": str(done_path) if done_path.is_file() else None,
            "source": source,
            "last_event": event,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    payload = {
        "version": "status-reducer-v1",
        "rule": "done.json > live process > historical start",
        "worker_pid": os.getpid(),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": tasks,
    }
    from orchestrator.file_safety import atomic_write_text
    atomic_write_text(STATUS_SNAPSHOT, json.dumps(payload, ensure_ascii=False, indent=2))


def run_post_draft_qc(draft_dir: pathlib.Path, report_dir: pathlib.Path) -> dict:
    output = report_dir / "draft_visual_qc.json"
    def finish(payload: dict) -> dict:
        from orchestrator.file_safety import atomic_write_text
        status = payload.get("status") or "UNCERTIFIED"
        atomic_write_text(report_dir / "qc_stage.json", json.dumps({
            "draft": str(draft_dir), "report_dir": str(report_dir),
            "status": status, "completed": status == "PASS",
            "failed_stage": None if status == "PASS" else "qc",
            "resume_stage": None if status == "PASS" else "qc",
            "updated_at": time.time()}, ensure_ascii=False, indent=2))
        return payload
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    if not POST_DRAFT_QC.is_file():
        return finish({"rc": 2, "status": "UNCERTIFIED",
                "message": "DRAFT_VISUAL_QC_BLOCKED: script missing",
                "output": str(output)})
    cmd = [PY, str(POST_DRAFT_QC), "--draft", str(draft_dir),
           "--report-dir", str(report_dir), "--output", str(output)]
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    from orchestrator.runtime_policy import load_policy
    policy = load_policy()
    request_timeout = policy.request_timeout
    stage_timeout = policy.qc_stage_timeout
    task_deadline = (os.environ.get("JY_TASK_DEADLINE_TS") or os.environ.get("JY_TASK_DEADLINE_EPOCH", "")).strip()
    if task_deadline:
        stage_timeout = min(stage_timeout, max(0, float(task_deadline) - time.time()))
    if stage_timeout <= 0:
        return finish({"rc": 2, "status": "UNCERTIFIED_TIMEOUT",
                "message": "TASK_DEADLINE_EXCEEDED: draft retained for deferred QC",
                "output": str(output), "nonblocking_timeout": True,
                "failed_stage": "qc", "resume_stage": "qc"})
    stage_deadline = time.time() + stage_timeout
    env = dict(os.environ, PYTHONUTF8="1",
               JY_POST_QC_TIMEOUT_S=str(int(request_timeout)) if float(request_timeout).is_integer() else str(request_timeout),
               JY_POST_QC_STAGE_TIMEOUT_S=str(stage_timeout),
               JY_STAGE_DEADLINE_EPOCH=str(stage_deadline),
               JY_STAGE_DEADLINE_TS=str(stage_deadline))
    finish({"status": "RUNNING"})
    try:
        p = subprocess.run(cmd, cwd=str(SKILL), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=stage_timeout + 30)
    except subprocess.TimeoutExpired as exc:
        return finish({"rc": 2, "status": "UNCERTIFIED_TIMEOUT",
                "message": "POST_DRAFT_VISION_QC_TIMEOUT: post-draft visual QC timeout (%ss); draft retained for deferred QC" % exc.timeout,
                "output": str(output), "nonblocking_timeout": True,
                "failed_stage": "qc", "resume_stage": "qc"})
    payload = {}
    if output.is_file():
        try:
            payload = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    status = production_eval.visual_qc_contract.report_status(payload, report_dir=output.parent)
    if p.returncode != 0 and status in {"PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS"}:
        status = "UNCERTIFIED"
        payload.setdefault("issues", []).append("QC_CHILD_EXIT_NONZERO")
    if status in {"PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS"} and not production_eval.visual_qc_contract.report_matches_draft(payload, draft_dir):
        status = "UNCERTIFIED"
        payload.setdefault("issues", []).append("QC_REPORT_CURRENT_DRAFT_BINDING_MISMATCH")
    if p.returncode != 0 or status not in {"PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS"}:
        error_codes = {row.get("error_code") for row in payload.get("batch_results", []) if isinstance(row, dict)}
        if status != "FAIL" and error_codes & {"REQUEST_TIMEOUT", "DEADLINE_EXCEEDED", "LIMIT_WAIT_TIMEOUT", "LEDGER_WAIT_TIMEOUT"}:
            return finish({"rc": 2, "status": "UNCERTIFIED_TIMEOUT",
                    "message": "POST_DRAFT_VISION_QC_TIMEOUT: internal visual call timed out; draft retained for deferred QC",
                    "output": str(output), "report": payload,
                    "nonblocking_timeout": True, "failed_stage": "qc", "resume_stage": "qc"})
        issues = payload.get("issues") or ((p.stdout or "") + (p.stderr or ""))[-1200:]
        return finish({"rc": p.returncode or 2, "status": status,
                "message": "DRAFT_VISUAL_QC_BLOCKED: %s" % str(issues)[-1600:],
                "output": str(output), "report": payload})
    return finish({"rc": 0, "status": status, "output": str(output),
            "report": payload})


def resume_task_qc(task: dict, *, delivery_only: bool = False) -> dict:
    if str(SKILL) not in sys.path:
        sys.path.insert(0, str(SKILL))
    from orchestrator.file_safety import atomic_write_text
    rid = str(task.get("record_id") or "")
    if not rid or pathlib.Path(rid).name != rid:
        raise ValueError("invalid record_id")
    task_dir = WORK / rid
    task_dir.mkdir(parents=True, exist_ok=True)
    run_id = "%s-qc-%s" % (rid, uuid.uuid4().hex[:8])
    record_lock = _acquire_record_lock(task_dir, run_id)
    try:
        previous = _read_json(task_dir / "done.json")
        retained = {}
        requested = {str(name) for name in previous.get("drafts") or []}
        for state_path in (task_dir / "report").glob("**/qc_stage.json"):
            state = _read_json(state_path)
            draft = pathlib.Path(str(state.get("draft") or ""))
            if draft.is_dir() and draft.name in requested:
                retained[draft.name] = (draft, state_path.parent)
        for index, name in enumerate(previous.get("drafts") or [], 1):
            draft = DRAFTS / str(name)
            report = task_dir / "report" / (str(task.get("title") or rid) if index == 1 else "report_%d" % index)
            if draft.is_dir():
                retained[str(name)] = retained.get(str(name), (draft, report))
        if not retained:
            raise ValueError("QC_RESUME_NO_RETAINED_DRAFT")
        reports = []
        if delivery_only:
            reports = list(previous.get("qc_reports") or [])
            if {row.get("draft") for row in reports if isinstance(row, dict) and row.get("status") == "PASS"} != set(retained):
                raise ValueError("DELIVERY_RESUME_QC_EVIDENCE_MISSING")
        else:
            for name, (draft, report_dir) in retained.items():
                answer = run_post_draft_qc(draft, report_dir)
                reports.append({"draft": name, "status": answer.get("status"),
                                "report": answer.get("output")})
        all_pass = all(row["status"] == "PASS" for row in reports)
        preview = requested_mode(task) == "preview"
        missing_drafts = max(0, max(1, int(task.get("count") or 1)) - len(retained))
        complete = all_pass and not missing_drafts
        payload = dict(previous, record_id=rid, drafts=list(retained), qc_reports=reports,
                       status="PREVIEW_READY" if complete else "PARTIAL",
                       resume_stage=((None if preview else "delivery") if complete else
                                     "build" if all_pass else "qc"),
                       terminal_state=(("PREVIEW_LOCAL_ONLY" if preview else "QC_READY_FOR_DELIVERY") if complete else
                                       "MISSING_REQUESTED_DRAFTS" if all_pass else "QC_PENDING"),
                       failed_stage=None if complete else "build" if all_pass else "qc",
                       missing_draft_count=missing_drafts, safe_to_continue=True,
                       finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if preview:
            payload.update(delivery_mode="preview", distribution_status="LOCAL_ONLY")
        atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        if complete and not SKIP_SHIP and not preview:
            result = finalize_closed_loop(task_dir, task, list(retained), reports)
            payload = _read_json(task_dir / "done.json")
            payload["resume_stage"] = None if result.get("ok") else "delivery"
            payload["terminal_state"] = "DELIVERED" if result.get("ok") else "QC_READY_FOR_DELIVERY"
            payload["safe_to_continue"] = True
            atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        return payload
    finally:
        _release_record_lock(record_lock, run_id)


def ship_one(draft_dir: pathlib.Path, task_dir: pathlib.Path | None = None,
             frozen: dict | None = None, *, context: DeliveryContext | None = None,
             delivery_path: pathlib.Path | None = None) -> dict:
    skill = context.skill_root if context else SKILL
    work = context.work_root if context else WORK
    python = context.python if context else PY
    require_ship_dependencies(skill.parent)
    source_identity = production_eval.output_identity([draft_dir])
    task_dir = task_dir or (work / '.manual-ship-stage')
    stage_name = delivery_path.name if delivery_path is not None else draft_dir.name
    staging = task_dir / 'shipping-stage' / (uuid.uuid4().hex) / stage_name
    delivery_facts = {'delivery_path': delivery_path.as_posix()} if delivery_path is not None else {}
    from tools.native_drafts import is_native
    if is_native(draft_dir):
        from tools.native_delivery import ship as ship_native
        try:
            options = {'delivery_path': delivery_path} if delivery_path is not None else {}
            payload = ship_native(draft_dir, staging, **options)
            if production_eval.output_identity([draft_dir]) != source_identity:
                raise RuntimeError('SOURCE_CHANGED_DURING_DELIVERY')
            receipt = {'schema_version': 1, 'status': 'VERIFIED', 'draft_name': draft_dir.name,
                'task_id': (frozen or {}).get('task_id'), 'run_id': (frozen or {}).get('run_id'),
                'contract_hash': (frozen or {}).get('contract_hash'),
                'source_output_sha256': source_identity['sha256'], 'staging_path': str(staging),
                'nas_target': payload['dist_target'], 'transformed_tree_sha256': payload['staged_tree_sha256'],
                'transformed_file_count': payload['staged_file_count'], 'nas_root_verified': True,
                'distribution_verified': True, 'shared_media_references_verified': True,
                'shared_reference_root': payload['shared_reference_root'], 'draft_backend': 'headless',
                **delivery_facts}
            return {'rc': 0, 'out': 'HEADLESS_SHARED_COPY_VERIFIED', 'receipt': receipt, 'distribution': payload}
        except (OSError, ValueError, RuntimeError) as exc:
            return {'rc': 2, 'out': str(exc), 'staging_path': str(staging),
                    'source_output_sha256': source_identity['sha256']}
    cmd = [python, str(skill / "orchestrator" / "ship_distribute.py"),
           "--draft", str(draft_dir), "--style", "unc", "--work", str(staging.parent)]
    if delivery_path is not None:
        cmd.extend(["--delivery-path", delivery_path.as_posix()])
    env = dict(os.environ, PYTHONUTF8="1")
    p = subprocess.run(cmd, cwd=str(skill), env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       timeout=600)
    raw = (p.stdout or "").strip().splitlines()
    payload = None
    for line in reversed(raw):
        try:
            candidate = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if (p.returncode != 0 or not payload or payload.get('status') != 'OK'
            or payload.get('nas_root_verified') is not True
            or payload.get('distribution_verified') is not True
            or payload.get('shared_media_references_verified') is not True
            or not payload.get('dist_target')):
        return {"rc": p.returncode or 2, "out": (p.stdout or p.stderr or "")[-1200:],
                "staging_path": str(staging), "source_output_sha256": source_identity['sha256'],
                "distribution": payload or {"status": "UNCERTIFIED"}}
    if production_eval.output_identity([draft_dir]) != source_identity:
        return {"rc": 2, "out": 'SOURCE_CHANGED_DURING_DELIVERY',
                "staging_path": str(staging), "source_output_sha256": source_identity['sha256']}
    receipt = {
        'schema_version': 1, 'status': 'VERIFIED',
        'draft_name': draft_dir.name,
        'task_id': (frozen or {}).get('task_id'), 'run_id': (frozen or {}).get('run_id'),
        'contract_hash': (frozen or {}).get('contract_hash'),
        'source_output_sha256': source_identity['sha256'],
        'staging_path': str(staging),
        'nas_target': payload['dist_target'],
        'transformed_tree_sha256': payload['staged_tree_sha256'],
        'transformed_file_count': payload['staged_file_count'],
        'nas_root_verified': payload['nas_root_verified'],
        'distribution_verified': payload['distribution_verified'],
        'shared_media_references_verified': payload['shared_media_references_verified'],
        'shared_reference_root': payload['shared_reference_root'],
        **delivery_facts,
    }
    return {"rc": 0, "out": (p.stdout or "")[-600:], "receipt": receipt,
            "distribution": payload}


def _save_frozen_task(task_dir: pathlib.Path, task: dict, frozen: dict) -> None:
    if (str(task.get("task_id") or task.get("record_id") or "").strip() != str(frozen.get("task_id") or "")
            or production_eval.digest(task) != frozen.get("task_sha256")):
        raise ValueError("TASK_CONTRACT_CONTENT_MISMATCH")
    from orchestrator.file_safety import atomic_write_text
    atomic_write_text(task_dir / "task.json", json.dumps(task, ensure_ascii=False, indent=2))


def _package_validator(task: dict):
    if "catalog_draft" in task:
        from tools.acceptance.catalog_draft import validate_package
        return validate_package
    return validate_draft_package


def finalize_closed_loop(task_dir: pathlib.Path, task: dict, drafts: list[str],
                         qc_reports: list[dict], delivery_receipts: list[dict] | None = None, *,
                         context: DeliveryContext | None = None) -> dict:
    explicit = context is not None
    context = context or DeliveryContext(
        draft_root=DRAFTS, workflow_root=PIPE, skill_root=SKILL, work_root=WORK,
        runtime_root=pathlib.Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(PIPE_ROOT))),
        closed_loop_tool=CLOSED_LOOP_TOOL, closed_loop_policy=CLOSED_LOOP_POLICY,
        python=PY)
    evaluate = (lambda *args: evaluate_task(*args, context=context)) if explicit else evaluate_task
    ship = (lambda *args, **kwargs: ship_one(*args, context=context, **kwargs)) if explicit else ship_one
    return acceptance_finalization.finalize_closed_loop(
        task_dir, task, drafts, qc_reports, delivery_receipts, context=context,
        read_json=_read_json, evaluate=evaluate, validate_package=_package_validator(task),
        ship=ship, run=subprocess.run, verify_shared=verify_shared, tree_identity=tree_identity)


def evaluate_task(task_dir: pathlib.Path, task: dict, drafts: list[str],
                  qc_reports: list[dict], frozen: dict, *, context: DeliveryContext | None = None) -> dict:
    runtime_root = context.runtime_root if context else pathlib.Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(PIPE_ROOT)))
    return task_review.evaluate_task(
        task_dir, task, drafts, qc_reports, frozen, draft_root=context.draft_root if context else DRAFTS,
        runtime_root=runtime_root, package_validator=_package_validator(task),
        read_json=_read_json)


def publish_failure_notification(task_dir: pathlib.Path) -> dict:
    task_path = task_dir / "task.json"
    done_path = task_dir / "done.json"
    if not CLOSED_LOOP_TOOL.is_file() or not CLOSED_LOOP_POLICY.is_file():
        return {"ok": False, "reason": "CLOSED_LOOP_TOOL_OR_POLICY_MISSING"}
    command = [PY, str(CLOSED_LOOP_TOOL), "failure-update",
               "--task-json", str(task_path), "--done-json", str(done_path),
               "--policy", str(CLOSED_LOOP_POLICY)]
    try:
        result = subprocess.run(command, cwd=str(PIPE), capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                timeout=150)
        raw = (result.stdout or result.stderr or "")[-6000:]
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            payload = {"ok": False, "reason": raw}
        payload.setdefault("returncode", result.returncode)
        log("FAILURE_NOTIFICATION record=%s ok=%s feedback_only=%s" % (
            task_dir.name, payload.get("ok"), payload.get("feedback_only_ok")))
        return payload
    except Exception as exc:  # noqa: BLE001
        log("FAILURE_NOTIFICATION_DEFERRED record=%s reason=%s" % (task_dir.name, exc))
        return {"ok": False, "reason": str(exc)}


def validate_draft_package(draft_dir: pathlib.Path) -> dict:
    return task_review.validate_draft_package(draft_dir, video_extensions=VIDEO_EXTS)


def select_queue_for_single_run(queue: list[dict], *,
                                record_id: str = "",
                                force_rebuild: bool = False) -> list[dict]:
    return queue_contracts.select_queue_for_single_run(
        queue, record_id=record_id, force_rebuild=force_rebuild,
        resume_partial=os.environ.get("JY_TASK_RESUME_PARTIAL", "").strip() == "1")


def _queue_preflight(task: dict) -> dict:
    issues = []
    try:
        requested_mode(task)
    except ValueError as exc:
        issues.append(str(exc))
    configuration_error = _runtime_facts().get("vision_configuration_error")
    if configuration_error:
        issues.append(configuration_error)
    rid = str(task.get("record_id") or "").strip()
    if not rid:
        issues.append("record_id missing")
    version_path = SKILL / "VERSION"
    if _pipeline_version() == "unknown" or not version_path.is_file():
        issues.append("pipeline VERSION missing or unreadable")
    try:
        require_ship_dependencies(SKILL.parent)
    except RuntimeError as exc:
        issues.append(str(exc))
    from tools import edit_plan
    from tools.acceptance import catalog_draft
    sources = []
    try:
        if edit_plan.planned(task):
            sources = list(edit_plan.sources(edit_plan.bind(task, WORK)).values())
        elif "catalog_draft" in task:
            sources = catalog_draft.selected_inputs(task)
        else:
            issues.append("EDIT_PLAN_REQUIRED")
    except (KeyError, TypeError, OSError, ValueError) as exc:
        issues.append(str(exc))
    if not DRAFTS.parent.is_dir():
        issues.append("draft root parent unavailable: %s" % DRAFTS.parent)
    if not str(task.get("script") or "").strip():
        issues.append("script empty")
    return {"ok": not issues, "issues": issues, "source_count": len(sources)}


def _record_queue_preflight_block(task: dict, prior: dict, preflight: dict) -> dict:
    rid = str(task.get("record_id") or "").strip()
    task_dir = WORK / rid
    task_dir.mkdir(parents=True, exist_ok=True)
    report_root = task_dir / "report"
    report_root.mkdir(parents=True, exist_ok=True)
    run_id = "%s-preflight-%s" % (rid, uuid.uuid4().hex[:8])
    parent_run_id = str(prior.get("run_id") or task.get("parent_run_id") or "").strip() or None
    failures = [{"phase": "queue_preflight", "type": "environment",
                 "message": str(item)} for item in (preflight.get("issues") or [])]
    error = "ENVIRONMENT_PRECHECK_FAILED: " + "; ".join(
        str(item) for item in (preflight.get("issues") or []))
    contract = _batch_result_contract(
        "ERROR", run_id=run_id, failures=failures, error=error,
        parent_run_id=parent_run_id, task_id=str(task.get("task_id") or rid),
        manifest_sha256=_payload_sha256(task), runtime=_runtime_facts(),
        task_log=str(report_root))
    payload = {
        "record_id": rid, "status": "ERROR", "drafts": [],
        "error": error, "failures": failures,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        **contract,
    }
    (task_dir / "done.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    progress({"record_id": rid, "event": "queue_preflight_blocked",
              "error": error, "source_count": preflight.get("source_count", 0),
              **contract})
    log("QUEUE PREFLIGHT BLOCKED record_id=%s: %s" % (rid, error))
    return payload


def _task_receipt_complete(task_log: str) -> bool:
    root = pathlib.Path(task_log)
    if not root.is_dir():
        return False
    candidates = [root]
    try:
        candidates.extend(path for path in root.rglob("result.json")
                         if path.is_file())
    except OSError:
        return False
    for candidate in candidates:
        result_path = candidate if candidate.name == "result.json" else candidate / "result.json"
        receipt_dir = result_path.parent
        events_path = receipt_dir / "events.jsonl"
        if not result_path.is_file() or not events_path.is_file():
            continue
        try:
            receipt = _read_json(result_path)
            finished = any(
                str(json.loads(line).get("event") or "") == "task_finished"
                for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip())
        except (OSError, ValueError, TypeError):
            continue
        if receipt and finished:
            return True
    return False


def _continuation_allowed(task: dict) -> tuple[bool, dict]:
    rid = str(task.get("record_id") or "").strip()
    done_path = WORK / rid / "done.json"
    if not done_path.is_file():
        return True, {}
    try:
        payload = json.loads(done_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False, {"reason": "DONE_JSON_INVALID"}
    if bool(payload.get("safe_to_continue")) and payload.get("terminal_state") == "SUCCESS":
        task_log = str(payload.get("task_log") or "").strip()
        if task_log:
            if not _task_receipt_complete(task_log):
                return False, {**payload, "reason": "TASK_RECEIPT_INCOMPLETE"}
        elif payload.get("pipeline_version") == _pipeline_version():
            return False, {**payload, "reason": "TASK_RECEIPT_MISSING"}
        elif not payload.get("finished_at"):
            return False, {**payload, "reason": "TASK_FINISH_EVENT_MISSING"}
        if payload.get("pipeline_version") == _pipeline_version():
            missing = [key for key in ("task_id", "manifest_sha256", "runtime")
                       if not payload.get(key)]
            if missing:
                return False, {**payload, "reason": "RUN_RECEIPT_FIELDS_MISSING",
                               "missing_fields": missing}
        return True, payload
    explicit = bool(
        task.get("force_rebuild") or task.get("retry_error") or
        task.get("retry_deferred") or
        os.environ.get("JY_TASK_SKIP_CURRENT", "").strip() == "1"
    )
    return explicit, payload


def _mark_deferred(task: dict, prior: dict) -> dict:
    rid = str(task.get("record_id") or "").strip()
    task_dir = WORK / rid
    task_dir.mkdir(parents=True, exist_ok=True)
    report_root = task_dir / "report"
    report_root.mkdir(parents=True, exist_ok=True)
    old_run_id = str(prior.get("run_id") or "").strip() or None
    run_id = "%s-deferred-%s" % (rid, uuid.uuid4().hex[:8])
    contract = _batch_result_contract(
        "DEFERRED", run_id=run_id, parent_run_id=old_run_id,
        task_id=str(task.get("task_id") or rid),
        manifest_sha256=_payload_sha256(task), runtime=_runtime_facts(),
        task_log=str(report_root))
    payload = dict(prior or {})
    payload.update({
        "record_id": rid,
        "status": "DEFERRED",
        "run_id": run_id,
        "parent_run_id": old_run_id,
        "pipeline_version": _pipeline_version(),
        "deferred_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "deferred_reason": "operator_skip_current",
        **contract,
    })
    (task_dir / "done.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    progress({"record_id": rid, "event": "deferred",
              "reason": "operator_skip_current", **contract})
    return payload


def main():
    queue_path = WORK / "batch_queue.json"
    if not queue_path.exists():
        log("queue missing: %s" % queue_path)
        sys.exit(2)
    all_tasks = json.loads(queue_path.read_text(encoding="utf-8"))
    target_id = os.environ.get("JY_TASK_RECORD_ID", "").strip()
    force_rebuild = os.environ.get("JY_TASK_FORCE_REBUILD", "").strip() == "1"
    skip_requested = os.environ.get("JY_TASK_SKIP_CURRENT", "").strip() == "1"
    if skip_requested and target_id:
        log("QUEUE_SELECTION_ERROR JY_TASK_SKIP_CURRENT cannot be combined with JY_TASK_RECORD_ID")
        sys.exit(2)
    try:
        queue = select_queue_for_single_run(
            all_tasks, record_id=target_id, force_rebuild=force_rebuild)
    except ValueError as exc:
        log("QUEUE_SELECTION_ERROR %s" % exc)
        sys.exit(2)
    if not queue:
        log("QUEUE empty; no task selected")
        return
    log("QUEUE single-step total=%d selected=%s" % (
        len(all_tasks), queue[0].get("record_id")))
    allowed, prior = _continuation_allowed(queue[0])
    if skip_requested and not target_id:
        _mark_deferred(queue[0], prior)
        remaining = [dict(item) for item in all_tasks
                     if str(item.get("record_id") or "").strip() !=
                     str(queue[0].get("record_id") or "").strip()]
        queue = select_queue_for_single_run(remaining)
        if not queue:
            log("QUEUE skip recorded; no next task remains")
            return
        allowed, prior = _continuation_allowed(queue[0])
    if not allowed:
        rid = str(queue[0].get("record_id") or "")
        hold = _batch_result_contract(
            str(prior.get("status") or "ERROR"),
            run_id=str(prior.get("run_id") or (rid + "-hold")),
            failures=prior.get("failures") or [],
            error=str(prior.get("error") or prior.get("reason") or ""),
            parent_run_id=prior.get("parent_run_id"),
        )
        for key in ("terminal_state", "failure_class", "failure_code", "retryable"):
            if key in prior and prior.get(key) is not None:
                hold[key] = prior[key]
        progress({"record_id": rid, "event": "queue_hold",
                  "reason": "previous task is not safe_to_continue",
                  **hold, "safe_to_continue": False,
                  "next_action": "manual_review"})
        log("QUEUE HOLD record_id=%s terminal_state=%s failure_class=%s; explicit retry/skip required" % (
            rid, hold.get("terminal_state"), hold.get("failure_class")))
        return
    preflight = _queue_preflight(queue[0])
    if not preflight.get("ok"):
        _record_queue_preflight_block(queue[0], prior, preflight)
        return
    if not (queue[0].get("batch_id") or queue[0].get("batch_identity")):
        queue[0]["worker_batch_identity"] = first_pass.queue_identity(all_tasks)
    from tools.batch_dispatch import dispatch
    dispatch(queue, work=WORK)
    log("BATCH FINISHED")


if __name__ == "__main__":
    main()
