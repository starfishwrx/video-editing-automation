"""Build a product-specific catalog and compile explicitly chosen cuts."""
from __future__ import annotations

import math
import os
from pathlib import Path
import re

from .runtime import check, digest, read, save, sha

CATEGORIES = frozenset({"zhipin", "weipin"})
REQUIRED = ("task_id", "record_id", "lark_table_id", "product", "sku", "material_dir",
            "voice", "script", "delivery_mode")
FIELDS = ("description", "action", "object", "result", "setup_id", "action_phase",
          "action_segments", "evidence_intervals", "readable_claims", "head_waste", "tail_waste")


def identity(task):
    """The category, product, SKU and media root jointly identify one catalog."""
    return [task["category"], task["product"], task["sku"],
            os.path.normcase(os.path.normpath(task["material_dir"]))]


def validate(orders):
    check(isinstance(orders, list) and bool(orders), "EMPTY_ORDERS")
    seen, roots = set(), {}
    for task in orders:
        check(isinstance(task, dict) and task.get("category") in CATEGORIES
              and all(isinstance(task.get(k), str) and task[k].strip() for k in REQUIRED)
              and task["delivery_mode"] in ("formal", "preview")
              and task.get("table_id", task["lark_table_id"]) == task["lark_table_id"]
              and task.get("count", 1) == 1
              and not ({"catalog_draft", "manifest", "segments"} & task.keys()),
              "CHECK_ORDER_IDENTITY")
        rid = task["record_id"].casefold()
        check(re.fullmatch(r"[a-z0-9_-]+", rid) and rid not in seen
              and not Path(rid).is_reserved(), "INVALID_OR_DUPLICATE_RECORD")
        seen.add(rid)
        root = Path(task["material_dir"])
        check(root.is_absolute() and ".." not in root.parts, "INVALID_PRODUCT_ROOT")
        # A root may hold multiple SKUs only when each order has its own whitelist.
        key = os.path.normcase(os.path.normpath(str(root)))
        prior = roots.setdefault(key, [])
        if any(identity(other) != identity(task) for other in prior):
            check(task.get("material_sources") and all(other.get("material_sources") for other in prior),
                  "AMBIGUOUS_PRODUCT_ROOT")
        prior.append(task)
        sources = task.get("material_sources", [])
        check(isinstance(sources, list), "INVALID_MATERIAL_SOURCES")
        for source in sources:
            path = Path(source)
            check(path.is_absolute() and ".." not in path.parts
                  and path.is_relative_to(root), "INVALID_MATERIAL_SOURCE")
    return orders


def _matching_history(file, wanted):
    if file.parent.parent.name != "products" or len(file.parents) < 4:
        return None, False
    history = file.parents[3] / "queue.json"
    if not history.is_file():
        return None, False
    original = read(history)
    if isinstance(original, dict):
        original = original.get("tasks", [])
    check(isinstance(original, list), "HISTORY_QUEUE_INVALID")
    identities = [identity(t) for t in original if isinstance(t, dict) and all(k in t for k in
                  ("category", "product", "sku", "material_dir"))]
    return wanted in identities, any(item[3] == wanted[3] and item != wanted for item in identities)


