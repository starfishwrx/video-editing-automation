from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from tools import edit_plan, nas_portable
from tools.acceptance.delivery_gate import requested_mode
from tools.acceptance import catalog_draft
from tools.acceptance import evaluation as pe
from tools.acceptance.catalog_draft import (_absolute_file, _integer, is_catalog, spec, selected_inputs,
                                             windows_check, qc_status)


def _write_draft(task: dict, edl: dict, target: Path) -> None:
    scripts = str(Path(__file__).resolve().parents[2] / "jianying-editor" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from jy_wrapper import JyProject, draft

    ffprobe = os.environ.get("FFPROBE_BIN") or "ffprobe"
    with tempfile.TemporaryDirectory(prefix=".catalog-write-", dir=target.parent) as temporary:
        project = JyProject(target.name, width=_integer(edl, "width", positive=True),
                            height=_integer(edl, "height", positive=True), drafts_root=temporary, overwrite=False)
        project.script.fps = _integer(edl, "fps", positive=True)
        project.script.add_track(draft.TrackType.video, "Video")
        materials = {}
        for shot in edl["shots"]:
            original = _absolute_file(shot.get("source"), "SHOT_SOURCE")
            if original not in materials:
                path = catalog_draft.full_video_source(original, ffprobe)
                material = draft.VideoMaterial(str(path))
                material.duration = catalog_draft._media_probe(path, "video", ffprobe)
                materials[original] = material
            start = _integer(shot, "source_start_us")
            span = _integer(shot, "source_end_us", positive=True) - start
            if span <= 0:
                raise ValueError("CATALOG_VIDEO_GAP_OR_WINDOW_INVALID")
            position = draft.Timerange(_integer(shot, "start_us"), _integer(shot, "duration_us", positive=True))
            segment = draft.VideoSegment(materials[original], position,
                                         source_timerange=draft.Timerange(start, span), volume=0)
            project.script.add_segment(segment, "Video")
        for key, track in (("voice", "Narration"), ("music", "BGM")):
            row = edl[key]
            path = _absolute_file(row.get("file"), key.upper())
            material = draft.AudioMaterial(str(path))
            material.duration = catalog_draft._media_probe(path, "audio", ffprobe)
            length = _integer(row, "duration_us", positive=True)
            project.script.add_track(draft.TrackType.audio, track)
            segment = draft.AudioSegment(material, draft.Timerange(_integer(row, "start_us"), length),
                                         source_timerange=draft.Timerange(0, length), volume=float(row.get("volume", 1)))
            project.script.add_segment(segment, track)
        project.add_caption_cues([{"text": row["text"], "start_us": _integer(row, "start_us"),
                                   "end_us": row["start_us"] + _integer(row, "duration_us", positive=True)}
                                  for row in edl["subtitles"]], transform_x=0.0, transform_y=-0.55)
        project.save()
        folder = Path(temporary) / target.name
        catalog_draft.windows_check(task, folder)
        docs = nas_portable.documents(folder)
        nas_portable.set_registration(docs, target)
        for name, document in docs.items():
            nas_portable.write_json(folder / name, document)
        folder.rename(target)


def adopt(task: dict, task_dir: Path, draft_root: Path) -> Path:
    source, edl_path, timeline = spec(task)
    draft_root = draft_root.resolve()
    draft_root.mkdir(parents=True, exist_ok=True)
    if source is not None and source.parent == draft_root:
        windows_check(task, source)
        return source
    rid = str(task.get("record_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid):
        raise ValueError("CATALOG_RECORD_ID_UNSAFE")
    raw_name = source.name if source is not None else str(task.get("title") or edl_path.stem)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    if source is None:
        name = re.sub(r"\.{2,}", "_", " ".join(name.split()))[:64].rstrip(" .")
    if not name:
        raise ValueError("CATALOG_DRAFT_NAME_UNSAFE")
    task_key = pe.digest(task)
    target = draft_root / ("catalog-" + rid + "-" + task_key[:10] + "-" + name)
    state_file = task_dir / "catalog_adoptions" / (task_key + ".json")
    inputs = [source] if source is not None else selected_inputs(task)
    identity = pe.output_identity(inputs)
    intent = {"schema": "catalog-adoption-v1", "source": str(source or edl_path), "target": str(target),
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
        if source is None:
            _write_draft(task, timeline, target)
        else:
            from tools.draft_delivery import archive_shared_copy
            archive_shared_copy(source, target)
    if pe.output_identity(inputs) != identity:
        raise ValueError("CATALOG_ADOPTION_SOURCE_CHANGED")
    windows_check(task, target)
    if source is None:
        from orchestrator.quality.draft_safety import sync_root_meta
        info = pe.read(target / "draft_info.json")
        sync_root_meta(draft_root, target.name, duration_us=info["duration"], draft_id=info["id"])
    return target


def _undelivered(done: dict) -> bool:
    return (str(done.get("status") or "").upper() != "OK"
            and not done.get("distribution_receipts") and not done.get("nas_links")
            and not done.get("table_update_receipt")
            and str(done.get("distribution_status") or "").upper() not in {"SHIPPED_VERIFIED", "SHIPPED_PARTIAL"})


def _finished_schema_failure(directory: Path, pending: dict, done: dict) -> bool:
    """An interrupted activation remains exclusive. A recorded terminal QC exception can be archived."""
    try:
        rid = pending["run_id"]
        parent = done["parent_run_id"]
        if not all(re.fullmatch(r"[\w-]+", key) for key in (rid, parent)) or rid == parent:
            return False
        error = "QWEN_REQUEST_FAILED:SCHEMA_INVALID"
        failures = done.get("failures")
        if not (pending["status"] == "PENDING" and done["run_id"] == rid
                and done["status"] == "PARTIAL" and done["terminal_state"] == "UNCERTIFIED"
                and done["error"] == error and _undelivered(done)
                and failures == [{"phase": "catalog_intake", "type": "error", "message": error,
                                  "retryable": False, "resume_stage": None}]):
            return False
        active = pe.read(directory / "eval" / "active_contract.json")
        prior = pe.read(directory / "eval" / parent / "contract.json")
        pe.verify_contract(active)
        pe.verify_contract(prior)
        task = pe.read(directory / "task.json")
        return (active == pe.read(directory / "eval" / rid / "contract.json")
                and active["run_id"] == rid and prior["run_id"] == parent
                and pending["prior_contract_hash"] == prior["contract_hash"]
                and pending["task_sha256"] == active["task_sha256"] == done["manifest_sha256"] == pe.digest(task)
                and done["record_id"] == task["record_id"] == directory.name
                and all(pe.file_hash(Path(i["path"])) == i["sha256"] for i in active["inputs"])
                and any(pe.read(f) == done for f in (directory / "report").glob("catalog-run-" + rid + "-*/result.json")))
    except (KeyError, ValueError, TypeError, OSError):
        return False


def revision_allowed(task: dict, task_dir: Path, done: dict) -> bool:
    try:
        task = {key: value for key, value in task.items() if not key.startswith("_dispatch_")}
        if not is_catalog(task) or not _undelivered(done):
            return False
        pending_path = task_dir / "catalog_revision_pending.json"
        pending = pe.read(pending_path) if pending_path.is_file() else {}
        if pending.get("status") == "PENDING":
            if not _finished_schema_failure(task_dir, pending, done):
                return pending.get("task_sha256") == pe.digest(task)
        old = pe.read(task_dir / "task.json")
        active = pe.read(task_dir / "eval" / "active_contract.json")
        pe.verify_contract(active)
        if (pe.digest(old) != active.get("task_sha256") or not is_catalog(old)
                or old.get("category") != task.get("category")):
            return False
        old_spec, new_spec = old.get("catalog_draft"), task.get("catalog_draft")
        if not isinstance(old_spec, dict) or not isinstance(new_spec, dict):
            return False
        if edit_plan.planned(old) or edit_plan.planned(task):
            if not edit_plan.shot_revision(old, task):
                return False
            bound = {Path(item["path"]): item["sha256"] for item in active.get("inputs", [])}
            for cue in old_spec["plan"]:
                if "audio" in cue:
                    audio = _absolute_file(cue["audio"], "TTS")
                    if bound.get(audio) != pe.file_hash(audio):
                        return False
        keys = ("edl", "draft") if "draft" in old_spec and "draft" in new_spec else ("edl",)
        for key in keys:
            if not old_spec.get(key) or not new_spec.get(key) or Path(old_spec[key]).resolve() == Path(new_spec[key]).resolve():
                return False
        return ({k: v for k, v in old.items() if k != "catalog_draft"}
                == {k: v for k, v in task.items() if k != "catalog_draft"})
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _activate(task: dict, task_dir: Path, run_id: str, worker, previous: dict) -> dict:
    from orchestrator.runtime.file_safety import atomic_write_text
    active = task_dir / "eval" / "active_contract.json"
    pending_path = task_dir / "catalog_revision_pending.json"
    pending = pe.read(pending_path) if pending_path.is_file() else {}
    runtime_root = Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(worker.PIPE_ROOT)))
    terminal = _finished_schema_failure(task_dir, pending, previous) if pending.get("status") == "PENDING" else False
    if pending.get("status") == "PENDING" and not terminal:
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
        if terminal:
            pe.write_once(task_dir / "eval" / old["run_id"] / "catalog_prior_pending.json", pending)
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
    worker._save_frozen_task(task_dir, task, frozen)
    atomic_write_text(active, json.dumps(frozen, ensure_ascii=False, indent=2))
    return frozen


def process(task: dict, *, stage: str, worker) -> dict:
    from orchestrator.runtime.file_safety import atomic_write_text
    from tools.acceptance import lean_review
    if stage not in {"build", "qc", "delivery"}:
        raise ValueError("INVALID_REVIEW_STAGE")

    rid = str(task.get("record_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid):
        raise ValueError("CATALOG_RECORD_ID_UNSAFE")
    from tools.workflow import runtime_routes
    runtime_routes.guard_direct(Path(__file__).resolve().parents[2], task)
    mode = requested_mode(task)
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
    runtime["delivery_mode"] = mode
    runtime["content_qc"] = lean_review.NAME
    runtime["selection"] = "planned_cuts" if edit_plan.planned(task) else "explicit_edl"
    frozen_path = task_dir / "eval" / "active_contract.json"
    output = None
    reports = []
    prior_active = frozen_path.is_file()
    activated = False
    try:
        expected_run = os.environ.get("JY_DISPATCH_DELIVERY_RUN")
        if stage == "delivery" and (not expected_run or mode != "formal"
                or os.environ.get("CATALOG_BOT_STAGE") != "ship" or worker.SKIP_SHIP or
                previous.get("run_id") != expected_run
                or previous.get("terminal_state") != "QC_READY_FOR_DELIVERY"):
            return {"attempt_error": "CATALOG_DELIVERY_HANDOFF_CHANGED"}
        if stage in {"qc", "delivery"}:
            frozen = pe.read(frozen_path)
            if stage == "delivery" and expected_run and frozen.get("run_id") != expected_run:
                return {"attempt_error": "CATALOG_DELIVERY_HANDOFF_CHANGED"}
            pe.verify_contract(frozen)
            if (frozen.get("content_qc") != runtime["content_qc"]
                    or frozen.get("runtime") != pe.runtime_identity(Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(worker.PIPE_ROOT))))):
                return {**previous, "attempt_error": "CATALOG_FROZEN_RUNTIME_OR_REVIEWER_DRIFT"}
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
                if (active.get("runtime") != pe.runtime_identity(Path(os.environ.get("JY_EVAL_RUNTIME_ROOT", str(worker.PIPE_ROOT))))
                        or active.get("content_qc") != runtime["content_qc"]):
                    raise ValueError("CATALOG_FROZEN_RUNTIME_OR_REVIEWER_DRIFT")
                if active.get("task_sha256") != pe.digest(task) and not revision_allowed(task, task_dir, previous):
                    raise ValueError("CATALOG_REVISION_NOT_ALLOWED")
            if edit_plan.planned(task):
                edit_plan.compile_edl(task, worker.WORK)
            output = adopt(task, task_dir, worker.DRAFTS)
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
        if frozen.get("content_qc") != runtime["content_qc"]:
            raise ValueError("CATALOG_REVIEWER_DRIFT")
        checked = windows_check(task, output)
        report_dir = report_root / output.name
        report_dir.mkdir(parents=True, exist_ok=True)
        qc_file = report_dir / "lean_review.json"
        report = worker._read_json(qc_file)
        status = qc_status(report, draft=output, task=task, report_dir=report_dir) if report else "UNCERTIFIED"
        if stage != "delivery" and status not in {"PASS", "FAIL"}:
            if qc_file.is_file():
                # Preserve superseded reports including unparseable attempts and the original evidence.
                history = report_dir / ("previous-" + attempt_id + ".json")
                history.write_bytes(qc_file.read_bytes())
            report = lean_review.check(output, task, report_dir)
            atomic_write_text(qc_file, json.dumps(report, ensure_ascii=False, indent=2))
            status = qc_status(report, draft=output, task=task, report_dir=report_dir)
        reports = [{"draft": output.name, "status": status, "report": str(qc_file)}]
        if stage == "delivery" and (status != "PASS" or previous.get("qc_reports") != reports):
            return {**previous, "attempt_error": "LOCAL_PASS_REQUIRED"}
        qc_failures = ([{"phase": "qc", "type": "qc", "message": report.get("error") or "CATALOG_QC_" + status,
                        "failure_code": "QC_CONTENT_REJECTED" if status == "FAIL" else "QC_OBSERVATION_UNVERIFIED",
                        "failure_class": "semantic" if status == "FAIL" else "vision",
                        "retryable": status != "FAIL", "resume_stage": "qc" if status != "FAIL" else None}]
                       if status != "PASS" else [])
        receipt = worker._batch_result_contract(
            "PARTIAL" if status != "PASS" else "PREVIEW_READY", run_id=run_id,
            failures=qc_failures,
            parent_run_id=parent, task_id=str(task.get("task_id") or rid),
            manifest_sha256=worker._payload_sha256(task), runtime=runtime, task_log=str(report_root))
        if previous.get("run_id") and previous.get("run_id") != run_id:
            previous = {k: v for k, v in previous.items() if k not in {
                "eval_receipt", "distribution_receipts", "nas_links", "closed_loop_receipts",
                "table_update_receipt", "failure_notification", "error"}}
        payload = {**previous, **receipt}
        payload.update(record_id=rid, status="PARTIAL" if status != "PASS" else "PREVIEW_READY",
                       delivery_mode=mode, drafts=[output.name], local_only_drafts=[output.name],
                       qc_reports=reports, failures=qc_failures,
                       distribution_status=previous.get("distribution_status") or "PENDING_ACCEPTANCE",
                       catalog_windows_check=checked, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if status != "PASS":
            payload.update(failure_code=qc_failures[0]["failure_code"], resume_stage="qc" if status == "UNCERTIFIED" else None,
                           terminal_state="QC_UNCERTIFIED" if status == "UNCERTIFIED" else "QC_REJECTED")
        else:
            payload.pop("failure_code", None)
        if mode == "preview":
            payload.update(distribution_status="LOCAL_ONLY", resume_stage="qc" if status == "UNCERTIFIED" else None)
            if status == "PASS":
                payload["terminal_state"] = "PREVIEW_LOCAL_ONLY"
        elif status == "PASS":
            payload.update(resume_stage="delivery", terminal_state="QC_READY_FOR_DELIVERY")
        atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        pending_path = task_dir / "catalog_revision_pending.json"
        pending = worker._read_json(pending_path)
        if pending.get("status") == "PENDING" and pending.get("run_id") == run_id:
            atomic_write_text(pending_path, json.dumps(dict(pending, status="COMPLETED"), ensure_ascii=False, indent=2))
        if stage == "delivery" and mode == "formal" and status == "PASS" and not worker.SKIP_SHIP:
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
                payload.update(status="PARTIAL", failures=[failure], resume_stage="delivery",
                               terminal_state="QC_READY_FOR_DELIVERY")
            atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        result_dir = report_root / ("catalog-run-" + run_id + "-" + attempt_id)
        result_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(result_dir / "result.json", json.dumps(payload, ensure_ascii=False, indent=2))
        atomic_write_text(result_dir / "events.jsonl", json.dumps({"event": "task_finished", "run_id": run_id,
            "status": payload.get("status"), "ts": time.time()}, ensure_ascii=False) + "\n")
        return payload
    except Exception as exc:
        transient = (isinstance(exc, (subprocess.TimeoutExpired, TimeoutError, BlockingIOError))
                     or getattr(exc, "winerror", None) in {32, 33})
        resume = "draft_write" if not frozen_path.is_file() else ("delivery" if stage == "delivery" else "qc")
        failure = {"phase": "catalog_intake", "type": "error", "message": str(exc), "retryable": transient,
                   "resume_stage": resume if transient else None}
        if transient and resume == "qc":
            failure["failure_code"] = "QC_OBSERVATION_UNVERIFIED"
        retained = [output.name] if output and output.is_dir() else previous.get("drafts") or []
        state = "PARTIAL" if retained else "ERROR"
        receipt = worker._batch_result_contract(state, run_id=run_id,
            failures=[failure], error=str(exc), parent_run_id=parent,
            task_id=str(task.get("task_id") or rid), manifest_sha256=worker._payload_sha256(task),
            runtime=runtime, task_log=str(report_root))
        payload = dict(previous, **receipt, record_id=rid, status=state,
                       delivery_mode=mode, drafts=retained, local_only_drafts=retained,
                       qc_reports=reports, failures=[failure], error=str(exc),
                       finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if not (stage == "build" and prior_active and not activated):
            atomic_write_text(task_dir / "done.json", json.dumps(payload, ensure_ascii=False, indent=2))
        result_dir = report_root / ("catalog-run-" + run_id + "-" + attempt_id)
        result_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(result_dir / "result.json", json.dumps(payload, ensure_ascii=False, indent=2))
        atomic_write_text(result_dir / "events.jsonl", json.dumps({"event": "task_finished", "run_id": run_id,
            "status": payload["status"], "ts": time.time()}, ensure_ascii=False) + "\n")
        if stage == "build" and prior_active and not activated:
            return {**previous, "attempt_error": str(exc)}
        return payload
    finally:
        worker._release_record_lock(lock, lock_id)
