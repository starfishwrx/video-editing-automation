"""Recorder for isolated builders. No submission to delivery or production queues."""
from contextlib import closing
from pathlib import Path
from time import monotonic_ns

from .release import active, checksum, location
from .store import atomic, connect, read, scope, uid


def record(home, holdout_id, snapshot, build):
    """build(order, frozen, snapshot, directory) supplies the actual QC path and per-event checks.

    The caller owns the isolated build environment. Both runs start with the same
    frozen assets. The recorder never reads the other arm's outcome into the prompt.
    """
    from .store import digest
    root = home / "paired"
    holdout = read(root / (digest(holdout_id) + ".json"))
    if uid(holdout) != holdout_id:
        raise ValueError("HOLDOUT_CHANGED")
    location(home, snapshot)
    cat, component = holdout["category"], holdout["component"]
    with closing(connect(home / "material_learning.sqlite3", True)) as db:
        previous = active(db, cat, component)
    pairs = []
    for i, (rid, frozen) in enumerate(sorted(holdout["orders"].items())):
        pair = {"order": rid}
        arms = [("baseline", previous["snapshot"]), ("candidate", snapshot)]
        for side, version in (list(reversed(arms)) if i % 2 else arms):
            directory = root / uid(holdout_id, snapshot, previous["id"], rid, side)
            directory.mkdir(parents=True, exist_ok=False)
            start = monotonic_ns()
            result = build(rid, read(root / (holdout_id + ".json"))["orders"][rid], version, directory)
            finish = monotonic_ns()
            report = Path(result["report"]).resolve()
            if report.parents[2] != directory.resolve() or report.name not in {"catalog_cut_qc.json", "catalog_agent_qc.json"}:
                raise ValueError("EXPECTED_ISOLATED_QC")
            task = read(directory / "task.json")
            if (list(scope(task)) != frozen["product_key"] or task["record_id"] != rid
                    or result["inputs"] != frozen):
                raise ValueError("RUN_INPUT_DRIFT")
            trace = {"snapshot": version, "order": rid, "frozen_inputs": result["inputs"],
                     "started_ns": start, "finished_ns": finish, "report_sha256": checksum(report),
                     "checks": result["checks"], **{k:result["inputs"][k] for k in
                     ("audio_sha256", "audio_durations_us", "build_id")}}
            metrics = {"input_id":uid(frozen), "trace_id":uid(trace), "report_sha256":trace["report_sha256"],
                       "elapsed_s":(finish-start)/1e9, "independent_report":str(report.relative_to(root.resolve())),
                       "complete":read(report).get("status") == "PASS"}
            for name in ("wrong_product", "mixed_experiment", "qc_bypassed"):
                metrics[name] = result[name]
            for name in ("missed_actions", "wrong_accepts", "wrong_rejects", "repairs", "first_pass_failures"):
                metrics[name] = len(result["checks"][name])
            atomic(root / (metrics["trace_id"] + ".json"), trace)
            atomic(directory / "learning-run.json", {"snapshot":version,"metrics":metrics,"component":component})
            pair[side] = metrics
        pairs.append(pair)
    receipt = dict(scope="full_pipeline", independent=True, category=cat, component=component,
                   snapshot=snapshot, baseline_release=previous["id"], holdout_id=holdout_id, rows=pairs)
    atomic(home / "evaluations" / (uid(receipt)+".json"), receipt)
    return receipt