def bank(batch, tasks, sources):
    groups = {}
    for task in tasks:
        key = digest(identity(task))
        entry = groups.setdefault(key, {"identity": identity(task), "shots": {}, "tasks": []})
        entry["tasks"].append(task)
    for file in sources:
        file = file.resolve(strict=True)
        doc = read(file)
        check(isinstance(doc, dict) and isinstance(doc.get("shots"), list), "INVALID_MATERIAL_TABLE")
        for group in groups.values():
            category, product, sku, folder = group["identity"]
            history_match, shared_root = _matching_history(file, group["identity"])
            if history_match is False:
                continue
            if any(k in doc and doc[k] != v for k, v in
                   (("category", category), ("product", product), ("sku", sku))):
                continue
            tagged = doc.get("product") == product and doc.get("sku") == sku
            allowed = {os.path.normcase(os.path.normpath(source)) for task in group["tasks"]
                       for source in task.get("material_sources", [])}
            if shared_root and not all(task.get("material_sources") for task in group["tasks"]):
                continue
            if not history_match and not tagged and not allowed:
                continue
            for shot in doc["shots"]:
                if shot.get("status", "ready_for_matching") != "ready_for_matching":
                    continue
                src = Path(shot["video"])
                if ".." in src.parts or not src.is_absolute() or not src.is_relative_to(folder):
                    continue
                if (shared_root or not history_match and not tagged) and \
                        os.path.normcase(os.path.normpath(str(src))) not in allowed:
                    continue
                start, end = shot["source_start"], shot["source_end"]
                if not (isinstance(start, (int, float)) and isinstance(end, (int, float))
                        and math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
                    continue
                ref = digest([group["identity"], str(src), start, end, shot.get("source_sha256")])[:12]
                item = {k: shot[k] for k in FIELDS if shot.get(k)}
                item.update(source=str(src.relative_to(folder)), start_s=start, end_s=end,
                            source_sha256=shot.get("source_sha256"), table=str(file),
                            shot_id=shot.get("shot_id"))
                group["shots"].setdefault(ref, item)
    result = []
    for key, group in groups.items():
        group.pop("tasks")
        if not group["shots"]:
            result.append({"identity": group["identity"][:3], "status": "NO_MATCHING_MATERIAL"})
            continue
        target = batch / "banks" / (key + ".json")
        if target.exists():
            previous = read(target)
            check(previous["identity"] == group["identity"], "BANK_IDENTITY_CHANGED")
            group["shots"] = {**group["shots"], **previous["shots"]}
        save(target, group, replace=True)
        result.append({"identity": group["identity"][:3], "count": len(group["shots"]),
                       "bank": str(target)})
    return result


def compile_plan(task, lookup, picks, previous=None, repair=()):
    check(lookup["identity"] == identity(task), "WRONG_PRODUCT")
    check(isinstance(picks, list) and picks, "NO_CUTS")
    check(all(isinstance(c, dict) and isinstance(c.get("text"), str) for c in picks), "INVALID_CUE")
    check("".join(c["text"] for c in picks) == task["script"], "SCRIPT_CHANGED")
    check(all(isinstance(i, int) and not isinstance(i, bool) and 1 <= i <= len(picks) for i in repair),
          "INVALID_REPAIR_SENTENCE")
    plan = []
    for i, cue in enumerate(picks, 1):
        check(set(cue) <= {"text", "shots", "audio"} and isinstance(cue.get("shots"), list)
              and cue["shots"], f"MISSING_SHOT:{i}")
        cuts = []
        for pick in cue["shots"]:
            check(isinstance(pick, dict) and set(pick) <= {"id", "start_s", "end_s", "weight", "speed"},
                  "INVALID_CUT")
            source = lookup["shots"].get(pick["id"])
            check(source, f"UNKNOWN_PRODUCT_SHOT:{i}")
            if task.get("material_sources"):
                selected = os.path.normcase(os.path.normpath(str(Path(task["material_dir"]) / source["source"])))
                allowed = {os.path.normcase(os.path.normpath(p)) for p in task["material_sources"]}
                check(selected in allowed, "SOURCE_NOT_ALLOWED")
            start, end = pick["start_s"], pick.get("end_s")
            check(isinstance(start, (int, float)) and math.isfinite(start)
                  and source["start_s"] <= start < source["end_s"]
                  and (end is None or isinstance(end, (int, float)) and math.isfinite(end)
                       and start < end <= source["end_s"]), f"WINDOW_OUTSIDE_SHOT:{i}")
            cuts.append(dict(source=source["source"], **{k: v for k, v in pick.items() if k != "id"}))
        plan.append({**cue, "shots": cuts})
    if previous:
        old = previous["catalog_draft"]["plan"]
        check([(c["text"], c.get("audio")) for c in old] ==
              [(c["text"], c.get("audio")) for c in plan], "CUE_OR_AUDIO_CHANGED")
        changed = {i for i, (before, after) in enumerate(zip(old, plan), 1) if before != after}
        check(changed <= set(repair), "UNDECLARED_REPAIR:" + str(sorted(changed - set(repair))))
    return dict(task, catalog_draft={"plan": plan})


def prepare(batch, tasks, repair, verify_sources):
    queue, verified = [], {}
    for task in tasks:
        rid = task["record_id"]
        lookup = read(batch / "banks" / (digest(identity(task)) + ".json"))
        picks = read(batch / "picks" / (rid + ".json"))
        last = batch / "submitted" / (rid + ".json")
        previous = read(last) if last.is_file() else None
        item = compile_plan(task, lookup, picks, previous, repair)
        if verify_sources:
            root = Path(task["material_dir"]).resolve(strict=True)
            allowed = {Path(p).resolve(strict=True) for p in task.get("material_sources", [])}
            for cue in picks:
                for cut in cue["shots"]:
                    row = lookup["shots"][cut["id"]]
                    src = (root / row["source"]).resolve(strict=True)
                    check(src.is_relative_to(root), "SOURCE_ESCAPE")
                    if allowed:
                        check(src in allowed, "SOURCE_NOT_ALLOWED")
                    if row.get("source_sha256"):
                        if src not in verified:
                            verified[src] = sha(src)
                        check(verified[src] == row["source_sha256"], "SOURCE_CHANGED:" + row["source"])
        queue.append(item)
    return queue
