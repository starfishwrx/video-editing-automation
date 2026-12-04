"""Single host batch supervisor; product preparation never occupies build workers.

Run with ``python -m tools.batch_dispatch run --queue work/batch_queue.json``.
All subprocesses inherit the same immutable policy file and account slot path.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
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
from tools.queueing.contracts import meeting_bgm_spec, task_product_fields, task_runtime_overrides


def _string_seconds(value) -> str:
    """Format seconds for env vars: integer seconds as '360', otherwise keep float string."""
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


def product_key(task: dict) -> str:
    # Even explicit SKU identities include their source location: two different
    # material inventories may not silently borrow the other's observations.
    manifest = task.get("manifest") if isinstance(task.get("manifest"), dict) else {}
    sources = task.get("material_sources") or manifest.get("material_sources") or []
    if not isinstance(sources, list):
        sources = []  # The task preflight will report the invalid inventory.
    try:
        fields = task_product_fields(task)
    except ValueError:
        fields = {}  # The task preflight will report the invalid manifest.
    identity = {key: fields.get(key) for key in ("product", "product_key", "product_id", "brand", "sku", "category")}
    from orchestrator import ai_editor_contract, rulepack
    mode = ai_editor_contract.selection_mode(task_runtime_overrides(task))
    identity["selection_mode"] = mode
    if mode != "ai_editor" and not rulepack.normalize_category(identity.get("category")):
        # Group by the inferred category and its textual basis. The source
        # inventory/directory is already part of the product key below.
        identity["category_inference"] = rulepack.detect_category({**fields,
            "full_script": str(task.get("script") or ""),
            "draft_name": str(task.get("title") or task.get("record_id") or "")})
    catalog_file = task.get("material_catalog_file") or manifest.get("material_catalog_file")
    if catalog_file:
        identity["material_catalog_file"] = str(Path(catalog_file).expanduser().resolve()).casefold()
    identity["material_dir"] = str(Path(str(task.get("material_dir") or ".")).resolve()).casefold()
    # The first source can determine the category; order also changes stable
    # candidate numbering, so reversed inventories cannot share preparation.
    identity["sources"] = [str(Path(str(path)).resolve()).casefold() for path in sources]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]


def formal_delivery_count(receipt: dict, task: dict | None = None) -> int:
    """Count verified *draft* deliveries, not exported MP4s (legacy API name)."""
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
    done = _read(work / task["record_id"] / "done.json")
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


def _resumes_frozen_build(task: dict, work: Path) -> bool:
    """These workers consume their bound match/analysis, including on failure."""
    from tools.workflow import selection_recovery
    if task.get("force_rebuild"):
        return False
    rid = task["record_id"]
    base = str(task.get("title") or rid).strip() or rid
    report_root = work / rid / "report"
    if Path(base).name != base or base in {".", ".."}:
        return False
    import batch_worker
    count = max(1, int(task.get("count") or 1))
    previous = _read(work / rid / "done.json")
    kept = previous.get("drafts") or []
    for index in range(1, count + 1):
        if index <= len(kept) and (batch_worker.DRAFTS / kept[index - 1]).is_dir():
            if not batch_worker.prior_draft_requires_recheck(work / rid, index, base, previous):
                continue
        report = report_root / (base if index == 1 else f"report_{index}")
        if not (selection_recovery.draft_pending(report) or selection_recovery.pending(report)):
            return False
    return True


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
    env.pop("JY_STAGE_DEADLINE_TS", None)
    env.pop("JY_STAGE_DEADLINE_EPOCH", None)
    env["JY_TASK_DEADLINE_TS"] = env["JY_TASK_DEADLINE_EPOCH"]
    return env


def _voice_error(task: dict) -> str | None:
    """Validate the worker's normalized voice/tempo before paid analysis."""
    from orchestrator.audio import library_resources
    from orchestrator.task_inputs import normalize_meeting_task
    from orchestrator.voice_catalog import resolve_voice
    from orchestrator.voice_request import select_voice_tempo
    try:
        task = normalize_meeting_task(task)
        if str(task.get("voice_tempo_status") or "").lower() == "invalid":
            return "VOICE_TEMPO_INVALID: refusing category-default fallback"
        # Match batch_worker's string contract, including voice_original fallback.
        # Empty/default voices keep the existing automatic/default choice later.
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
    """Check the actual task's writer and configuration before material AI."""
    from orchestrator.application.cli import _production_environment_report
    from orchestrator.runtime.platform_env import environment_report
    from orchestrator.runtime.task_log import runtime_facts
    from orchestrator.task_inputs import fixed_narration_segments, validate_explicit_audio
    from tools.acceptance.delivery_gate import requested_mode

    manifest = task_runtime_overrides(task)
    manifest["delivery_mode"] = requested_mode(task)
    manifest["bgm"] = task.get("bgm")
    facts = runtime_facts(manifest)
    error = facts.get("selection_configuration_error") or facts.get("vision_configuration_error")
    if error:
        return {"ready": False, "reason": error, "runtime": facts}
    if environment_cache is None:
        base = environment_report(refresh=True)
    else:
        if "base" not in environment_cache:
            environment_cache["base"] = environment_report(refresh=True)
        base = environment_cache["base"]
    check = manifest if check_narration else {k: v for k, v in manifest.items() if k != "material_catalog_file"}
    report = _production_environment_report(base, check, require_vision=True)
    selected_media = (report.get("draft_backend_check") or {}).get("media_tools") or base
    for name in ("ffmpeg", "ffprobe"):
        facts[name] = selected_media.get(name)
    if report.get("ready") and check_narration:
        try:
            if "catalog_draft" in task:
                from tools.workflow import catalog_intake
                catalog_intake.selected_inputs(task)
                return {"ready": True, "reason": None, "runtime": facts}
            segments = fixed_narration_segments(task)
            if segments:
                validate_explicit_audio(segments, ROOT, ffprobe=str(facts.get("ffprobe") or "ffprobe"))
            nested = task.get("manifest") if isinstance(task.get("manifest"), dict) else {}
            if "material_sources" in task or "material_sources" in nested:
                import batch_worker
                batch_worker.task_video_files(task)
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


