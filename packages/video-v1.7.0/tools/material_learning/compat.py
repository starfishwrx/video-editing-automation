"""Read-only inspection for archived inventory runs; never modifies their plan."""
from contextlib import closing
from pathlib import Path
from collections import defaultdict
from .rank import CandidatePool, candidates
from .release import location
from .store import connect, digest, read, scope


def legacy(home, task_dir, snapshot):
    task = read(task_dir / "task.json")
    scope(task)
    result = {"mode":"HISTORICAL_SHADOW_ONLY", "formal_delivery_authorized":False,
              "record_id":task["record_id"], "snapshot":snapshot, "runs":[]}
    with closing(connect(location(home, snapshot), True)) as db:
        for plan_path in sorted((task_dir / "report").glob("*/ai_editor/plan.json")):
            plan = read(plan_path)
            if not plan.get("sentences"):
                continue
            inventory = read(plan_path.parent.parent / "shot_candidates.json")
            windows, paths = defaultdict(list), {}
            for shot in inventory["shots"]:
                sha = digest(shot.get("prepared_source_sha256") or shot.get("source_sha256"))
                if shot.get("source_sha256") and shot["source_sha256"] != sha:
                    raise ValueError("SOURCE_CONFLICT")
                windows[sha].append((shot["shot_id"], round(shot["source_start"]*1e6),
                                     round(shot["source_end"]*1e6)))
                paths[sha] = shot["video"]
            pool = CandidatePool(db, task, paths)
            rows = []
            for line in plan["sentences"]:
                permitted = set(line["candidate_ids"])
                picks = candidates(db, task, paths, line["text"], pool=pool)
                ids = {}
                for item in picks["first"] + picks["remaining"]:
                    if item["score"] <= 0:
                        continue
                    for sid, lo, hi in windows[item["sha"]]:
                        if sid in permitted and lo <= item["start_us"] < item["end_us"] <= hi:
                            ids.setdefault(sid, item["fact"])
                    if len(ids) >= 3:
                        break
                rows.append({"index":line["index"], "original":line.get("first_look_ids", []),
                             "advisory":list(ids)[:3], "fact_ids":list(ids.values())[:3],
                             "full_pool_count":len(permitted)})
            result["runs"].append({"plan":str(plan_path),"comparisons":rows})
    return result
