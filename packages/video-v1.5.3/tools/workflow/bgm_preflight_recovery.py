"""Admit an explicitly authorized music correction after a BGM-only preflight.

This is deliberately narrower than a general task reset. The prior run must
have stopped before material preparation, and the original scheduling ledger,
task and receipts remain available for audit.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _task_key(task: dict) -> str:
    data = json.dumps(task, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def is_bgm_only_preflight_edit(task: dict, original: dict, deferred: dict, *, has_request: bool = False) -> bool:
    """Keep this correction on its original ledger until admission is checked."""
    if ((deferred.get("terminal_state") != "DEFERRED" and not has_request)
            or not original.get("bgm") or original.get("parent_run_id")
            or task.get("bgm") == original.get("bgm")):
        return False
    comparable = dict(task)
    comparable.pop("parent_run_id", None)
    comparable["bgm"] = original["bgm"]
    return comparable == original


def authorized_amendment(task: dict, work: Path, prior: dict) -> dict | None:
    """Return audit metadata only for the exact approved, BGM-only correction."""
    try:
        rid = task["record_id"]
        if not isinstance(rid, str) or os.environ.get("JY_OPERATOR_BGM_AUTO_RECORD", "").strip() != rid:
            return None
        directory = work / rid
        request_path = directory / "bgm_preflight_recovery_request.json"
        request = _read(request_path)
        original_path, deferred_path = directory / "task.json", directory / "done.json"
        original, deferred = _read(original_path), _read(deferred_path)
        if request.get("schema") != "bgm_preflight_recovery_v1" or request.get("record_id") != rid:
            return None
        if request.get("authorization") != "operator_approved_auto_bgm":
            return None
        if request.get("original_task_sha256") != _hash(original_path) or request.get("deferred_receipt_sha256") != _hash(deferred_path):
            return None
        original_contract_path = directory / "eval" / "active_contract.json"
        revised_contract_path = directory / "bgm_preflight_recovery_contract.json"
        if (request.get("original_contract_sha256") != _hash(original_contract_path)
                or request.get("revised_contract_sha256") != _hash(revised_contract_path)):
            return None
        from tools.acceptance import evaluation
        original_contract, revised_contract = _read(original_contract_path), _read(revised_contract_path)
        evaluation.verify_contract(original_contract)
        evaluation.verify_contract(revised_contract)
        if (original_contract.get("mode") != "enforce" or revised_contract.get("mode") != "enforce"
                or original_contract.get("task_sha256") != evaluation.digest(original)
                or revised_contract.get("task_sha256") != evaluation.digest(task)
                or not original_contract.get("inputs")
                or original_contract.get("inputs") != revised_contract.get("inputs")):
            return None
        if (not prior or any(int(prior.get(key, 0)) != 0 for key in
                             ("build_attempts", "qc_attempts", "delivery_attempts"))
                or prior.get("input_key") != _task_key(original)):
            return None
        if deferred.get("manifest_sha256") != prior["input_key"]:
            return None
        if deferred.get("terminal_state") != "DEFERRED" or deferred.get("deferred_reason") != "operator_skip_current":
            return None
        if not str(deferred.get("error") or "").startswith("BGM_REQUIRED_NO_MATCHING_TRACK:"):
            return None
        if any(deferred.get(key) for key in ("drafts", "nas_links", "qc_reports", "distribution_receipts")):
            return None
        if original.get("record_id") != rid or not isinstance(original.get("bgm"), str) or not original["bgm"].strip():
            return None
        if original.get("parent_run_id") or any(original.get(key) for key in ("force_rebuild", "retry_error", "retry_deferred")):
            return None
        expected = dict(original, bgm=None, parent_run_id=deferred.get("run_id"))
        if not deferred.get("run_id") or task != expected or request.get("revised_input_key") != _task_key(task):
            return None
        parent = deferred.get("parent_run_id")
        if not isinstance(parent, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", parent):
            return None
        summary_path = work / "pipeline_runs" / (parent + ".json")
        if request.get("parent_summary_sha256") != _hash(summary_path):
            return None
        summary = _read(summary_path)
        outcomes = summary.get("dispatch_results")
        if summary.get("run_id") != parent or summary.get("status") != "ERROR" or not isinstance(outcomes, list) or len(outcomes) != 1:
            return None
        outcome = outcomes[0]
        if not isinstance(outcome, dict) or outcome.get("record_id") != rid or outcome.get("stage") != "bgm" or outcome.get("status") != "BLOCKED" or outcome.get("error") != "BGM_REQUIRED_NO_MATCHING_TRACK":
            return None
        return {"request_sha256": _hash(request_path), "prior_run_id": deferred["run_id"],
                "previous_input_key": prior["input_key"], "new_input_key": _task_key(task)}
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
