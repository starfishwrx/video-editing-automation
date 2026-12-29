from __future__ import annotations

import json
import pathlib
from typing import Callable, Iterable

from . import evaluation as pe


def evaluate_task(task_dir: pathlib.Path, task: dict, drafts: list[str],
                  qc_reports: list[dict], frozen: dict, *,
                  draft_root: pathlib.Path, runtime_root: pathlib.Path,
                  package_validator: Callable, read_json: Callable) -> dict:
    pe.verify_contract(frozen)
    if (not drafts or any(not isinstance(name, str) or name in {"", ".", ".."}
                          or pathlib.Path(name).name != name for name in drafts)
            or len(set(drafts)) != len(drafts)):
        raise ValueError("TASK_DRAFTS_MISSING_OR_INVALID")
    outputs = [draft_root / name for name in drafts]
    eval_dir = task_dir / "eval" / frozen["run_id"]
    eval_dir.mkdir(parents=True, exist_ok=True)
    identity = pe.output_identity(outputs)
    binding = {"task_id": frozen["task_id"], "run_id": frozen["run_id"],
               "contract_hash": frozen["contract_hash"], "output_sha256": identity["sha256"]}
    checks = [package_validator(path) for path in outputs]
    package = dict(binding, status="PASS" if checks and all(c["ok"] for c in checks) else "FAIL",
                   files_verified=bool(checks) and all(c["ok"] for c in checks), checks=checks)
    package_path = eval_dir / ("package-" + identity["sha256"] + ".json")
    pe.write_once(package_path, package)
    proof_map = {"DRAFT-PACKAGE": package_path}
    # Evaluate only the new review that is bound to the active task and draft.
    from . import delivery_gate
    refs = qc_reports if isinstance(qc_reports, list) else []
    done = {"record_id": task.get("record_id"), "run_id": frozen["run_id"],
            "drafts": drafts, "qc_reports": refs}
    try:
        if pe.read(task_dir / "eval" / "active_contract.json") != frozen:
            raise ValueError("ACTIVE_CONTRACT_CHANGED")
        statuses = delivery_gate.qc_statuses(task_dir, done, draft_root, task=task)
    except (OSError, ValueError, KeyError, TypeError):
        statuses = ["UNCERTIFIED"]
    identity_valid = len(statuses) == len(drafts) and all(s in {"PASS", "FAIL"} for s in statuses)
    status = ("FAIL" if "FAIL" in statuses else "PASS" if identity_valid and statuses
              and all(s == "PASS" for s in statuses) else "UNCERTIFIED")
    report_paths = [pathlib.Path(ref["report"]) for ref in refs
                    if isinstance(ref, dict) and isinstance(ref.get("report"), str)]
    report_proofs = []
    if identity_valid:
        try:
            report_proofs = [{"path": str(path), "sha256": pe.file_hash(path)} for path in report_paths]
        except OSError:
            status, identity_valid, report_proofs = "UNCERTIFIED", False, []
    qc = dict(binding, qc_status=status,
              contract_status="VALIDATED" if identity_valid else "UNCERTIFIED",
              response_version="lean_review", status=status, reports=report_proofs)
    qc_path = eval_dir / ("qc-" + pe.digest(qc) + ".json")
    pe.write_once(qc_path, qc)
    proof_map["VISUAL-QC"] = qc_path
    try:
        runtime = pe.runtime_identity(runtime_root)
    except (OSError, ValueError, KeyError) as exc:
        runtime = {"verification_error": str(exc)}
    result = pe.evaluate(frozen, task, runtime, outputs, proof_map)
    path = eval_dir / ("receipt-" + result["receipt_sha256"] + ".json")
    pe.write_once(path, result)
    return dict(result, receipt_path=str(path))


def validate_draft_package(draft_dir: pathlib.Path, *,
                           video_extensions: Iterable[str]) -> dict:
    video_extensions = tuple(video_extensions)
    try:
        from tools.native_drafts import timeline
        info = timeline(draft_dir)
    except FileNotFoundError:
        return {"ok": False, "issues": ["DRAFT_INFO_MISSING"]}
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return {"ok": False, "issues": ["DRAFT_INFO_INVALID:%s" % exc]}
    tracks = [t for t in (info.get("tracks") or []) if isinstance(t, dict)]
    preferred = [t for t in tracks if str(t.get("name") or "").casefold() in {
        "video_broll", "video", "main video", "主视频", "视频"
    }]
    video_tracks = preferred or [t for t in tracks if t.get("segments")]
    segments = [s for t in video_tracks for s in (t.get("segments") or [])
                if isinstance(s, dict)]
    if not video_tracks:
        return {"ok": False, "issues": ["VIDEO_TRACK_MISSING"]}
    if not segments:
        return {"ok": False, "issues": ["VIDEO_SEGMENTS_EMPTY"]}
    materials = {}
    for item in (info.get("materials") or {}).get("videos") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("id") or item.get("material_id") or "").strip()
        if key:
            materials[key] = item
    issues = []
    resolved = 0
    real_segments = 0
    for idx, segment in enumerate(segments, 1):
        material_id = str(segment.get("material_id") or "").strip()
        item = materials.get(material_id)
        if not item:
            issues.append("SEGMENT_%d_MATERIAL_MISSING:%s" % (idx, material_id))
            continue
        raw = str(item.get("path") or item.get("media_path") or "").strip()
        source = pathlib.Path(raw) if raw else pathlib.Path()
        if not source.is_file():
            source = draft_dir / "media" / pathlib.Path(raw).name
        if not source.is_file():
            issues.append("SEGMENT_%d_MEDIA_MISSING:%s" % (idx, raw or material_id))
            continue
        resolved += 1
        if source.suffix.lower() in video_extensions:
            real_segments += 1
    if real_segments <= 0:
        issues.append("VIDEO_MEDIA_RESOLVED_ZERO")
    return {"ok": not issues, "issues": issues,
            "video_tracks": len(video_tracks), "video_segments": len(segments),
            "resolved_video_media": resolved, "real_video_segments": real_segments}
