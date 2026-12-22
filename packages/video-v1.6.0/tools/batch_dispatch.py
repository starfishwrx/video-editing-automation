"""Single host batch supervisor; build only from selected shots or an explicit edit timeline.

Run with ``python -m tools.batch_dispatch run --queue work/batch_queue.json``.
All subprocesses inherit the same immutable policy file and account slot path.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "doubao-jianying-orchestrator"
if str(SKILL) not in sys.path:
    sys.path.insert(0, str(SKILL))
from orchestrator.file_safety import atomic_write_text, file_lock
from orchestrator.runtime_policy import RuntimePolicy, load_policy
from orchestrator.proc_slots import slot
from orchestrator.visual_qc_contract import report_status, report_matches_draft
from tools import edit_plan
from tools.queueing.contracts import meeting_bgm_spec, task_runtime_overrides


def _string_seconds(value) -> str:
    try:
        val = float(value)
        return str(int(val)) if float(val).is_integer() else str(val)
    except Exception:
        return str(value)


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def formal_delivery_count(receipt: dict, task: dict | None = None) -> int:
    if receipt.get("distribution_status") != "SHIPPED_VERIFIED":
        return 0
    passed = set()
    for row in receipt.get("qc_reports", []):
        if not isinstance(row, dict) or row.get("status") != "PASS" or not row.get("report"):
            continue
        report = _read(Path(row["report"]))
        if task and "catalog_draft" in task:
            from tools.workflow import catalog_intake
            draft = Path(str(report.get("draft") or ""))
            passed_report = bool(report.get("draft")) and catalog_intake.qc_status(
                report, draft=draft, task=task, report_dir=Path(row["report"]).parent) == "PASS"
        else:
            passed_report = (report_status(report) == "PASS" and report.get("draft")
                             and report_matches_draft(report, Path(report["draft"])))
        if passed_report:
            passed.add(str(row.get("draft")))
    delivered = {str(row.get("draft_name")) for row in receipt.get("distribution_receipts", [])
                 if isinstance(row, dict) and row.get("draft_name")
                 and row.get("status") == "VERIFIED" and row.get("nas_target")
                 and row.get("shared_media_references_verified") is True}
    return len(passed & delivered & {str(name) for name in receipt.get("drafts", [])})


def _qc_pending(task: dict, work: Path) -> bool:
    directory = work / task["record_id"]
    if "catalog_draft" in task and not (directory / "eval" / "active_contract.json").is_file():
        return False
    done = _read(directory / "done.json")
    if done.get("resume_stage") == "qc":
        return True
    if done.get("drafts"):
        reports = {row.get("draft"): row for row in done.get("qc_reports", []) if isinstance(row, dict)}
        for name in done["drafts"]:
            row = reports.get(name) or {}
            report = _read(Path(row["report"])) if row.get("report") else {}
            if "catalog_draft" in task:
                from tools.workflow import catalog_intake
                current = (catalog_intake.qc_status(report, draft=Path(report["draft"]), task=task,
                            report_dir=Path(row["report"]).parent)
                           if report.get("draft") and row.get("report") else "UNCERTIFIED")
            else:
                current = (report_status(report) if report.get("draft") and
                           report_matches_draft(report, Path(report["draft"])) else "UNCERTIFIED")
            if row.get("status") != "PASS" or current != "PASS":
                return True
    if any(row.get("status") not in {"PASS", "PASS_WITH_GAPS", "PASS_WITH_DEGRADED"}
           for row in done.get("qc_reports", []) if isinstance(row, dict)):
        return bool(done.get("drafts"))
    return any(_read(path).get("resume_stage") == "qc"
               for path in (work / task["record_id"] / "report").glob("**/qc_stage.json"))


def _child_env(policy_file: Path, policy: RuntimePolicy, task: dict | None = None) -> dict:
    env = dict(os.environ, PYTHONUTF8="1",
        JY_CONCURRENCY_POLICY_FILE=str(policy_file), JY_SLOT_DIR=policy.slot_dir,
        JY_VISION_TEXT_PASS="1",
        JY_VISION_SLOTS=str(policy.vision_slots),
        JY_VISION_BATCH_WORKERS=str(policy.api_workers),
        JY_VISION_PREP_WORKERS=str(policy.prep_workers),
        JY_VISION_PREP_SLOTS=str(policy.prep_slots),
        JY_VISION_TIMEOUT=_string_seconds(policy.request_timeout),
        JY_POST_QC_TIMEOUT_S=_string_seconds(policy.request_timeout),
        JY_POST_QC_STAGE_TIMEOUT_S=str(policy.qc_stage_timeout),
        JY_TASK_BUDGET_S=str(int(policy.task_timeout)), JY_TASK_BUDGET_OVERRIDE="1",
        JY_TASK_DEADLINE_EPOCH=str(time.time() + policy.task_timeout))
    if task:
        env["JY_TASK_RECORD_ID"] = task["record_id"]
    env.pop("JY_SHARED_ANALYSIS_FILE", None)
    env.pop("JY_DISPATCH_DELIVERY_RUN", None)
    env.pop("JY_STAGE_DEADLINE_TS", None)
    env.pop("JY_STAGE_DEADLINE_EPOCH", None)
    env["JY_TASK_DEADLINE_TS"] = env["JY_TASK_DEADLINE_EPOCH"]
    return env


def _voice_error(task: dict) -> str | None:
    from orchestrator.audio import library_resources
    from orchestrator.task_inputs import normalize_meeting_task
    from orchestrator.voice_catalog import resolve_voice
    from orchestrator.voice_request import select_voice_tempo
    try:
        task = normalize_meeting_task(task)
        if str(task.get("voice_tempo_status") or "").lower() == "invalid":
            return "VOICE_TEMPO_INVALID: refusing category-default fallback"
        voice = str(task.get("voice") or "").strip() or os.environ.get("JY_OPERATOR_VOICE", "").strip()
        select_voice_tempo(voice, voice_tempo=task.get("voice_tempo"))
        for name in ("jianying_voice_catalog.csv", "tts_speakers.csv"):
            library_resources.read_catalog(name)
        if voice and voice.lower() not in {"default", "默认"}:
            resolve_voice(voice)
    except (ValueError, TypeError, library_resources.RuntimeCatalogError) as exc:
        return str(exc)
    return None


def _bgm_error(task: dict) -> str | None:
    from orchestrator.audio import bgm_request, bgm_selector, library_resources
    try:
        spec = bgm_request.normalize(task.get("bgm"))
        if not spec.get("path"):
            library_resources.read_catalog("cloud_music_library.csv")
            requested = str(spec.get("music_id") or "").strip()
            if requested and not bgm_selector.select_bgm(music_id=requested):
                return "BGM_REQUIRED_NO_MATCHING_TRACK"
    except (ValueError, TypeError, library_resources.RuntimeCatalogError) as exc:
        return str(exc)
    return None


def _production_preflight(task: dict, *, environment_cache: dict | None = None,
                          check_narration: bool = True) -> dict:
    from orchestrator.application.cli import _production_environment_report
    from orchestrator.runtime.platform_env import environment_report
    from orchestrator.runtime.task_log import runtime_facts
    from orchestrator.task_inputs import validate_explicit_audio
    from tools.acceptance.delivery_gate import requested_mode

    manifest = task_runtime_overrides(task)
    manifest["delivery_mode"] = requested_mode(task)
    manifest["bgm"] = task.get("bgm")
    facts = runtime_facts(manifest)
    error = facts.get("vision_configuration_error")
    if error:
        return {"ready": False, "reason": error, "runtime": facts}
    if environment_cache is None:
        base = environment_report(refresh=True)
    else:
        if "base" not in environment_cache:
            environment_cache["base"] = environment_report(refresh=True)
        base = environment_cache["base"]
    report = _production_environment_report(base, manifest, require_vision=True)
    selected_media = (report.get("draft_backend_check") or {}).get("media_tools") or base
    for name in ("ffmpeg", "ffprobe"):
        facts[name] = selected_media.get(name)
    if report.get("ready") and check_narration:
        try:
            if edit_plan.planned(task):
                from tools.acceptance.catalog_cut_qc import _settings
                _settings()
                edit_plan.sources(task)
            elif "catalog_draft" in task:
                from tools.workflow import catalog_intake
                catalog_intake.selected_inputs(task)
                return {"ready": True, "reason": None, "runtime": facts}
            else:
                raise ValueError("EDIT_PLAN_REQUIRED")
        except (OSError, ValueError, TypeError) as exc:
            return {"ready": False, "reason": str(exc), "runtime": facts}
        try:
            bgm = meeting_bgm_spec(task.get("bgm"), base_dir=ROOT)
            if bgm.get("path"):
                validate_explicit_audio([{"audio": bgm["path"]}], ROOT,
                                        ffprobe=str(facts.get("ffprobe") or "ffprobe"))
        except (OSError, ValueError, TypeError):
            return {"ready": False, "reason": "BGM_SOURCE_AUDIO_INVALID", "runtime": facts}
    return {"ready": bool(report.get("ready")), "reason": report.get("reason"), "runtime": facts}


def run_task(task: dict, stage: str, env: dict, work: Path) -> dict:
    env = dict(env, JY_FIRST_PASS_COHORT=str(task.get("_dispatch_first_pass_cohort") or ""),
               JY_FIRST_PASS_RECORD=task["record_id"])
    if task.get("_dispatch_history_root"):
        env["JY_EDIT_HISTORY_ROOT"] = task["_dispatch_history_root"]
    if task.get("_dispatch_edit_batch"):
        env["JY_EDIT_BATCH_ID"] = task["_dispatch_edit_batch"]
    task = {key: value for key, value in task.items() if not key.startswith("_dispatch_")}
    task_dir = work / task["record_id"]
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / ("catalog_candidate.json" if "catalog_draft" in task and stage == "build" else "task.json")
    prior_deliveries = formal_delivery_count(_read(task_dir / "done.json"), task)
    if stage in {"qc", "delivery"}:
        if not path.is_file():
            raise ValueError("TASK_SNAPSHOT_REQUIRED_FOR_RESUME")
        if str(_read(path).get("record_id") or "") != str(task["record_id"]):
            raise ValueError("TASK_SNAPSHOT_RECORD_MISMATCH")
    else:
        atomic_write_text(path, json.dumps(task, ensure_ascii=False, indent=2))
    env = dict(env, JY_WORK_ROOT=str(work))
    defer = (stage != "delivery" and "catalog_draft" in task
             and str(task.get("delivery_mode", "")).strip().lower() == "formal"
             and env.get("JY_SKIP_SHIP", "").strip() != "1")
    if defer:
        # The worker persists the frozen draft and the verified QC report before exiting.
        env["JY_SKIP_SHIP"] = "1"
    proc = subprocess.run([sys.executable, "-m", "tools.batch_dispatch", "_worker",
        "--task-file", str(path), "--stage", stage], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=max(1, float(env["JY_TASK_DEADLINE_EPOCH"]) - time.time()) + 30)
    log = "dispatch_delivery.log" if stage == "delivery" else "dispatch_worker.log"
    atomic_write_text(task_dir / log, (proc.stdout or "") + "\n" + (proc.stderr or ""))
    receipt = _read(task_dir / "done.json")
    handoff = (defer and proc.returncode == 0 and receipt.get("record_id") == task["record_id"]
               and receipt.get("status") == "PREVIEW_READY"
               and receipt.get("terminal_state") == "QC_READY_FOR_DELIVERY"
               and receipt.get("resume_stage") == "delivery" and receipt.get("run_id")
               and receipt.get("qc_reports") and all(isinstance(r, dict) and r.get("status") == "PASS"
                                                      for r in receipt["qc_reports"]))
    deliveries = max(0, formal_delivery_count(receipt, task) - prior_deliveries) if proc.returncode == 0 else 0
    preflight_only = (receipt.get("status") == "ERROR" and any(
        isinstance(row, dict) and row.get("preflight_only") is True for row in receipt.get("failures") or []))
    return {"record_id": task["record_id"], "stage": stage, "rc": proc.returncode,
            **({"delivery_run_id": receipt["run_id"]} if handoff else {}),
            "formal_deliveries": deliveries, "verified_draft_deliveries": deliveries,
            "delivery_metric": "verified_draft_deliveries", "final_mp4_deliveries": None,
            "preflight_only": preflight_only, "retryable": receipt.get("retryable"),
            "resume_stage": receipt.get("resume_stage"),
            "status": "ERROR" if proc.returncode else receipt.get("status", "UNCERTIFIED"),
            "error": (proc.stderr or "").strip()[-600:] if proc.returncode else receipt.get("error")}


def _deliver(runner, task, env, work, production, queued_at):
    """Continue a passed formal job in its original budget and emit one final result."""
    started = time.monotonic()
    try:
        if time.time() >= float(env["JY_TASK_DEADLINE_EPOCH"]):
            raise TimeoutError("DELIVERY_QUEUE_DEADLINE_EXCEEDED")
        outcome = runner(task, "delivery", env, work)
    except Exception as exc:
        outcome = {"record_id": task["record_id"], "stage": "delivery", "status": "ERROR",
                   "error": str(exc), "retryable": True, "resume_stage": "delivery",
                   "formal_deliveries": 0, "verified_draft_deliveries": 0, "rc": 1}
    ended = time.monotonic()
    result = {**production, **outcome, "stage": production["stage"], "final_stage": "delivery",
              "production_elapsed_s": production["elapsed_s"],
              "delivery_queue_wait_s": started - queued_at, "delivery_elapsed_s": ended - started,
              "elapsed_s": production["elapsed_s"] + ended - queued_at}
    result.pop("delivery_run_id", None)
    return result


def submit(tasks: list[dict], *, work: Path, policy: RuntimePolicy,
           resume_stage: str | None = None) -> Path:
    spool = Path(policy.slot_dir) / "batch_submissions"
    spool.mkdir(parents=True, exist_ok=True)
    path = spool / (str(time.time_ns()) + "-" + uuid.uuid4().hex + ".json")
    with file_lock(Path(policy.slot_dir) / "batch_dispatch_lifecycle"):
        atomic_write_text(path, json.dumps({"tasks": tasks, "work_root": str(work.resolve()),
                          "resume_stage": resume_stage, "submitted_at": time.time()},
                          ensure_ascii=False, indent=2))
    return path


@contextmanager
def _supervisor(policy: RuntimePolicy):
    lease = ExitStack()
    try:
        lease.enter_context(file_lock(Path(policy.slot_dir) / "batch_dispatch", timeout=0))
    except TimeoutError:
        yield False
        return
    try:
        yield lease
    finally:
        lease.close()


def dispatch(tasks: list[dict], *, work: Path, policy: RuntimePolicy | None = None,
             runner: Callable = run_task,
             dry_run: bool = False, resume_stage: str | None = None,
             resume_stages: dict[str, str] | None = None,
             on_task_start: Callable | None = None) -> list[dict]:
    from tools import first_pass
    if resume_stage not in (None, "build", "qc", "delivery"):
        raise ValueError("INVALID_RESUME_STAGE")
    resume_stages = resume_stages or {}
    if any(value not in {"qc", "delivery"} for value in resume_stages.values()):
        raise ValueError("INVALID_RESUME_STAGE")
    batch = first_pass.queue_identity(tasks)
    tasks = [{**task, "_dispatch_edit_batch": task.get("_dispatch_edit_batch") or batch,
              "_dispatch_history_root": task.get("_dispatch_history_root") or str(work.resolve())}
             for task in tasks]
    routes = {}
    for task in tasks:
        destination = first_pass.revision_work_root(task, work)
        routes.setdefault(destination, []).append(task)
    if any(destination != work for destination in routes):
        results = []
        for destination, group in routes.items():
            results.extend(dispatch(group, work=destination, policy=policy, runner=runner,
                                    dry_run=dry_run, resume_stage=resume_stage if destination == work else None,
                                    resume_stages=resume_stages if destination == work else None,
                                    on_task_start=on_task_start))
        return results
    policy = policy or load_policy()
    started_at = time.time()
    started_clock = time.monotonic()
    unique, seen, invalid = [], set(), []
    for task in tasks:
        task = dict(task)
        rid = str(task.get("record_id") or "").strip()
        if not rid or Path(rid).name != rid or rid in {".", ".."}:
            raise ValueError("record_id must be one directory name")
        if rid.casefold() not in seen:
            seen.add(rid.casefold())
            task["record_id"] = rid
            try:
                task = edit_plan.bind(task, work)
            except (ValueError, OSError, TypeError) as exc:
                invalid.append({"record_id": rid, "stage": "build", "status": "BLOCKED",
                                "error": str(exc), "retryable": False, "formal_deliveries": 0})
                continue
            task["_dispatch_admitted_clock"] = started_clock
            task["_dispatch_wait_origin"] = "supervisor_admission"
            unique.append(task)
    def is_catalog_revision(task):
        if resume_stage or "catalog_draft" not in task:
            return False
        from tools.workflow.catalog_intake import revision_allowed
        task_dir = work / task["record_id"]
        return revision_allowed(task, task_dir, _read(task_dir / "done.json"))

    def initial_stage(task):
        if task["record_id"] in resume_stages:
            return resume_stages[task["record_id"]]
        if task.get("force_rebuild") or is_catalog_revision(task):
            return "build"
        if resume_stage:
            return resume_stage
        return "qc" if _qc_pending(task, work) else "build"

    pending = [(task, initial_stage(task)) for task in unique]
    pending.sort(key=lambda job: 0 if job[1] == "qc" else 1)
    if dry_run:
        return invalid + [{"record_id": task["record_id"], "stage": stage, **(
                    {"status": "BLOCKED", "error": "EDIT_PLAN_REQUIRED"}
                    if stage == "build" and "catalog_draft" not in task else {})} for task, stage in pending]
    work.mkdir(parents=True, exist_ok=True)
    policy_file = work / "batch_dispatch_policy.json"
    with _supervisor(policy) as owner:
        if not owner:
            return invalid + [{"record_id": task["record_id"], "status": "BLOCKED", "stage": "preflight",
                     "error": "DISPATCH_SUPERVISOR_BUSY_RETRY", "retryable": True, "formal_deliveries": 0}
                    for task in unique]
        atomic_write_text(policy_file, json.dumps(policy.to_dict(), indent=2))
        progress = work / "batch_dispatch_progress.jsonl"
        atomic_write_text(progress, "")
        results = []
        preflight_results, preflight_environment = {}, {}
        submitted_files = set()
        spool_blocked = False
        run_file = work / "dispatch_runs" / (str(time.time_ns()) + "-" + uuid.uuid4().hex[:8] + ".json")
        cohort_path = work / "first_pass_cohorts" / run_file.name
        enrolled = []
        bindings_path = work / "first_pass_cohorts" / "active.json"
        bindings = _read(bindings_path)
        for task in unique:
            previous = _read(work / task["record_id"] / "done.json")
            rid = task["record_id"]
            revision = first_pass.revision(str(task.get("script") or ""))
            identity = {"record_id": rid, "task_id": task.get("task_id") or rid, "product": task.get("product"),
                        "script_sha256": revision, "business_batch": task.get("batch_id") or task.get("batch_identity")}
            saved = bindings.get(rid) or {}
            retained_cohort = first_pass.recovered_cohort(task, previous)
            if (not retained_cohort and saved.get("identity") == identity and not task.get("force_rebuild")
                    and not (previous.get("first_pass_cohort_id") == saved.get("cohort") and previous.get("terminal_state") == "DELIVERED")):
                retained_cohort = saved.get("cohort")
            if (not retained_cohort and not task.get("force_rebuild") and not resume_stage
                    and previous.get("terminal_state") == "DELIVERED" and formal_delivery_count(previous, task) >= max(1, int(task.get("count") or 1))):
                continue
            cohort = retained_cohort or run_file.stem
            task["_dispatch_first_pass_cohort"] = cohort
            bindings[rid] = {"identity": identity, "cohort": cohort}
            if not retained_cohort:
                enrolled.append({**identity, "category": task.get("category"), "first_pass_cohort_id": cohort})
        if enrolled:
            atomic_write_text(cohort_path, json.dumps({"tasks": enrolled}, ensure_ascii=False, indent=2))
        atomic_write_text(bindings_path, json.dumps(bindings, ensure_ascii=False))
        atomic_write_text(run_file, json.dumps({"policy": policy.to_dict(),
            "started_at": started_at, "finished_at": None, "results": []}, indent=2))

        def timed_runner(task, stage, env, task_work):
            before = time.monotonic()
            admitted = task["_dispatch_admitted_clock"]
            try:
                outcome = runner(task, stage, env, task_work)
            except Exception as exc:
                outcome = {"record_id": task["record_id"], "status": "ERROR",
                           "error": str(exc), "formal_deliveries": 0, "rc": 1}
            queue_wait = max(0.0, before - admitted)
            return dict(outcome, stage=stage, elapsed_s=time.monotonic() - before,
                        queue_wait_s=queue_wait, material_wait_s=0.0,
                        worker_queue_wait_s=queue_wait,
                        queue_wait_origin=task["_dispatch_wait_origin"])

        def record(row):
            row.setdefault("verified_draft_deliveries", row.get("formal_deliveries", 0))
            row["delivery_metric"] = "verified_draft_deliveries"
            row["final_mp4_deliveries"] = None
            checked = preflight_results.get(row.get("record_id"))
            if checked:
                row.setdefault("runtime", checked.get("runtime"))
            results.append(row)
            with progress.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(row, at=time.time()), ensure_ascii=False) + "\n")

        for blocked in invalid:
            record(blocked)
        with ThreadPoolExecutor(max_workers=policy.task_workers) as task_pool, \
                ThreadPoolExecutor(max_workers=policy.delivery_workers) as delivery_pool:
            futures = {}
            deliveries = set()
            while True:
                for path in sorted((Path(policy.slot_dir) / "batch_submissions").glob("*.json")):
                    if path in submitted_files:
                        continue
                    submission = _read(path)
                    spool_blocked = True
                    rows = submission.get("tasks") if isinstance(submission.get("tasks"), list) else []
                    ids = [str(row.get("record_id") or "") for row in rows if isinstance(row, dict)]
                    for rid in (ids or [None]):
                        record({"record_id": rid or None, "stage": "preflight", "status": "BLOCKED",
                                "error": "LEGACY_SUBMISSION_REQUIRES_RECOVERY", "retryable": False,
                                "submission": str(path), "next_action": "manual_review",
                                "formal_deliveries": 0})
                    submitted_files.add(path)
                if spool_blocked and pending:
                    for task, _ in pending:
                        record({"record_id": task["record_id"], "stage": "preflight", "status": "BLOCKED",
                                "error": "LEGACY_SUBMISSION_REQUIRES_RECOVERY", "retryable": True,
                                "next_action": "manual_review", "formal_deliveries": 0})
                    pending.clear()
                pending.sort(key=lambda job: 0 if job[1] == "qc" else 1)
                if not pending and not futures:
                    with file_lock(Path(policy.slot_dir) / "batch_dispatch_lifecycle"):
                        if any(path not in submitted_files for path in
                               (Path(policy.slot_dir) / "batch_submissions").glob("*.json")):
                            continue
                        owner.close()
                    break
                for task, stage in list(pending):
                    task_work = Path(task.get("_dispatch_work_root") or work)
                    requested_stage = resume_stages.get(task["record_id"]) or resume_stage
                    if not requested_stage:
                        previous = _read(task_work / task["record_id"] / "done.json")
                        if not task.get("force_rebuild") and formal_delivery_count(previous, task) >= max(1, int(task.get("count") or 1)):
                            pending.remove((task, stage))
                            record({"record_id": task["record_id"], "status": "ALREADY_DELIVERED",
                                    "stage": "complete", "formal_deliveries": 0})
                            continue
                    if stage == "build" and "catalog_draft" not in task:
                        pending.remove((task, stage))
                        record({"record_id": task["record_id"], "stage": "build", "status": "BLOCKED",
                                "error": "EDIT_PLAN_REQUIRED", "retryable": False, "formal_deliveries": 0})
                        continue
                    if stage == "build" and task["record_id"] not in preflight_results and edit_plan.planned(task):
                        voice_error = _voice_error(task)
                        audio_error = voice_error or _bgm_error(task)
                        if audio_error:
                            pending.remove((task, stage))
                            record({"record_id": task["record_id"], "stage": "voice" if voice_error else "bgm",
                                    "status": "BLOCKED", "error": audio_error, "formal_deliveries": 0})
                            continue
                    rid = task["record_id"]
                    if rid not in preflight_results:
                        frozen = _read(task_work / rid / "task.json") if stage in {"qc", "delivery"} else {}
                        actual_task = frozen if frozen.get("record_id") == rid else task
                        try:
                            preflight_results[rid] = _production_preflight(
                                actual_task, environment_cache=preflight_environment,
                                check_narration=stage not in {"qc", "delivery"})
                        except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
                            preflight_results[rid] = {"ready": False, "reason": str(exc)}
                        for warning in (preflight_results[rid].get("runtime") or {}).get("configuration_warnings", []):
                            print("WARNING: " + warning, file=sys.stderr)
                    checked = preflight_results[rid]
                    if not checked.get("ready"):
                        pending.remove((task, stage))
                        record({"record_id": rid, "stage": "preflight", "status": "BLOCKED",
                                "error": "ENVIRONMENT_PRECHECK_FAILED: " + str(checked.get("reason") or "NOT_READY"),
                                "retryable": True, "formal_deliveries": 0})
                        continue
                    shipping = stage == "delivery"
                    if shipping and len(deliveries) >= policy.delivery_workers:
                        continue
                    if not shipping and len(futures) - len(deliveries) >= policy.task_workers:
                        continue
                    env = _child_env(policy_file, policy, task)
                    if on_task_start:
                        on_task_start(task, stage)
                    pool = delivery_pool if shipping else task_pool
                    future = pool.submit(timed_runner, task, stage, env, task_work)
                    futures[future] = (task, task_work, env)
                    if shipping:
                        deliveries.add(future)
                    pending.remove((task, stage))
                if not futures:
                    continue
                poll_interval = float(os.environ.get("JY_DISPATCH_POLL_INTERVAL_S", "1.0"))
                completed, _ = wait(futures, timeout=max(0.01, poll_interval), return_when=FIRST_COMPLETED)
                if not completed:
                    continue
                for future in completed:
                    task, task_work, env = futures.pop(future)
                    deliveries.discard(future)
                    try:
                        row = future.result()
                        if row.get("delivery_run_id"):
                            delivery_env = dict(env, JY_DISPATCH_DELIVERY_RUN=row["delivery_run_id"])
                            follow = delivery_pool.submit(_deliver, runner, task, delivery_env, task_work,
                                                          row, time.monotonic())
                            futures[follow] = (task, task_work, delivery_env)
                            deliveries.add(follow)
                        else:
                            record(row)
                    except Exception as exc:
                        record({"record_id": task["record_id"], "status": "ERROR",
                                "error": str(exc), "formal_deliveries": 0})
        atomic_write_text(run_file, json.dumps({"policy": policy.to_dict(),
            "started_at": started_at, "finished_at": time.time(), "results": results,
            "request_events": [str(path) for path in Path(policy.slot_dir).glob("vision_requests_*.jsonl")]},
            ensure_ascii=False, indent=2))
        return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "resume", "submit"):
        sub = subs.add_parser(name)
        sub.add_argument("--queue", type=Path)
        sub.add_argument("--work-root", type=Path)
        sub.add_argument("--dry-run", action="store_true")
        if name == "resume":
            sub.add_argument("--record-id", required=True)
            sub.add_argument("--stage", choices=("qc", "build", "delivery"), required=True)
    worker = subs.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("--task-file", type=Path, required=True)
    worker.add_argument("--stage", choices=("qc", "delivery", "build"), required=True)
    args = parser.parse_args(argv)
    if args.command == "_worker":
        import batch_worker
        task = _read(args.task_file)
        policy = load_policy()
        shipping = args.stage == "delivery"
        with slot("production_delivery" if shipping else "production_task",
                  policy.delivery_workers if shipping else policy.task_workers,
                  slot_dir=Path(policy.slot_dir), timeout=0) as admission:
            if not admission.acquired:
                raise RuntimeError("DISPATCH_TASK_CAPACITY_EXCEEDED")
            if "catalog_draft" in task:
                from tools.workflow import catalog_intake
                receipt = catalog_intake.process(task, stage=args.stage, worker=batch_worker)
                error = receipt.get("attempt_error") or receipt.get("error")
                if error:
                    print(error, file=sys.stderr)
                    return 1
            elif args.stage in {"qc", "delivery"}:
                batch_worker.resume_task_qc(task, delivery_only=args.stage == "delivery")
            else:
                raise ValueError("EDIT_PLAN_REQUIRED")
        return 0
    queue_path = args.queue or Path(os.environ.get("JY_WORK_ROOT", str(ROOT / "work"))) / "batch_queue.json"
    work = (args.work_root or queue_path.parent).resolve()
    if not queue_path.is_file() and args.command != "resume":
        parser.error("queue file not found: " + str(queue_path))
    try:
        tasks = json.loads(queue_path.read_text(encoding="utf-8-sig")) if queue_path.is_file() else []
    except (OSError, ValueError) as exc:
        parser.error("queue file cannot be read: " + str(exc))
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks")
    if not isinstance(tasks, list):
        parser.error("queue must be a task list")
    if args.command == "resume":
        if Path(args.record_id).name != args.record_id or args.record_id in {".", ".."}:
            parser.error("record_id must be one directory name")
        selected = [task for task in tasks if str(task.get("record_id")) == args.record_id]
        tasks = selected or [_read(work / args.record_id / "task.json")]
        if not tasks[0] or len(tasks) != 1:
            parser.error("resume requires exactly one known record_id")
    result = dispatch(tasks, work=work, dry_run=args.dry_run,
                      resume_stage=getattr(args, "stage", None))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(any(row.get("rc", 0) != 0 or row.get("status") in {
        "ERROR", "BLOCKED", "PARTIAL", "UNCERTIFIED", "UNCERTIFIED_TIMEOUT"} for row in result))


if __name__ == "__main__":
    raise SystemExit(main())
