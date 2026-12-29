"""Immutable local snapshots, independent paired receipts and a fail-closed pointer."""
from contextlib import closing
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import statistics
import tempfile
import time

from .store import connect, digest, encode, read, uid


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def freeze(home):
    folder = Path(home) / "versions"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        tmp = Path(f.name)
    try:
        with closing(connect(home / "material_learning.sqlite3", True)) as db, closing(sqlite3.connect(tmp)) as dst:
            db.backup(dst)
            # Do not ship conversations, customer notes, or experiment results into a reader.
            dst.create_function("hash_order", 1, uid)
            dst.executescript("""
                CREATE TABLE training_orders(record TEXT,script TEXT);
                INSERT INTO training_orders SELECT DISTINCT hash_order(record), json_extract(detail,'$.script')
                  FROM feedback_event WHERE record<>'' AND kind IN ('cut_qc','selection','legacy_qc','human');
                INSERT INTO training_orders SELECT hash_order('manifest'), script FROM training_scripts;
                DELETE FROM feedback_event;
                DELETE FROM checkpoints;
                DELETE FROM run_metrics;
                DELETE FROM learning_release;
                VACUUM;
            """)
        version = checksum(tmp)
        final = folder / (version + ".sqlite3")
        if not final.exists():
            os.replace(tmp, final)
        elif checksum(final) != version:
            raise ValueError("DAMAGED_VERSION")
        return version
    finally:
        tmp.unlink(missing_ok=True)


def location(home, version):
    path = home / "versions" / (digest(version) + ".sqlite3")
    if checksum(path) != version:
        raise ValueError("SNAPSHOT_CHANGED")
    return path


def active(db, category, component):
    row = db.execute("""SELECT id,previous,metrics FROM learning_release
        WHERE category=? AND component=? AND state='active'""", (category, component)).fetchone()
    return read_release(row) if row else {"id": "", "snapshot": "", "previous": ""}


def read_release(row):
    import json
    return {"id": row[0], "previous": row[1], "snapshot": json.loads(row[2])["snapshot"]}


def decide(rows, minimum, jitter):
    """A matched full workflow is required. Offline source retrieval cannot certify release."""
    if type(minimum) is not int or minimum < 2 or not 0 <= jitter <= 0.1:
        raise ValueError("INVALID_POLICY")
    if not rows or len({r["order"] for r in rows}) != len(rows):
        return "hold"
    times = [[], []]
    quality_gain = False
    for row in rows:
        a, b = row["baseline"], row["candidate"]
        if not row.get("order") or not a.get("input_id") or a["input_id"] != b.get("input_id"):
            return "hold"
        if any(b.get(k) is True for k in ("wrong_product", "mixed_experiment", "qc_bypassed")):
            return "rollback"
        for i, run in enumerate((a, b)):
            if not all(run.get(k) is False for k in ("wrong_product", "mixed_experiment", "qc_bypassed")):
                return "hold"
            if not run.get("independent_report") or run.get("complete") is not True:
                return "rollback" if i and a.get("complete") is True else "hold"
            seconds = run.get("elapsed_s")
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                return "hold"
            times[i].append(seconds)
        for k in ("missed_actions", "wrong_accepts", "wrong_rejects", "repairs", "first_pass_failures"):
            if not all(type(run.get(k)) is int and run[k] >= 0 for run in (a, b)):
                return "hold"
            if b[k] > a[k]:
                return "rollback"
            quality_gain |= b[k] < a[k]
    if len(rows) < minimum:
        return "hold"
    def ratios(fn):
        return fn(times[1]) / fn(times[0])
    median = ratios(statistics.median)
    slow = ratios(lambda values: sorted(values)[math.ceil(.9*len(values))-1])
    if max(median, slow) > 1 + jitter:
        return "rollback"
    return "activate" if median < 1 - jitter or quality_gain else "hold"


