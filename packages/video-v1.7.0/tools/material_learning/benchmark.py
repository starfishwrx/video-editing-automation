"""Benchmark the exact same ranker with/without a per-order index."""
import json
import statistics
import time

from .rank import CandidatePool, candidates
from .store import uid


def probe(db, repeats=3):
    tasks = {}
    for row in db.execute("SELECT * FROM feedback_event WHERE kind='cut_qc' ORDER BY recorded,id"):
        detail = json.loads(row["detail"])
        key = tuple(detail["key"])
        tasks.setdefault(key, {}).setdefault(row["record"], {})[row["idx"]] = row["sentence"]
    result = {}
    for category in sorted({k[0] for k in tasks}):
        key = max((k for k in tasks if k[0] == category), key=lambda k: db.execute(
            "SELECT count(*) FROM clip_fact WHERE product_key=?", (uid(*k),)).fetchone()[0])
        task = dict(zip(("category", "product", "sku"), key))
        sources = dict(db.execute("SELECT sha,min(path) FROM product_source WHERE product_key=? GROUP BY sha",
                                  (uid(*key),)))
        rid = max(tasks[key], key=lambda r: len(tasks[key][r]))
        lines = list(tasks[key][rid].values())
        times = {"scan": [], "indexed": []}
        checksum = None
        for i in range(repeats):
            for mode in (["indexed", "scan"] if i % 2 else ["scan", "indexed"]):
                t = time.perf_counter()
                pool = CandidatePool(db, task, sources) if mode == "indexed" else None
                output = [candidates(db, task, sources, s, pool=pool) for s in lines]
                times[mode].append(round(time.perf_counter() - t, 6))
                current = uid(output)
                if checksum and current != checksum:
                    raise AssertionError("INDEX_RESULT_DRIFT")
                checksum = current
        result[category] = {"record": rid, "product": key[1], "lines": len(lines), "sources": len(sources),
                            "equal": True, "digest": checksum, "seconds": times,
                            "median": {k: statistics.median(v) for k, v in times.items()}}
    return {"scope": "local_candidate_retrieval_only_includes_index_build", "results": result}