def prepare_product(task: dict, product_dir: Path, env: dict) -> str:
    """Validate hot caches or prepare a cold product through the canonical CLI."""
    import batch_worker
    from orchestrator.vision import window_catalog
    overrides = task_runtime_overrides(task)
    if overrides.get("material_catalog_file"):
        path = Path(overrides["material_catalog_file"]).expanduser().resolve()
        window_catalog.validate(_read(path))
        return str(path)
    sources = batch_worker.task_video_files(task)
    if not sources:
        raise ValueError("MATERIAL_PREP_NO_SOURCES")
    manifest = dict(task.get("manifest") or {})
    manifest.update(task_runtime_overrides(task))
    manifest.update(material_sources=sources, full_script=str(task.get("script") or "").strip(),
                    draft_name=str(task.get("title") or task.get("record_id") or "").strip(),
                    **task_product_fields(task))
    from orchestrator import ai_editor_contract
    from orchestrator.vision import material_catalog
    mode = ai_editor_contract.selection_mode(manifest)
    if mode == "ai_editor":
        manifest = {**material_catalog.inputs(manifest), "selection_mode": mode}
    product_dir.mkdir(parents=True, exist_ok=True)
    path = product_dir / "manifest.json"
    atomic_write_text(path, json.dumps(manifest, ensure_ascii=False, indent=2))
    proc = subprocess.run([sys.executable, "-m", "orchestrator.cli", "analyze-shots",
        "--input", str(path), "--report-dir", str(product_dir)], cwd=str(SKILL),
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=max(1, float(env["JY_TASK_DEADLINE_EPOCH"]) - time.time()) + 30)
    if mode == "ai_editor" and (product_dir / window_catalog.FILENAME).is_file():
        output = product_dir / window_catalog.FILENAME
        table = _read(output)
        try:
            window_catalog.validate(table)
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("MATERIAL_PREP_INCOMPLETE: " + str(exc) + " " + str(table.get("pending_items", [])[:3])) from exc
        if proc.returncode:
            raise RuntimeError("MATERIAL_PREP_INCOMPLETE: ingest command failed")
        return str(output)
    output = product_dir / "shot_candidates.json"
    payload = _read(output)
    if mode == "ai_editor" or proc.returncode or not payload.get("material_cache", {}).get("ready"):
        from tools.queueing.contracts import is_reusable_analysis_row
        from orchestrator.vision.vision_analyzer import logged_pool_exclusions
        excluded = logged_pool_exclusions(payload)
        problems = [{k: row[k] for k in ("type", "shot_id", "message") if k in row}
                    for row in [*(payload.get("issues") or []), *(payload.get("pending_items") or []),
                                *((payload.get("text_pass") or {}).get("errors") or [])]
                    if isinstance(row, dict) and row.get("shot_id") not in excluded]
        problems.extend({"type": "shot_not_ready", "shot_id": row.get("shot_id"),
                         "message": str(row.get("analysis_error") or "no validated observation")[:300]}
                        for row in payload.get("shots") or [] if isinstance(row, dict)
                        and str(row.get("shot_id")) not in excluded and not is_reusable_analysis_row(row))
        # The previous stdout tail contained the end of a huge source inventory,
        # hiding the actual bad source/answer from every dependent task.
        summary = {"analysis_file": str(output), "returncode": proc.returncode,
                   "problem_count": len(problems), "problems": problems[:8]}
        raise RuntimeError("MATERIAL_PREP_INCOMPLETE: " + json.dumps(summary, ensure_ascii=False))
    return str(output)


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
    # A proposed catalog revision must not overwrite the currently frozen task.
    path = task_dir / ("catalog_candidate.json" if "catalog_draft" in task and stage == "build" else "task.json")
    prior_deliveries = formal_delivery_count(_read(task_dir / "done.json"), task)
    if stage in {"qc", "delivery"}:
        if not path.is_file():
            raise ValueError("TASK_SNAPSHOT_REQUIRED_FOR_RESUME")
        # QC resumes the frozen run. Replacing its normalized task snapshot
        # with a fresh queue row would invalidate the hash-bound review input.
        if str(_read(path).get("record_id") or "") != str(task["record_id"]):
            raise ValueError("TASK_SNAPSHOT_RECORD_MISMATCH")
    else:
        atomic_write_text(path, json.dumps(task, ensure_ascii=False, indent=2))
    env = dict(env, JY_WORK_ROOT=str(work))
    proc = subprocess.run([sys.executable, "-m", "tools.batch_dispatch", "_worker",
        "--task-file", str(path), "--stage", stage], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=max(1, float(env["JY_TASK_DEADLINE_EPOCH"]) - time.time()) + 30)
    atomic_write_text(task_dir / "dispatch_worker.log", (proc.stdout or "") + "\n" + (proc.stderr or ""))
    receipt = _read(task_dir / "done.json")
    deliveries = max(0, formal_delivery_count(receipt, task) - prior_deliveries) if proc.returncode == 0 else 0
    preflight_only = (receipt.get("status") == "ERROR" and any(
        isinstance(row, dict) and row.get("preflight_only") is True for row in receipt.get("failures") or []))
    return {"record_id": task["record_id"], "stage": stage, "rc": proc.returncode,
            "formal_deliveries": deliveries, "verified_draft_deliveries": deliveries,
            "delivery_metric": "verified_draft_deliveries", "final_mp4_deliveries": None,
            "preflight_only": preflight_only, "retryable": receipt.get("retryable"),
            "resume_stage": receipt.get("resume_stage"),
            "status": receipt.get("status", "ERROR" if proc.returncode else "UNCERTIFIED")}


