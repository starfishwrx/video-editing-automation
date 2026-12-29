from __future__ import annotations

from pathlib import Path
import os

from . import evaluation as pe


def supported_task(task: dict) -> bool:
    return (isinstance(task, dict) and isinstance(task.get("catalog_draft"), dict)
            and task.get("category") in {"zhipin", "weipin"})


def requested_mode(task: dict) -> str:
    mode = str(task.get("delivery_mode") or "preview").strip().lower()
    if mode not in {"formal", "preview"}:
        raise ValueError("INVALID_DELIVERY_MODE:" + mode)
    return mode


def preview_requested(task: dict, done: dict) -> bool:
    return requested_mode(task) != "formal" or any(
        "delivery_mode" in row and requested_mode(row) != "formal" for row in (done,))


def mode_issues(task: dict, done: dict) -> list[str]:
    try:
        return ["PREVIEW_NOT_FORMAL"] if preview_requested(task, done) else []
    except ValueError:
        return ["INVALID_DELIVERY_MODE"]


def qc_statuses(task_dir: Path, done: dict, draft_root: Path, *, task=None) -> list[str]:
    drafts = done.get("drafts")
    refs = done.get("qc_reports")
    if (not isinstance(drafts, list) or not drafts or not isinstance(refs, list)
            or len(refs) != len(drafts) or len(set(map(str, drafts))) != len(drafts)):
        return ["UNCERTIFIED"]
    try:
        scope = task if task is not None else pe.read(task_dir / "task.json")
        if not supported_task(scope):
            raise ValueError("UNSUPPORTED_REVIEW_SCOPE")
        frozen = pe.read(task_dir / "eval" / "active_contract.json")
        pe.verify_contract(frozen)
        if (frozen.get("task_sha256") != pe.digest(scope)
                or frozen.get("content_qc") != "lean_review"
                or frozen.get("run_id") != done.get("run_id")
                or frozen.get("task_id") != (scope.get("task_id") or scope.get("record_id"))
                or done.get("record_id") != scope.get("record_id")):
            raise ValueError("REVIEW_BINDING_CHANGED")
        from tools.acceptance import catalog_draft
        report_root = (task_dir / "report").resolve()
        statuses = []
        for name, ref in zip(drafts, refs):
            if (not isinstance(name, str) or not name.strip() or name in {".", ".."}
                    or Path(name).name != name or "/" in name or "\\" in name
                    or not isinstance(ref, dict) or ref.get("draft") != name
                    or not isinstance(ref.get("report"), str)):
                raise ValueError("REVIEW_REFERENCE_INVALID")
            path = Path(ref["report"])
            if (not path.is_absolute() or path.name != "lean_review.json" or path.is_symlink()
                    or not path.is_file() or not path.resolve().is_relative_to(report_root)):
                raise ValueError("REVIEW_PATH_INVALID")
            report = pe.read(path)
            if report.get("reviewer") != "lean_review":
                raise ValueError("REVIEWER_INVALID")
            status = catalog_draft.qc_status(report, draft=draft_root / name,
                                              task=scope, report_dir=path.parent)
            if status not in {"PASS", "FAIL"} or ref.get("status") != status:
                status = "UNCERTIFIED"
            statuses.append(status)
        return statuses
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return ["UNCERTIFIED"] * max(1, len(drafts))


def issues(task_dir: Path, task: dict, done: dict, draft_root: Path,
           *, evaluation: dict | None = None) -> list[str]:
    reasons = mode_issues(task, done)
    statuses = qc_statuses(task_dir, done, draft_root, task=task)
    if not statuses or any(status != "PASS" for status in statuses):
        reasons.append("QC_NOT_FORMAL")
    if evaluation is not None:
        criteria = {row.get("id"): row.get("status") for row in evaluation.get("criteria", [])
                    if isinstance(row, dict)}
        required = {"INPUT-IDENTITY", "RUNTIME-IDENTITY", "DRAFT-PACKAGE", "VISUAL-QC"}
        if any(criteria.get(name) != "PASS" for name in required) or "FAIL" in criteria.values():
            reasons.append("DELIVERY_EVIDENCE_NOT_PASS")
    return reasons


def authorize_source(task_dir: Path, draft: Path) -> None:
    """Revalidate the explicit delivery handoff before writing to shared storage."""
    if (os.environ.get("CATALOG_BOT_STAGE") != "ship"
            or not os.environ.get("JY_DISPATCH_DELIVERY_RUN")
            or not os.environ.get("JY_WORK_ROOT") or not os.environ.get("JY_DRAFT_ROOT")):
        raise ValueError("EXPLICIT_SHIP_REQUIRED")
    task_dir = Path(task_dir).resolve(strict=True)
    draft = Path(draft).resolve(strict=True)
    work_root = Path(os.environ["JY_WORK_ROOT"]).resolve(strict=True)
    draft_root = Path(os.environ["JY_DRAFT_ROOT"]).resolve(strict=True)
    task = pe.read(task_dir / "task.json")
    done = pe.read(task_dir / "done.json")
    rid = task.get("record_id")
    if (not isinstance(rid, str) or not rid or Path(rid).name != rid
            or task_dir != work_root / rid or draft.parent != draft_root
            or done.get("run_id") != os.environ["JY_DISPATCH_DELIVERY_RUN"]
            or done.get("resume_stage") != "delivery"
            or draft.name not in (done.get("drafts") or [])
            or issues(task_dir, task, done, draft_root)):
        raise ValueError("DELIVERY_EVIDENCE_INVALID")
