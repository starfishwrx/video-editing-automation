"""Temporal retrieval probe, not a film-quality or latency benchmark."""
import collections
import json
import statistics
import time

from .rank import candidates, grams, learn, visible
from .store import connect, uid


def records(db):
    by_order = collections.defaultdict(list)
    for r in db.execute("SELECT * FROM feedback_event WHERE kind='cut_qc' ORDER BY recorded,id"):
        by_order[r["record"]].append(r)
    return by_order


def replay(db):
    # Only historical cut observations. No current evidence DB, transcripts or future catalogue.
    cases = records(db)
    labels = collections.defaultdict(list)
    for rid, rows in cases.items():
        labels[tuple(json.loads(rows[0]["detail"])["key"])].append(rid)
    totals = {}
    for category in sorted({key[0] for key in labels}):
        selected = [rid for key in labels if key[0] == category for rid in labels[key]]
        selected.sort(key=lambda rid: cases[rid][0]["recorded"])
        boundary = cases[selected[max(0, len(selected) * 2 // 3)]][0]["recorded"]
        train = {rid for rid in selected if cases[rid][-1]["recorded"] < boundary}
        hold = {rid for rid in selected if cases[rid][0]["recorded"] >= boundary}
        counts = collections.Counter()
        timings = []
        # Use pre-vote outcomes only. Later human ratings must not enter historical folds.
        # Materialize only allowed training examples. Exclude exact script copies.
        blocked_scripts = {json.loads(row["detail"])["script"] for rid in hold for row in cases[rid]}
        train = {rid for rid in train if all(json.loads(row["detail"])["script"] not in blocked_scripts
                                               for row in cases[rid])}
        import tempfile
        from pathlib import Path
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, closing(connect(Path(directory)/"fold.sqlite3")) as fold:
            fold.execute("CREATE TEMP TABLE eligible(record TEXT PRIMARY KEY)")
            fold.executemany("INSERT INTO eligible VALUES(?)", [(rid,) for rid in sorted(train)])
            fold.execute("ATTACH DATABASE ? AS history",
                         (Path(db.execute("PRAGMA database_list").fetchone()[2]).as_uri() + "?mode=ro",))
            fold.execute("""INSERT INTO claim_evidence SELECT c.* FROM history.machine_outcome c
                         JOIN history.feedback_event t ON c.event=t.id JOIN eligible USING(record)
                         WHERE t.kind='cut_qc'""")
            fold.execute("""INSERT INTO clip_fact SELECT f.* FROM history.clip_fact f
                         WHERE id IN (SELECT fact FROM claim_evidence)""")
            fold.execute("""INSERT INTO product_source SELECT p.* FROM history.product_source p
                         JOIN clip_fact f ON f.origin=p.origin AND p.product_key=f.product_key AND p.sha=f.sha
                         GROUP BY p.product_key,p.sha,p.origin,p.path""")
            learn(fold)
            for rid in sorted(hold):
                rows = cases[rid]
                key = tuple(json.loads(rows[0]["detail"])["key"])
                task = dict(zip(("category", "product", "sku"), key))
                pool = dict(fold.execute("SELECT sha,min(path) FROM product_source WHERE product_key=? GROUP BY sha",
                                         (uid(*key),)))
                lines = {}
                for r in rows:
                    # First observed version per sentence. Rejects and multi-shot cuts remain visible in counts.
                    lines.setdefault(r["idx"], r)
                if not pool:
                    counts["unseen_product_orders"] += 1
                for r in lines.values():
                    counts["sentences"] += 1
                    detail = json.loads(r["detail"])
                    if r["verdict"] != "PASS" or len(detail["windows"]) != 1:
                        counts["not_single_pass"] += 1
                        continue
                    wanted = detail["windows"][0][0]
                    if wanted not in pool:
                        counts["outside_pool"] += 1
                        continue
                    counts["comparable"] += 1
                    t = time.perf_counter()
                    ranked = candidates(fold, task, pool, r["sentence"])
                    timings.append((time.perf_counter()-t)*1000)
                    # Simple lexical retrieval control, not the retired selection engine.
                    query = grams(r["sentence"])
                    baseline = {}
                    for sha, desc in fold.execute("SELECT sha,description FROM clip_fact WHERE product_key=?",
                                                  (uid(*key),)):
                        value = len(grams(visible(desc)) & query)
                        if value:
                            baseline[sha] = max(value, baseline.get(sha, 0))
                    top = sorted(baseline, key=lambda s: (-baseline[s], s))[:3]
                    a, b = wanted in top, wanted in {x["sha"] for x in ranked["first"]}
                    counts["lexical_top3"] += int(a)
                    counts["learning_top3"] += int(b)
                    counts["gained"] += int(b and not a)
                    counts["lost"] += int(a and not b)
        totals[category] = {"train": sorted(train), "holdout": sorted(hold),
                            "excluded": len(selected)-len(train)-len(hold), "cutoff": boundary,
                            "counts": dict(counts), "query_ms_median": statistics.median(timings) if timings else None}
    return {"scope": "historical_single_cut_source_retrieval_only", "eligible_for_release": False,
            "time_basis": "file_mtime_proxy", "categories": totals}
