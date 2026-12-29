"""Advisory retrieval. A ranked window is never a QC decision."""
import collections
import hashlib
import json
from pathlib import Path
import re

from .store import digest, scope, uid

ACTIONS = {
    "吸收": "吸水|吸收|瞬吸|吸液", "倒液": "倒水|倒液|倒入|倾倒|注入",
    "提纸": "提纸|揭开|提起|拿起纸|揭起", "反渗": "反渗|回渗|干爽|纸面干",
    "拉伸": "腰围|腰口|拉伸|弹力|弹性|拉扯", "侧漏": "侧漏|护围|防漏|腿口",
    "打湿": "打湿|浸湿|湿水|干湿|冲水|沾水", "擦拭": "擦拭|擦除|擦净|擦水|擦干|擦掉",
    "揉搓": "揉搓|耐搓|搓揉|不掉屑", "抽取": "抽出|抽取|抽纸巾|抽一张",
    "展开": "展开|打开巾|尺寸|大张|面积", "包装": "包装|规格|标注|片装|抽装",
    "展示": "展示|陈列|囤货|摆放|堆叠", "触感": "柔软|触感|抚摸|按压|摸起来",
}


def tags(text):
    return {k for k, v in ACTIONS.items() if re.search(v, text)}


def visible(desc):
    try:
        parsed = json.loads(desc)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        desc = "。".join(str(parsed[k]) for k in ("action", "after", "description", "observation", "result")
                        if parsed.get(k))
    return "。".join(s for s in re.split(r"[。；;！\n]", desc)
                     if not re.search(r"无[法从]|未[能见看发现显呈确]|没有|不可见|不清|不确定|看不到|缺少|疑似|没拍|遮挡", s))


def grams(text):
    s = re.sub(r"[^\w]", "", text.casefold())
    return {s[i:i + 2] for i in range(len(s) - 1)}


def learn(db):
    # 品类建议仅来自多款已复核的独立证据，不把单句批复直接推广。
    votes = collections.defaultdict(set)
    for cat, product, text, desc in db.execute("""
            SELECT distinct p.category,f.product_key,c.claim,f.description FROM claim_evidence c
            JOIN clip_fact f ON c.fact=f.id JOIN product_source p
            ON p.product_key=f.product_key AND p.sha=f.sha
            WHERE c.outcome='prior_pass'"""):
        for cue in tags(text):
            for action in tags(visible(desc)) & {cue}:
                votes[cat, cue, action].add(product)
    db.execute("DELETE FROM category_hint")
    for (cat, cue, action), products in votes.items():
        if len(products) >= 2:
            db.execute("INSERT INTO category_hint VALUES(?,?,?,?,?)",
                       (cat, cue, action, len(products), uid(sorted(products))))


def hints(db, category, text):
    selected = tags(text)
    return sorted({r["action"] for r in db.execute(
        "SELECT * FROM category_hint WHERE category=?", (category,)) if r["cue"] in selected})


def allowed(task):
    # 仅核对本单点名文件，不枚举素材目录。
    paths = task.get("material_sources") or [shot["source"]
        for row in (task.get("catalog_draft") or {}).get("plan", []) for shot in row.get("shots", [])]
    if not paths:
        raise ValueError("NAMED_SOURCES_REQUIRED")
    if isinstance(paths, str):
        raise ValueError("EXPECTED_SOURCE_LIST")
    directory = task.get("material_dir")
    root = Path(directory).resolve() if directory else None
    result = {}
    for name in paths:
        path = Path(name)
        if root:
            path = (root / path).resolve()
            if not path.is_relative_to(root):
                raise ValueError("OUTSIDE_PRODUCT")
        if not path.is_absolute() or not path.is_file():
            raise ValueError("SOURCE_NOT_FOUND")
        with path.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        result[sha] = str(path)
    return result


