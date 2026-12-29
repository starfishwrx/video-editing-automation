"""Read named historical records. Media is never enumerated or opened here."""
import collections
import contextlib
from pathlib import Path
import json
import sqlite3
import hashlib

from .store import encode, event, fact, link, read, scope, source, uid


def changed(db, path, stats, fn, extra="", *, strict=False):
    path = Path(path)
    stamp = encode([path.stat().st_size, path.stat().st_mtime_ns, extra])
    origin = str(path.resolve())
    old = db.execute("SELECT stamp,stats FROM checkpoints WHERE origin=?", (origin,)).fetchone()
    if old and old[0] == stamp:
        stats.update(json.loads(old[1]))
        stats["unchanged"] += 1
        return
    part = collections.Counter()
    db.execute("SAVEPOINT ingest")
    try:
        if old:
            for table in ("feedback_event", "clip_fact", "product_source"):
                db.execute("DELETE FROM " + table + " WHERE origin=?", (origin,))
        fn(path, origin, part)
        if stamp != encode([path.stat().st_size, path.stat().st_mtime_ns, extra]):
            raise ValueError("CHANGED_DURING_READ")
        db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)", (origin, stamp, encode(part)))
        stats.update(part)
    except (ValueError, KeyError, TypeError, IndexError, OSError, AttributeError) as exc:
        db.execute("ROLLBACK TO ingest")
        stats["skipped:" + type(exc).__name__] += 1
        if old or strict:
            raise ValueError("UPDATED_RECORD_INVALID") from exc
    finally:
        db.execute("RELEASE ingest")


def catalog(db, path, origin, stats, key):
    data = read(path)
    if data["product"]["product"].strip().casefold() != key[1]:
        raise ValueError("CATALOG_PRODUCT_MISMATCH")
    meta = data["product"]
    if meta.get("sku") and str(meta["sku"]).strip().casefold() != key[2]:
        raise ValueError("CATALOG_SKU_MISMATCH")
    if meta.get("category") and scope({**meta, "sku": key[2]}) != key:
        raise ValueError("CATALOG_CATEGORY_MISMATCH")
    protocol = data["catalog_id"]
    canonical = encode({k: v for k, v in data.items() if k != "catalog_id"})
    if protocol != path.stem or hashlib.sha256(canonical.encode()).hexdigest() != protocol:
        raise ValueError("CATALOG_ID_MISMATCH")
    for shot in data["shots"]:
        if shot["status"] != "ready_for_matching":
            continue
        sha = shot["source_sha256"]
        if not (meta.get("sku") and meta.get("category")) and not db.execute(
                "SELECT 1 FROM product_source WHERE product_key=? AND sha=? AND origin<>?",
                (uid(*key), sha, origin)).fetchone():
            stats["catalog_identity_unknown"] += 1
            continue
        source(db, key, sha, shot["video"], origin)
        for item in shot.get("facts", []):
            if (item["start_us"] < round(shot["source_start"] * 1e6) or
                    item["end_us"] > round(shot["source_end"] * 1e6) + 1):
                stats["outside_window"] += 1
                continue
            text = encode({k: item.get(k) for k in ("action", "before", "after", "label", "limits", "confidence")})
            fact(db, key, sha, item["start_us"], item["end_us"], "catalog", text, origin, protocol)
            stats["catalog_facts"] += 1
    for group in data.get("experiment_groups", []):
        if group["status"] != "verified" or group["product"].strip().casefold() != key[1]:
            continue
        for phase in group["phases"]:
            sha = phase["source_sha256"]
            if not db.execute("SELECT 1 FROM product_source WHERE product_key=? AND sha=? AND origin=?",
                              (uid(*key), sha, origin)).fetchone():
                continue
            fact(db, key, sha, phase["start_us"], phase["end_us"], "experiment",
                 phase["phase"] + " " + phase.get("observation", ""), origin, protocol, group["id"])
            stats["phases"] += 1


def evidence(db, path, origin, stats, scopes):
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src:
        src.row_factory = sqlite3.Row
        src.execute("BEGIN")
        paths = collections.defaultdict(list)
        for sha, name in src.execute("SELECT sha,path FROM sources"):
            paths[sha].append(name)
        added = set()
        for r in src.execute("SELECT * FROM observations"):
            kind, sha = r["grade"], r["sha"]
            stats["observations:" + kind] += 1
            key = scopes.get(r["product"])
            if not key or not paths[sha]:
                stats["unbound_observations"] += 1
                continue
            if (key, sha) not in added:
                for name in paths[sha]:
                    source(db, key, sha, name, origin)
                added.add((key, sha))
            data = json.loads(r["payload"])
            text = encode({k: data[k] for k in ("action", "result", "object", "observation",
                          "description", "text", "visual_tags") if data.get(k)})
            if text == "{}":
                continue
            fid = fact(db, key, sha, r["start_us"], r["end_us"], kind, text, origin, r["protocol"])
            if kind == "review" and data.get("claim_context"):
                claim = str(data["claim_context"])
                verdict = data.get("verdict", "unknown")
                eid = event(db, "evidence_review", "", r["id"], 0, claim, verdict,
                            {"reason": data.get("reason"), "checks": data.get("claim_checks")}, origin, 0)
                link(db, eid, fid, claim, "lead")