def verified_pairs(home, receipt, policy, previous):
    """Only a frozen holdout and independently verifiable current draft reports can authorize activation."""
    from tools.acceptance.catalog_draft import qc_status as report_status
    from .store import scope
    try:
        root = (home / "paired").resolve()
        def local_file(name):
            f = (root / name).resolve()
            if not f.is_relative_to(root) or not f.is_file():
                raise ValueError("MISSING_RECEIPT")
            return f
        holdout = read(local_file(digest(receipt["holdout_id"]) + ".json"))
        if (uid(holdout) != receipt["holdout_id"] or
                policy["holdout_id"] != receipt["holdout_id"] or
                holdout["category"] != receipt["category"] or
                holdout["component"] != receipt["component"] or
                set(holdout["orders"]) != {r["order"] for r in receipt["rows"]}):
            return False
        with closing(connect(location(home, receipt["snapshot"]), True)) as snapshot:
            if not snapshot.execute("SELECT 1 FROM training_orders LIMIT 1").fetchone():
                return False
            if any(snapshot.execute("SELECT 1 FROM training_orders WHERE record=? OR script=?",
                                    (uid(rid), data["script_sha256"])).fetchone()
                   for rid, data in holdout["orders"].items()):
                return False
        for pair in receipt["rows"]:
            rid = pair["order"]
            expected = holdout["orders"][rid]
            used = set()
            for side, version in (("baseline", previous["snapshot"]), ("candidate", receipt["snapshot"])):
                run = pair[side]
                report = local_file(run["independent_report"])
                if report in used or checksum(report) != digest(run["report_sha256"]):
                    return False
                used.add(report)
                task = read(report.parents[2] / "task.json")
                q = read(report)
                provenance = read(report.parents[2] / "learning-run.json")
                # 实测耗时来自起止事件，错误和返修由逐项检查明细汇总。
                trace = read(local_file(digest(run["trace_id"]) + ".json"))
                if (uid(trace) != run["trace_id"] or trace["snapshot"] != version
                        or trace["report_sha256"] != run["report_sha256"]
                        or trace["frozen_inputs"] != expected or trace["order"] != rid
                        or not expected["source_hashes"] or not expected["audio_sha256"]
                        or not expected["audio_durations_us"] or not expected["build_id"]
                        or not set(q["sources"].values()).issubset(set(expected["source_hashes"]))
                        or trace["audio_sha256"] != expected["audio_sha256"]
                        or trace["audio_durations_us"] != expected["audio_durations_us"]
                        or trace["build_id"] != expected["build_id"]
                        or (trace["finished_ns"]-trace["started_ns"])/1e9 != run["elapsed_s"]):
                    return False
                for k in ("missed_actions", "wrong_accepts", "wrong_rejects", "repairs", "first_pass_failures"):
                    if not isinstance(trace["checks"][k], list) or len(trace["checks"][k]) != run[k]:
                        return False
                if (task["record_id"] != rid or scope(task)[0] != receipt["category"]
                        or list(scope(task)) != expected["product_key"]
                        or q["script_sha256"] != expected["script_sha256"]
                        or run["input_id"] != uid(expected)
                        or provenance["snapshot"] != version or provenance["metrics"] != run
                        or provenance["component"] != receipt["component"]
                        or report_status(q, draft=q["draft"], task=task, report_dir=report.parent) != "PASS"):
                    return False
        return True
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error, IndexError):
        return False


def evaluate(home, receipt):
    if receipt.get("scope") != "full_pipeline" or receipt.get("independent") is not True:
        return {"action": "hold", "reason": "FULL_PAIRED_EVIDENCE_REQUIRED"}
    category, component = receipt["category"], receipt["component"]
    if category not in {"weipin", "zhipin", "general"} or component not in {"ranking", "intake"}:
        raise ValueError("INVALID_SCOPE")
    snapshot, rows = receipt["snapshot"], receipt["rows"]
    location(home, snapshot)
    if not (home / "policy.json").is_file():
        return {"action":"hold","reason":"NO_CALIBRATION"}
    policy = read(home / "policy.json")
    if not policy.get("calibration") or not receipt.get("holdout_id"):
        return {"action": "hold", "reason": "MISSING_CALIBRATION"}
    with closing(connect(home / "material_learning.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        prev = active(db, category, component)
        key = uid(receipt)
        found = db.execute("SELECT state FROM learning_release WHERE id=?", (key,)).fetchone()
        if found:
            return {"action": "already_recorded", "state": found[0]}
        if receipt.get("baseline_release") != prev["id"]:
            return {"action": "hold", "reason": "STALE_BASELINE"}
        action = decide(rows, policy["minimum_orders"], policy["timing_jitter"])
        if not rows or len({r["order"] for r in rows}) != len(rows):
            return {"action": "hold", "reason": "EMPTY_OR_DUPLICATE_ORDERS"}
        for row in rows:
            for side in ("baseline", "candidate"):
                db.execute("INSERT INTO run_metrics VALUES(?,?,?,?,?)",
                           (key, row["order"], side, category, encode(row[side])))
        state = "held"
        if action in ("activate", "rollback") and not verified_pairs(home, receipt, policy, prev):
            action = "hold"
        if action == "activate" and prev["snapshot"] != snapshot:
            if prev["id"]:
                db.execute("UPDATE learning_release SET state='superseded' WHERE id=?", (prev["id"],))
            state = "active"
        elif action == "rollback" and prev["snapshot"] == snapshot:
            db.execute("UPDATE learning_release SET state='withdrawn' WHERE id=?", (prev["id"],))
            db.execute("UPDATE learning_release SET state='active' WHERE id=? AND state='superseded'",
                       (prev["previous"],))
            state = "regression"
        else:
            action = "hold"
        db.execute("INSERT INTO learning_release VALUES(?,?,?,?,?,?,?)",
                   (key, prev["id"], category, component, state, encode(receipt), time.time()))
        return {"action": action, "receipt": key, "active": active(db, category, component)}


def resolve(home, category, component, experiment=None, release_id=None):
    if experiment:
        return location(home, experiment), "experiment"
    with closing(connect(home / "material_learning.sqlite3", True)) as db:
        if release_id:
            row = db.execute("""SELECT id,previous,metrics FROM learning_release
                WHERE category=? AND component=? AND id=? AND state IN ('active','superseded')""",
                             (category, component, release_id)).fetchone()
            if not row:
                raise ValueError("RELEASE_UNAVAILABLE")
            cur = read_release(row)
        else:
            cur = active(db, category, component)
    if not cur["id"]:
        return None, ""
    return location(home, cur["snapshot"]), cur["id"]
