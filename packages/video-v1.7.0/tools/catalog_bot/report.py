"""Read the exact independent review for the last dispatch."""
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
        return {"record_id": rid, "status": "NO_RECEIPT"}
    done = read(folder / "done.json")
    check(done["record_id"] == rid, "RECEIPT_IDENTITY_CHANGED")
    out = {k: done.get(k) for k in ("record_id", "run_id", "status", "terminal_state",
                                    "resume_stage", "failure_code", "distribution_status", "drafts")}
    out.update(folder=str(folder), issues=[])
    for qc in done.get("qc_reports", []):
        if not qc.get("report"):
            continue
        path = Path(qc["report"]).resolve()
        check(path.is_relative_to(folder) and path.name == "catalog_agent_qc.json", "UNEXPECTED_REVIEWER")
        frozen = read(folder / "eval/active_contract.json")
        check(frozen["runtime"]["package_sha256"] == package and frozen["run_id"] == done["run_id"],
              "FROZEN_RUNTIME_DRIFT")
        review = read(path)
        out.update(qc=review["status"], report=str(path))
        for sentence in review.get("sentences", []):
            if sentence["status"] != "PASS":
                detail = sentence["review"]
                out["issues"].append({k: detail.get(k) for k in
                                      ("index", "verdict", "observed", "reason", "repair", "frames")})
    return out