def qc(db, path, origin, stats, task, key):
    q = read(path)
    record = task["record_id"]
    when = path.stat().st_mtime
    if path.name == "draft_visual_qc.json":
        for row in q["model_review"]:
            idx = row["index"]
            seg = q["selection_segments"][idx - 1]
            event(db, "legacy_qc", record, q["selection_sha256"], idx, seg["text"],
                  row.get("match_level", "unknown"), {"observed": row.get("observed"),
                  "shot": seg.get("shot_id"), "start": seg.get("source_start"),
                  "end": seg.get("source_end")}, origin, when)
        stats["legacy_reports"] += 1
        return
    if path.name == "catalog_agent_qc.json":
        from tools.acceptance import agent_cut_qc
        status = agent_cut_qc.report_status(q, draft=q.get("draft"), task=task, report_dir=path.parent)
        if status not in {"PASS", "FAIL"}:
            stats["unbound_qc"] += 1
            return
    if hashlib.sha256(encode(task.get("script")).encode()).hexdigest() != q["script_sha256"]:
        stats["script_conflict"] += 1
        return
    stats["qc_reports"] += 1
    for unit in q["sentences"]:
        s, review = unit["scope"], unit.get("review") or {}
        if path.name == "catalog_agent_qc.json":
            # Agent impressions remain leads only. Never promote a partial observation.
            s = dict(s, product=task.get("product", ""), script_sha256=q["script_sha256"])
        if (s["product"].strip().casefold() != key[1] or len(s["indices"]) != 1
                or s["script_sha256"] != q["script_sha256"] or len(s["texts"]) != 1):
            stats["ambiguous_qc"] += 1
            continue
        text, idx = s["texts"][0], s["indices"][0]
        windows = s["windows"]
        if not windows or any(q["sources"].get(x["path"]) != x["sha256"] for x in windows):
            stats["unbound_qc"] += 1
            continue
        detail = {"windows": [[x["sha256"], x["source_start"], x["source_end"],
                               x["target_start"], x["target_end"]] for x in windows],
                  "script": q["script_sha256"], "report_status": q["status"],
                  "model": q.get("model"), "video_sha256": unit.get("video_sha256"), "key": list(key),
                  "review": review, "groups": [g.get("status") for g in q.get("groups", [])]}
        eid = event(db, "cut_qc", record, q["timeline_sha256"], idx, text, unit["status"],
                    detail, origin, when)
        stats["qc_sentences_raw"] += 1
        if any(type(x[k]) is not int for x in windows for k in
               ("source_start", "source_end", "target_start", "target_end")):
            raise ValueError("INVALID_TIME")
        if len(windows) != 1:
            stats["multi_cut"] += 1
            continue
        x = windows[0]
        source(db, key, x["sha256"], x["path"], origin)
        fid = fact(db, key, x["sha256"], x["source_start"], x["source_end"],
                   "cut", str(review.get("observed") or ""), origin, q.get("model", ""))
        ok = (q.get("schema") == "catalog-cut-qc-v2" and unit["status"] == q["status"] == "PASS" and review.get("verdict") == "pass"
              and not review.get("uncovered_selling_points") and not q.get("groups"))
        link(db, eid, fid, text, "prior_pass" if ok else "lead")


def plan(db, path, origin, stats, task, key):
    plan = read(path)
    stats["plans"] += 1
    if not plan.get("sentences"):
        stats["unfinished_plans"] += 1
        return
    for s in plan["sentences"]:
        idx, text = s["index"], s["text"]
        for review in plan.get("reviews", {}).get(str(idx), []):
            window = review.get("review_window_us") or {}
            sha = review.get("source_sha256")
            if not sha or not window or not review.get("same_product"):
                stats["unbound_reviews"] += 1
                continue
            fid = fact(db, key, sha, window["start"], window["end"], "selection",
                       review.get("observation") or "", origin, str(plan.get("policy_version")))
            verdict = review.get("verdict", "unknown")
            eid = event(db, "selection", task["record_id"], uid(plan["identity"]), idx, text, verdict,
                        {"sha": sha, "window": window, "reason": review.get("reason"),
                         "first": review["shot_id"] in s.get("first_look_ids", [])},
                        origin, path.stat().st_mtime)
            outcome = "mismatch" if verdict == "mismatch" and review.get("completed_dense_review") else "lead"
            link(db, eid, fid, text, outcome)
            stats["reviews"] += 1


def revisions(db):
    # 时间戳只用于排列历史记录，不能推定修改者或改动原因。
    db.execute("DELETE FROM feedback_event WHERE kind='revision'")
    prior = {}
    for r in db.execute("SELECT * FROM feedback_event WHERE kind='cut_qc' ORDER BY recorded,id"):
        detail = json.loads(r["detail"])
        key = tuple(detail["key"]), r["record"], detail["script"], r["idx"], r["sentence"]
        old = prior.get(key)
        prior[key] = r
        if not old or old["recorded"] == r["recorded"]:
            continue
        before = json.loads(old["detail"])["windows"]
        after = detail["windows"]
        changed_media = [x[:3] for x in before] != [x[:3] for x in after]
        kind = "recut" if changed_media else "timing" if before != after else "same_window"
        if before == after and old["verdict"] == r["verdict"]:
            continue
        event(db, "revision", r["record"], r["revision"], r["idx"], r["sentence"], kind,
              {"left": old["id"], "right": r["id"], "order": "file_mtime_only",
               "verdicts": [old["verdict"], r["verdict"]]},
              r["origin"], r["recorded"])
