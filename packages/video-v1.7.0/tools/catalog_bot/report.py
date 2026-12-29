"""Report verified review findings for this draft. Keep historical outcomes separate."""
from pathlib import Path

from .runtime import check, read


def describe(batch, rid, package):
    base = batch / "work"
    runs = sorted((base / "pipeline_runs").glob("*.json"),
                  key=lambda path: path.stat().st_mtime_ns, reverse=True)
    for file in runs:
        row = next((item for item in read(file)["tasks"] if item["record_id"] == rid), None)
        if row and row.get("work_root"):
            base = Path(row["work_root"])
            break
    folder = (base / rid).resolve()
    check(folder.is_relative_to((batch / "work").resolve()), "INVALID_RECEIPT_LOCATION")
    if not (folder / "done.json").is_file():
        return {"record_id": rid, "status": "NO_RECEIPT", "qc": "UNCERTIFIED",
                "qc_reason": "NO_CURRENT_REVIEW"}
    done = read(folder / "done.json")
    check(done["record_id"] == rid, "RECEIPT_IDENTITY_CHANGED")
    out = {k: done.get(k) for k in ("record_id", "run_id", "status", "terminal_state",
                                    "resume_stage", "failure_code", "distribution_status", "drafts")}
    out.update(folder=str(folder), issues=[], qc="UNCERTIFIED", qc_reason="NO_CURRENT_REVIEW")
    for qc in done.get("qc_reports", []):
        if not qc.get("report"):
            continue
        path = Path(qc["report"]).resolve()
        check(path.is_relative_to(folder) and path.name in {"catalog_agent_qc.json", "catalog_cut_qc.json", "lean_review.json"}, "UNEXPECTED_REVIEWER")
        frozen = read(folder / "eval/active_contract.json")
        check(frozen["runtime"]["package_sha256"] == package and frozen["run_id"] == done["run_id"],
              "FROZEN_RUNTIME_DRIFT")
        review = read(path)
        if path.name == "lean_review.json" and frozen.get("content_qc") == "lean_review":
            from tools.acceptance.delivery_gate import qc_statuses
            current = qc_statuses(folder, done, batch / "drafts")
            status = current[0] if len(current) == 1 else "UNCERTIFIED"
            out.update(qc=status, report=str(path), issues=review.get("issues", []),
                       qc_reason=review.get("error") or ("REVIEW_UNVERIFIED" if status == "UNCERTIFIED" else ""),
                       seconds=review.get("seconds"), review_calls=review.get("calls"))
            continue
        out.update(historical_qc=review["status"], historical_report=str(path))
        for sentence in review.get("sentences", []):
            if sentence["status"] != "PASS":
                detail = sentence["review"]
                out["issues"].append({k: detail.get(k) for k in
                                      ("index", "verdict", "observed", "reason", "repair", "frames")})
    return out
