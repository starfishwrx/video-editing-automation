from __future__ import annotations

import pathlib
import re

def task_runtime_overrides(task: dict) -> dict:
    nested = task.get("manifest")
    if nested is None:
        nested = {}
    if not isinstance(nested, dict):
        raise ValueError("INVALID_TASK_MANIFEST")
    result = {}
    for key in ("draft_backend", "subtitle_font_path", "max_absorb_demo_speed", "sentence_visual_approvals"):
        value = task.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            value = nested.get(key)
        if value is not None and not (isinstance(value, str) and not value.strip()):
            result[key] = value
    return result


def task_shot_note_overrides(task: dict, *, remark_field: str, new_task: bool) -> dict:
    if not new_task:
        return {}
    nested = task.get("manifest") or {}
    if not isinstance(nested, dict):
        raise ValueError("INVALID_TASK_MANIFEST")
    value = None
    for container in (task, nested):
        for key in ("shot_notes", remark_field):
            if container.get(key):
                value = container[key]
                break
        if value is not None:
            break
    if value is None:
        return {}
    basis = task.get("shot_notes_index_basis") or nested.get("shot_notes_index_basis") or "original_sentence"
    if basis not in {"original_sentence", "split", "segment"}:
        raise ValueError("SHOT_NOTES_INDEX_BASIS_INVALID")
    return {"shot_notes": value, "shot_notes_index_basis": basis}


def task_product_fields(task: dict) -> dict:
    nested = task.get("manifest") or {}
    if not isinstance(nested, dict):
        raise ValueError("INVALID_TASK_MANIFEST")
    result = {}
    for key in ("product", "product_key", "product_id", "brand", "sku", "category",
                "product_name", "title", "task_title", "series"):
        value = task.get(key)
        if value is None or not str(value).strip():
            value = nested.get(key)
        if value is not None and str(value).strip():
            result[key] = str(value).strip()
    return result


