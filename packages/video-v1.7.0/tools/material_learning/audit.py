"""Private coverage and links to original QC. No raw conversation text in reports."""
import collections
import json
from .store import uid


def summarize(db):
    groups = {}
    for row in db.execute("""SELECT product_key,category,product,sku,count(distinct sha) AS sources
                              FROM product_source GROUP BY product_key ORDER BY category,product,sku"""):
        groups[row["product_key"]] = {**dict(row), "facts": {}, "orders": set(),
                                     "qc": collections.Counter(), "changes": collections.Counter(),
                                     "first": None, "last": None}
    for key, kind, n in db.execute("SELECT product_key,kind,count(*) FROM clip_fact GROUP BY product_key,kind"):
        if key in groups:
            groups[key]["facts"][kind] = n
    by_id, seen, examples = {}, {}, {}
    shared = collections.defaultdict(set)
    for r in db.execute("SELECT * FROM feedback_event WHERE kind='cut_qc' ORDER BY recorded,id"):
        info = json.loads(r["detail"])
        key = uid(*info["key"])
        if key not in groups:
            groups[key] = dict(zip(("category","product","sku"), info["key"]),
                               product_key=key, sources=0, facts={}, orders=set(),
                               qc=collections.Counter(), changes=collections.Counter(), first=None, last=None)
        g = groups[key]
        g["orders"].add(r["record"])
        g["qc"][r["verdict"]] += 1
        if g["first"] is None:
            g["first"] = r["recorded"]
        g["last"] = r["recorded"]
        item = {k:r[k] for k in ("id","record","idx","sentence","verdict","recorded","origin")}
        item.update(product_key=key, windows=info["windows"], video_sha256=info.get("video_sha256"))
        by_id[r["id"]] = item
        if r["verdict"] == "PASS" and len(info["windows"]) == 1:
            token = (key, *info["windows"][0][:3])
            for kind, identity in (("source", token[:2]), ("window", token)):
                first = seen.setdefault(identity, item)
                if first["record"] != item["record"]:
                    shared[kind].add(identity)
                    examples.setdefault(kind + "_in_two_orders", [first, item])
    for kind, detail in db.execute("SELECT verdict,detail FROM feedback_event WHERE kind='revision' ORDER BY recorded,id"):
        info = json.loads(detail)
        a, b = (by_id[info[k]] for k in ("left", "right"))
        if a["product_key"] != b["product_key"]:
            continue
        groups[a["product_key"]]["changes"][kind] += 1
        if kind == "same_window" and a["video_sha256"] and a["video_sha256"] == b["video_sha256"]:
            examples.setdefault("same_video_conflict", [a,b])
        if kind == "recut" and a["verdict"] == "FAIL" and b["verdict"] == "PASS":
            examples.setdefault("recut_fail_pass", [a,b])
    for g in groups.values():
        g["orders"] = len(g["orders"])
    return {"time_basis":"file_mtime_proxy", "causal_inference":False,
            "cross_order_single_pass":{k:len(shared[k]) for k in ("source","window")},
            "products":list(groups.values()), "examples":examples}