class CandidatePool:
    """只在当前订单内复用解析结果，避免每一句重新扫描同款事实。"""

    def __init__(self, db, task, sources):
        self.key = scope(task)
        self.sources = dict(sources)
        self.rows = []
        self.index = collections.defaultdict(set)
        product = uid(*self.key)
        for sha in self.sources:
            digest(sha)
        for r in db.execute("""
              SELECT f.*, c.outcome,c.claim FROM clip_fact f
              LEFT JOIN claim_evidence c ON f.id=c.fact WHERE f.product_key=?
              AND EXISTS (SELECT 1 FROM product_source p WHERE p.product_key=f.product_key AND p.sha=f.sha)
              ORDER BY f.id""", (product,)):
            if r["sha"] not in sources:
                continue
            observed = visible(r["description"])
            found, pairs = tags(observed), grams(observed)
            i = len(self.rows)
            self.rows.append((r, found, pairs))
            for key in found | pairs:
                self.index[key].add(i)
            if r["outcome"] in ("mismatch", "conflict"):
                self.index[("conflict", r["claim"])].add(i)

    def select(self, text, wanted, words):
        ids = set(self.index.get(("conflict", text), ()))
        for k in wanted or words:
            ids.update(self.index.get(k, ()))
        for i in sorted(ids):
            yield self.rows[i]


def scan(db, product, sources):
    for sha in sources:
        digest(sha)
        if not db.execute("SELECT 1 FROM product_source WHERE product_key=? AND sha=?",
                          (product, sha)).fetchone():
            continue
        for r in db.execute("""
              SELECT f.*, c.outcome,c.claim FROM clip_fact f
              LEFT JOIN claim_evidence c ON f.id=c.fact WHERE product_key=? AND sha=?
              ORDER BY f.id""", (product, sha)):
            observed = visible(r["description"])
            yield r, tags(observed), grams(observed)


def candidates(db, task, sources, text, *, used=(), duration_us=0, blocked=(), pool=None):
    key = scope(task)
    product = uid(*key)
    wanted, words = tags(text), grams(text)
    preferred = set(hints(db, key[0], text))
    results = {}
    if pool and (pool.key != key or pool.sources != sources):
        raise ValueError("CANDIDATE_SCOPE_CHANGED")
    rows = pool.select(text, wanted, words) if pool else scan(db, product, sources)
    negative = set()
    for r, found, pairs in rows:
        sha = r["sha"]
        if sha in blocked:
            continue
        name = sources[sha]
        desc = r["description"]
        exact = r["claim"] == text
        if exact and r["outcome"] in ("mismatch", "conflict"):
            negative.add((sha, r["start_us"], r["end_us"]))
            continue
        support = len(wanted & found)
        common = len(words & pairs)
        if not (support or common) or (wanted and not support):
            continue
        score = 8 * support + min(5, common) + len(preferred & found)
        if exact and r["outcome"] in ("prior_pass", "human_support"):
            score += 15 if r["outcome"] == "human_support" else 10
        if r["kind"] == "label":
            continue
        score -= 3 * (sha in used)
        score -= 2 * (r["end_us"] - r["start_us"] < duration_us)
        score += bool(r["experiment"])
        if score <= 0:
            continue
        window = (sha, r["start_us"], r["end_us"])
        if window in results and results[window]["score"] >= score:
            continue
        results[window] = dict(source=name, sha=sha, start_us=r["start_us"], end_us=r["end_us"],
                               score=score, tags=sorted(wanted & found), missing=sorted(wanted - found),
                               experiment=r["experiment"], fact=r["id"], kind=r["kind"],
                               observation=desc, prior=r["outcome"] if exact else None)
    for window in negative:
        if window in results:
            results[window].update(score=0, prior="conflict", tags=[], missing=sorted(wanted))
    ordered = sorted(results.values(), key=lambda r: (-r["score"], r["fact"]))
    unique, tail, seen = [], [], set()
    for r in ordered:
        (tail if r["sha"] in seen or not r["score"] else unique).append(r)
        seen.add(r["sha"])
    ordered = unique[:3] + sorted(unique[3:] + tail, key=lambda r: (-r["score"], r["fact"]))
    top = [x for x in ordered[:3] if x["score"]]
    return {"text": text, "status": "REVIEW_REQUIRED" if top else "NO_INDEX_HIT",
            "look_for": sorted(wanted | preferred), "first": top, "remaining": ordered[len(top):]}


def suggest(db, task):
    scope(task)
    sources = allowed(task)
    lines = task.get("cues") or (task.get("catalog_draft") or {}).get("plan") or [
        {"text": x} for x in re.split(r"(?<=[。！？；\n])", task["script"]) if x.strip()]
    pool = CandidatePool(db, task, sources)
    result = [candidates(db, task, sources, row["text"], pool=pool, used=row.get("used_sha", ()),
                         duration_us=row.get("duration_us", 0), blocked=row.get("blocked_sha", ())) for row in lines]
    return {"record_id": task["record_id"], "formal_delivery_authorized": False,
            "mode": "ADVISORY_ONLY", "sentences": result}