def meeting_bgm_spec(value: object, *, base_dir: pathlib.Path | None = None) -> dict:
    import importlib.util
    path = pathlib.Path(__file__).resolve().parents[2] / "doubao-jianying-orchestrator/orchestrator/audio/bgm_request.py"
    spec = importlib.util.spec_from_file_location("_queue_bgm_request", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.normalize(value)
    if base_dir is not None and result.get("path"):
        target = pathlib.Path(str(result["path"])).expanduser()
        result["path"] = str((target if target.is_absolute() else base_dir / target).resolve())
    return result


def batch_result_contract(status: str, *, pipeline_version: str, run_id: str, failures: list[dict] | None = None,
                           error: str = "", parent_run_id: str | None = None,
                           task_id: str | None = None,
                           manifest_sha256: str | None = None,
                           runtime: dict | None = None,
                           task_log: str | None = None) -> dict:
    rows = failures or []
    text = " ".join(str(row) for row in rows) + " " + str(error)
    lower = text.lower()
    first = rows[0] if rows else {}
    failure_type = str(first.get("type") or "").lower()
    if first.get("preflight_only") is True and first.get("failure_code") == "ENVIRONMENT_PRECHECK_FAILED":
        failure_class, failure_code = "environment", "ENVIRONMENT_PRECHECK_FAILED"
    elif any(marker in lower for marker in ("material_duration_", "material_geometry_requires_reanalysis",
                                             "material_source_changed_during_preparation", "material_source_missing")):
        failure_class, failure_code = "environment", "MATERIAL_DURATION_UNAVAILABLE"
    elif any(marker in lower for marker in ("fixed_narration_", "selection_audio_changed",
            "selection_recovery_audio_changed", "selection_recovery_bgm_", "bgm_changed_during_", "bgm_source_audio_invalid",
            "material_source_list_", "file_changed_during_hash")):
        failure_class, failure_code = "environment", "FIXED_INPUT_INVALID_OR_CHANGED"
    elif "voice_selection_required" in lower:
        failure_class, failure_code = "environment", "VOICE_SELECTION_REQUIRED"
    elif "bgm_required" in lower:
        failure_class, failure_code = "environment", "BGM_REQUIRED"
    elif "sentence_plan_review_required" in lower:
        failure_class, failure_code = "semantic", "SENTENCE_PLAN_REVIEW_REQUIRED"
    elif any(marker in lower for marker in ("vision_call_failed", "vision_json_invalid", "ai_editor_call_failed")):
        failure_class, failure_code = "vision", "VISION_CALL_FAILED"
    elif any(marker in lower for marker in ("visual_match_blocked", "shot_match_blocked", "material gap", "visual-missing")):
        failure_class, failure_code = "semantic", "VISUAL_MATCH_BLOCKED"
    elif "audio_video_mismatch" in lower or "shot_timing" in lower:
        failure_class, failure_code = "timing", "AUDIO_VIDEO_MISMATCH"
    elif "invalid argument" in lower or "task_budget" in lower or "budget" in lower:
        failure_class, failure_code = "environment", "INVALID_ARGUMENT" if "invalid argument" in lower else "TASK_BUDGET_EXHAUSTED"
    elif "task_already_running" in lower or "task_lock" in lower:
        failure_class, failure_code = "environment", "TASK_ALREADY_RUNNING"
    elif failure_type in {"environment", "preflight"} or "environment_precheck" in lower:
        failure_class, failure_code = "environment", "ENVIRONMENT_PRECHECK_FAILED"
    elif any(marker in lower for marker in (
        "nas mount", "material_dir", "no video files", "script empty",
        "draft root", "pipeline version",
    )):
        failure_class, failure_code = "environment", "ENVIRONMENT_PRECHECK_FAILED"
    elif "qc" in lower or "draft" in lower:
        failure_class, failure_code = "draft", "DRAFT_INVALID"
    elif failure_type == "transient":
        failure_class, failure_code = "provider", "TRANSIENT_BUILD_FAILURE"
    elif rows or error:
        failure_class, failure_code = "unknown", "TASK_FAILED"
    else:
        failure_class, failure_code = None, None

    structured_class, structured_code = first.get("failure_class"), first.get("failure_code")
    if (structured_class in {"environment", "semantic", "timing", "draft", "vision", "provider"}
            and isinstance(structured_code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]+", structured_code)
            and (failure_class != "environment" or structured_class == "environment")):
        failure_class, failure_code = structured_class, structured_code

    retryable = bool(
        failure_class in {"vision", "provider"}
        and any(token in lower for token in (
            "timeout", "timed out", "429", "502", "503", "network",
            "connection reset", "temporarily unavailable",
            "deadline_exceeded", "request_timeout", "connect_timeout",
        ))
    )
    if (first.get("preflight_only") is True and first.get("retryable") is True
            and first.get("resume_stage") == "semantic_match"):
        retryable = True
    if first.get("retryable") is True and first.get("resume_stage") in {"draft_write", "delivery"}:
        retryable = True
    if (first.get("retryable") is True and first.get("resume_stage") == "qc"
            and first.get("failure_code") == "QC_OBSERVATION_UNVERIFIED"):
        retryable = True
    if any(row.get("stage_retry_exhausted") is True or row.get("retryable") is False for row in rows) or any(
            token in lower for token in ("unauthorized", "forbidden", "invalid api key", "insufficient balance", "http 401", "http 403")):
        retryable = False
    if status == "OK":
        terminal_state, next_action = "SUCCESS", "complete"
    elif status == "DEFERRED":
        terminal_state, next_action = "DEFERRED", "skip_task"
    elif status in {"PARTIAL", "PREVIEW_READY"}:
        terminal_state, next_action = "UNCERTIFIED", "manual_review"
    elif failure_class in {"environment", "semantic", "timing", "draft"}:
        terminal_state, next_action = "BLOCKED", "fix_environment" if failure_class == "environment" else "manual_review"
    else:
        terminal_state, next_action = "ERROR", "retry_stage" if retryable else "manual_review"
    return {
        "task_id": task_id,
        "run_id": run_id,
        "parent_run_id": parent_run_id,
        "pipeline_version": pipeline_version,
        "terminal_state": terminal_state,
        "failure_class": failure_class,
        "failure_code": failure_code,
        "retryable": retryable,
        "safe_to_continue": terminal_state == "SUCCESS",
        "next_action": next_action,
        "manifest_sha256": manifest_sha256,
        "runtime": runtime,
        "task_log": task_log,
        "resume_stage": first.get("resume_stage") if retryable else None,
    }


def select_queue_for_single_run(queue: list[dict], *,
                                record_id: str = "",
                                force_rebuild: bool = False,
                                resume_partial: bool = False) -> list[dict]:
    target = str(record_id or "").strip()
    if force_rebuild and not target:
        raise ValueError("force_rebuild requires an exact record_id")
    if target:
        matches = [task for task in queue
                   if str(task.get("record_id") or "").strip() == target]
        if len(matches) != 1:
            raise ValueError("expected exactly one queued task for record_id=%s; found %d"
                             % (target, len(matches)))
        selected = dict(matches[0])
        if force_rebuild:
            selected["force_rebuild"] = True
        if resume_partial:
            selected["force_rebuild"] = False
            selected["retry_deferred"] = True
            selected["retry_error"] = False
        return [selected]
    return [dict(queue[0])] if queue else []