def submit(tasks: list[dict], *, work: Path, policy: RuntimePolicy,
           resume_stage: str | None = None) -> Path:
    """Preserve a legacy submission for manual recovery; do not auto-execute it."""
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
             preparer: Callable = prepare_product, runner: Callable = run_task,
             dry_run: bool = False, resume_stage: str | None = None,
             on_task_start: Callable | None = None) -> list[dict]:
    from tools import first_pass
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
            results.extend(dispatch(group, work=destination, policy=policy, preparer=preparer, runner=runner,
                                    dry_run=dry_run, resume_stage=resume_stage if destination == work else None,
                                    on_task_start=on_task_start))
        return results
    policy = policy or load_policy()
    started_at = time.time()
    started_clock = time.monotonic()
    unique, seen = [], set()
    for task in tasks:
        task = dict(task)
        rid = str(task.get("record_id") or "").strip()
        if not rid or Path(rid).name != rid or rid in {".", ".."}:
            raise ValueError("record_id must be one directory name")
        if rid not in seen:
            seen.add(rid)
            task["record_id"] = rid
            task["_dispatch_admitted_clock"] = started_clock
            task["_dispatch_wait_origin"] = "supervisor_admission"
            unique.append(task)
    def is_catalog_revision(task):
        if resume_stage or "catalog_draft" not in task:
            return False
        from tools.workflow.catalog_intake import revision_allowed
        task_dir = work / task["record_id"]
        return revision_allowed(task, task_dir, _read(task_dir / "done.json"))

    pending = [(task, "build" if task.get("force_rebuild") or is_catalog_revision(task)
                else resume_stage if resume_stage in {"qc", "delivery"} else
                "qc" if not resume_stage and _qc_pending(task, work) else "build") for task in unique]
    pending.sort(key=lambda job: 0 if job[1] == "qc" else 1)  # stable FIFO
    if dry_run:
        return [{"record_id": task["record_id"], "stage": "material" if resume_stage == "material" else stage,
                 "product_key": product_key(task)} for task, stage in pending]
    work.mkdir(parents=True, exist_ok=True)
    policy_file = work / "batch_dispatch_policy.json"
    # One supervisor covers all queues on this account/host, not merely this
    # queue file. A second entry fails rather than creating another 4 workers.
    with _supervisor(policy) as owner:
        if not owner:
            # A fire-and-forget handoff cannot update the submitting scheduler's
            # attempt state after a later preflight failure. Refuse it here so
            # the same normal entry can retry safely after the current run.
            return [{"record_id": task["record_id"], "status": "BLOCKED", "stage": "preflight",
                     "error": "DISPATCH_SUPERVISOR_BUSY_RETRY", "retryable": True, "formal_deliveries": 0}
                    for task in unique]
        atomic_write_text(policy_file, json.dumps(policy.to_dict(), indent=2))
        progress = work / "batch_dispatch_progress.jsonl"
        atomic_write_text(progress, "")
        results, ready, preparing, failed = [], {}, set(), {}
        preflight_results, preflight_environment = {}, {}
        product_keys = {task["record_id"]: product_key(task) for task, _ in pending}
        frozen_builds = set()
        material_ready_clock = {}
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

        def timed_runner(task, stage, env, task_work, ready_clock):
            before = time.monotonic()
            admitted = task["_dispatch_admitted_clock"]
            try:
                outcome = runner(task, stage, env, task_work)
            except Exception as exc:
                outcome = {"record_id": task["record_id"], "status": "ERROR",
                           "error": str(exc), "formal_deliveries": 0, "rc": 1}
            # Queue wait includes material wait; these two components partition
            # it rather than representing additional elapsed wall-clock time.
            material_wait = max(0.0, min(before, ready_clock) - admitted) if stage not in {"qc", "delivery"} else 0.0
            queue_wait = max(0.0, before - admitted)
            return dict(outcome, stage=stage, elapsed_s=time.monotonic() - before,
                        queue_wait_s=queue_wait, material_wait_s=material_wait,
                        worker_queue_wait_s=max(0.0, queue_wait - material_wait),
                        queue_wait_origin=task["_dispatch_wait_origin"])

        def timed_preparer(task, directory, env):
            before = time.monotonic()
            try:
                output, error = preparer(task, directory, env), None
            except Exception as exc:
                output, error = None, str(exc)
            return output, time.monotonic() - before, error

        def record(row):
            # Legacy field is retained, but it never means a rendered MP4.
            row.setdefault("verified_draft_deliveries", row.get("formal_deliveries", 0))
            row["delivery_metric"] = "verified_draft_deliveries"
            row["final_mp4_deliveries"] = None
            checked = preflight_results.get(row.get("record_id"))
            if checked:
                row.setdefault("runtime", checked.get("runtime"))
            results.append(row)
            with progress.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(row, at=time.time()), ensure_ascii=False) + "\n")

        with ThreadPoolExecutor(max_workers=policy.prep_workers) as prep_pool, \
                ThreadPoolExecutor(max_workers=policy.task_workers) as task_pool:
            futures = {}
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
                    # Submission writes and shutdown share this short lock.
                    # No submission can land between the final scan and lease
                    # release: a late submitter takes over ownership itself.
                    with file_lock(Path(policy.slot_dir) / "batch_dispatch_lifecycle"):
                        if any(path not in submitted_files for path in
                               (Path(policy.slot_dir) / "batch_submissions").glob("*.json")):
                            continue
                        owner.close()
                    break
                for task, stage in list(pending):
                    key = product_keys[task["record_id"]]
                    task_work = Path(task.get("_dispatch_work_root") or work)
                    requested_stage = task.get("_dispatch_resume_stage") or resume_stage
                    if not requested_stage:
                        previous = _read(task_work / task["record_id"] / "done.json")
                        if not task.get("force_rebuild") and formal_delivery_count(previous, task) >= max(1, int(task.get("count") or 1)):
                            pending.remove((task, stage))
                            record({"record_id": task["record_id"], "status": "ALREADY_DELIVERED",
                                    "stage": "complete", "formal_deliveries": 0})
                            continue
                    if (stage not in {"qc", "delivery"} and task["record_id"] not in preflight_results
                            and "catalog_draft" not in task):
                        voice_error = _voice_error(task)
                        audio_error = voice_error or _bgm_error(task)
                        if audio_error:
                            pending.remove((task, stage))
                            record({"record_id": task["record_id"], "stage": "voice" if voice_error else "bgm",
                                    "status": "BLOCKED", "error": audio_error, "formal_deliveries": 0})
                            continue
                    rid = task["record_id"]
                    if rid not in preflight_results:
                        # QC resumes the persisted task, not the current queue
                        # row; check the same settings the worker will read.
                        frozen = _read(task_work / rid / "task.json") if stage in {"qc", "delivery"} else {}
                        actual_task = frozen if frozen.get("record_id") == rid else task
                        try:
                            preflight_results[rid] = _production_preflight(
                                actual_task, environment_cache=preflight_environment,
                                check_narration=stage not in {"qc", "delivery"})
                        except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
                            preflight_results[rid] = {"ready": False, "reason": str(exc)}
                        if (stage == "build" and requested_stage != "material"
                                and _resumes_frozen_build(task, task_work)):
                            frozen_builds.add(rid)
                        for warning in (preflight_results[rid].get("runtime") or {}).get("configuration_warnings", []):
                            print("WARNING: " + warning, file=sys.stderr)
                    checked = preflight_results[rid]
                    if not checked.get("ready"):
                        pending.remove((task, stage))
                        record({"record_id": rid, "stage": "preflight", "status": "BLOCKED",
                                "error": "ENVIRONMENT_PRECHECK_FAILED: " + str(checked.get("reason") or "NOT_READY"),
                                "retryable": True, "formal_deliveries": 0})
                        continue
                    if stage in {"qc", "delivery"} or rid in frozen_builds or "catalog_draft" in task:
                        if sum(kind == "task" for kind, *_ in futures.values()) >= policy.task_workers:
                            continue
                    elif key in failed:
                        pending.remove((task, stage))
                        record({"record_id": task["record_id"], "stage": "material",
                                "status": "BLOCKED", "error": failed[key], "formal_deliveries": 0})
                        continue
                    elif key not in ready:
                        if key not in preparing and len(preparing) < policy.prep_workers:
                            preparing.add(key)
                            env = _child_env(policy_file, policy)
                            if on_task_start:
                                on_task_start(task, stage, phase="material")
                            future = prep_pool.submit(timed_preparer, task, work / "products" / key, env)
                            futures[future] = ("prep", key, task)
                        continue
                    elif requested_stage == "material":
                        pending.remove((task, stage))
                        record({"record_id": task["record_id"], "stage": "material",
                                "status": "READY", "analysis_file": ready[key], "formal_deliveries": 0})
                        continue
                    elif sum(kind == "task" for kind, *_ in futures.values()) >= policy.task_workers:
                        continue
                    env = _child_env(policy_file, policy, task)
                    if key in ready and rid not in frozen_builds:
                        env["JY_SHARED_ANALYSIS_FILE"] = ready[key]
                    # Persist admission only after preflight and a worker slot,
                    # immediately before dispatching this specific task.
                    if on_task_start:
                        on_task_start(task, stage)
                    future = task_pool.submit(timed_runner, task, stage, env, task_work,
                                              material_ready_clock.get(key, task["_dispatch_admitted_clock"]))
                    futures[future] = ("task", key, task)
                    pending.remove((task, stage))
                if not futures:
                    continue
                poll_interval = float(os.environ.get("JY_DISPATCH_POLL_INTERVAL_S", "1.0"))
                completed, _ = wait(futures, timeout=max(0.01, poll_interval), return_when=FIRST_COMPLETED)
                if not completed:
                    # Timed out with no task completed; continue the loop to absorb new submissions
                    # and to fill any freed worker slots.
                    continue
                for future in completed:
                    kind, key, task = futures.pop(future)
                    try:
                        outcome = future.result()
                        if kind == "prep":
                            output, elapsed, error = outcome
                            preparing.remove(key)
                            if error is not None:
                                failed[key] = error or "MATERIAL_PREPARATION_FAILED"
                            else:
                                ready[key] = str(output)
                                material_ready_clock[key] = time.monotonic()
                            record({"record_id": task["record_id"], "stage": "material",
                                    "status": "ERROR" if error is not None else "READY",
                                    "elapsed_s": elapsed, "timing_scope": "product_preparation",
                                    "error": error, "analysis_file": str(output) if output else None,
                                    "retryable": error is not None, "formal_deliveries": 0})
                        else:
                            record(outcome)
                    except Exception as exc:
                        if kind == "prep":
                            preparing.discard(key)
                            failed[key] = str(exc) or "MATERIAL_PREPARATION_FAILED"
                        else:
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
            sub.add_argument("--stage", choices=("qc", "build", "material"), required=True)
    worker = subs.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("--task-file", type=Path, required=True)
    worker.add_argument("--stage", choices=("qc", "delivery", "build"), required=True)
    args = parser.parse_args(argv)
    if args.command == "_worker":
        import batch_worker
        task = _read(args.task_file)
        policy = load_policy()
        with slot("production_task", policy.task_workers, slot_dir=Path(policy.slot_dir), timeout=0) as admission:
            if not admission.acquired:
                raise RuntimeError("DISPATCH_TASK_CAPACITY_EXCEEDED")
            if "catalog_draft" in task:
                from tools.workflow import catalog_intake
                catalog_intake.process(task, stage=args.stage, worker=batch_worker)
            elif args.stage in {"qc", "delivery"}:
                batch_worker.resume_task_qc(task, delivery_only=args.stage == "delivery")
            else:
                task.update(retry_deferred=True, retry_error=True)
                batch_worker.process_task(task, retry_partial=True, retry_error=True, admitted=True)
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
