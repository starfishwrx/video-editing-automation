import json
import os
from pathlib import Path

from .. import ai_editor_contract as contract
from ..runtime.file_safety import atomic_write_text, file_lock
from ..selection import ai_editor
from . import evidence_store, material_cache, source_library, vision_analyzer

SCHEMA = "source-window-catalog-v1"
FILENAME = "material_catalog.json"
PROMPT = """你在做原片入库。每格是同一镜头按源时间排列的一帧。只描述你能辨认的画面。
给出多条独立可检索的事实，可分别记录静态展示、动作的多个阶段，以及在同一物体上连贯可见的一组变化。
记录主体、机位、景别、手与产品的相对位置，初始条件、动作、结果、是否遮挡、对象是否始终能跟踪。
相似包装、拆包和取出镜头要写出区分细节。空景和半截动作也记录。包装文字只放在 label 字段，且只说明标称。数字、材质、性能和帧间因果看不清就写明。
动作事实加 action_complete 布尔字段。看到有效动作及其结果才填 true，并让首尾定位到开始动作与结果可辨的画面。仅有起手、等待、动作未做完或末尾结果不可见时填 false。静态展示和已经完成后的结果特写省略这个字段。拆包要看见封边分开与袋口打开，取出要看见物品确实离开包装。
只输出 JSON {"facts":[{"first":1,"last":2,"view":"主体、角度、构图","before":"可见初态",
"action":"可见动作或静止状态","after":"可见结果","continuity":"是否能看到同一对象和过程","limits":"遮挡、模糊或无法确认的细节",
"confidence":0.8,"label":"该段末格逐字可读的原文或空字符串"}],"unknown":"整组仍不清楚的内容","inspect":[{"first":1,"last":2}]}。
first/last 是这条事实成立所需的首尾格序号（从1开始，含首尾），短暂变化分别记录。一条只在末尾成立的结果不能归给整个镜头。
遇到快速拉动、取出、物体变化或遮挡使帧间缺少阶段时，在 inspect 中给出需要加密的相邻格范围。无须补看用空数组。
不清楚的项用空字符串。完全看不清时允许 facts 为空并说明原因。不要推断用途或编写广告。"""


def is_table(data):
    return isinstance(data, dict) and data.get("schema") == SCHEMA


def reviewed_product(manifest, base):
    """Reuse the published table only when it covers this exact authorized pool."""
    product = manifest.get("product")
    allowed = manifest.get("material_sources")
    directory = source_library.root()
    if (directory is None or not isinstance(product, str) or not product or product in {".", ".."}
            or any(c in product for c in "/\\:") or not isinstance(allowed, list) or not allowed):
        return None
    folder = directory / "products" / product
    try:
        current = json.loads((folder / "current.json").read_text(encoding="utf-8-sig"))
        name = current["file"]
        if not isinstance(name, str) or Path(name).name != name or name != current["catalog_id"] + ".json":
            return None
        table = json.loads((folder / name).read_text(encoding="utf-8-sig"))
        if (not is_table(table) or table.get("catalog_id") != current["catalog_id"]
                or not table.get("selling_point_annotations")):
            return None
        if any(manifest.get(k) and manifest[k] != table.get("product", {}).get(k)
               for k in ("product", "sku", "product_id", "product_key")):
            return None
        def normalized(paths):
            return {os.path.normcase(os.path.abspath(base / str(p))) for p in paths}
        if normalized(allowed) != normalized(shot["video"] for shot in table["shots"]):
            return None
        validate(table)
    except (KeyError, ValueError, TypeError, OSError):
        return None
    return table


def _facts(answer, times, end_us, labels):
    raw = answer.get("facts")
    unknown = answer.get("unknown")
    if not isinstance(unknown, str) or not isinstance(raw, list) or not (raw or unknown.strip()):
        raise ValueError("CATALOG_OBSERVATION_INCOMPLETE")
    facts = []
    for fact in raw:
        first, last = fact["first"], fact["last"]
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(times):
            raise ValueError("CATALOG_FRAME_REFERENCE_INVALID")
        detail = {k: fact[k].strip() for k in ("view", "before", "action", "after", "continuity", "limits", "label")
                  if isinstance(fact.get(k), str)}
        confidence = fact.get("confidence")
        if type(confidence) not in (float, int) or not 0 < confidence <= 1:
            raise ValueError("CATALOG_CONFIDENCE_INVALID")
        if len(detail) != 7 or not (detail["view"] or detail["action"]):
            raise ValueError("CATALOG_FACT_INCOMPLETE")
        if "action_complete" in fact:
            if type(fact["action_complete"]) is not bool:
                raise ValueError("CATALOG_ACTION_COMPLETION_INVALID")
            detail["action_complete"] = fact["action_complete"]
        if detail["label"] and detail["label"] not in labels:
            detail["limits"] = (detail["limits"] + " 包装文字未获得高清复核。").strip()
            detail["label"] = ""
        facts.append({**detail, "confidence": confidence, "start_us": times[first-1], "last_frame_us": times[last-1],
                      "end_us": min(end_us, times[last-1] + 1)})
    return facts, unknown


def observation_route():
    cfg = (vision_analyzer._qwen_settings() if vision_analyzer._vision_transport() == "qwen"
           else vision_analyzer._text_settings() or vision_analyzer._volc_settings())
    return {"model": cfg["model"], "endpoint": cfg["base_url"], "sampling": "decoded-pts-16-overlap-refine-v2"}


def _inspect(shot, dest, start_us, end_us, name, labels, *, refine=False):
    facts, unknown = [], []
    sample = {**shot, "_paper_claim_pts": True, "source_start": start_us / 1e6, "source_end": end_us / 1e6}
    view = ai_editor._review_media(sample, dest, dense=True, fit=True)
    times = [round(t * 1e6) for t in view["times"]]
    if not times or times != sorted(set(times)) or not start_us <= times[0] <= times[-1] < end_us:
        raise ValueError("CATALOG_DECODED_FRAMES_INVALID")
    prompt = PROMPT + "\n格序与原片微秒 " + json.dumps(list(enumerate(times, 1)))
    if refine:
        prompt += "\n这是加密帧。仍看不清的内容写入 unknown，本轮无需再请求加密。"
    for attempt in range(2):
        answer = ai_editor._call(prompt, dest / f"observe-{name}-{attempt}.json", Path(view["sheet"]))
        try:
            items, gaps = _facts(answer, times, end_us, labels)
            ranges = []
            for r in [] if refine else answer.get("inspect", []):
                i, j = r["first"], r["last"]
                if type(i) is not int or type(j) is not int or not 1 <= i < j <= len(times):
                    raise ValueError("CATALOG_REFINE_RANGE_INVALID")
                ranges.append((times[i-1], min(end_us, times[j-1] + 1)))
            break
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            if attempt:
                raise
            prompt += "\n请修正字段与格序：" + str(exc)
    for item in items:
        if item["label"]:
            point = times.index(item["last_frame_us"])
            read = ai_editor._call('逐字抄录这张图片上确实能读清的包装文字。返回 JSON {"text":["原文"]}。看不清用空数组。',
                dest / f"label-{name}-{point}.json", Path(view["frames"][point]["path"]))
            lines = read.get("text")
            if not isinstance(lines, list) or not any(isinstance(t,str) and item["label"] in t for t in lines):
                item["label"] = ""
                item["limits"] = (item["limits"] + " 此时刻包装文字未确认。").strip()
        if any(item["start_us"] < end and start < item["end_us"] for start, end in ranges):
            unknown.append({"start_us": item["start_us"], "end_us": item["end_us"],
                            "description": "粗采样动作已请求逐帧核实，具体变化见加密记录。"})
        else:
            facts.append(item)
    if gaps:
        unknown.append({"start_us": start_us, "end_us": end_us, "description": gaps})
    return facts, unknown, sorted(set(ranges))



def _observe(shot, cache, model):
    signature = contract.source_identity(shot["video"])
    sha = evidence_store.identity(shot["video"])
    if any(shot.get(k) and shot[k] != sha for k in ("prepared_source_sha256", "source_sha256")):
        raise ValueError("CATALOG_SOURCE_CHANGED")
    lo, hi = (round(float(shot[k]) * 1e6) for k in ("source_start", "source_end"))
    previous = source_library.lookup(sha, lo, hi)
    if previous is not None:
        return {"shot_id": shot["shot_id"], "video": signature["path"], "source_identity": signature,
                "source_sha256": sha, "source_start": lo / 1e6, "source_end": hi / 1e6,
                "status": "ready_for_matching", "overview": shot.get("description") or "", **previous}
    labels = shot.get("text_agreed") or []
    key = contract.digest([SCHEMA, PROMPT, model, sha, lo, hi, labels])
    dest = cache / key
    with file_lock(dest, timeout=7200):
        saved = material_cache._read(dest / "facts.json")
        if saved is None:
            dest.mkdir(parents=True, exist_ok=True)
            if lo < 0 or hi <= lo:
                raise ValueError("CATALOG_SOURCE_WINDOW_INVALID")
            facts, unknown = [], []
            step = 6_000_000
            for n, left in enumerate(range(lo, hi, step)):
                right = min(left + step + 1_000_000, hi)
                items, gaps, refine = _inspect(shot, dest, left, right, str(n), labels)
                facts.extend(items)
                unknown.extend(gaps)
                for k, (a, b) in enumerate(refine):
                    items, gaps, _ = _inspect(shot, dest, a, b, f"{n}-detail-{k}", labels, refine=True)
                    facts.extend(items)
                    unknown.extend(gaps)
                if right == hi:
                    break
            saved = {"facts": facts, "unknown": unknown}
            if signature != contract.source_identity(shot["video"]) or sha != evidence_store.identity(shot["video"]):
                raise ValueError("CATALOG_SOURCE_CHANGED")
            material_cache._save(dest / "facts.json", saved)
    return {"shot_id": shot["shot_id"], "video": signature["path"], "source_identity": signature, "source_sha256": sha,
            "source_start": lo / 1e6, "source_end": hi / 1e6, "status": "ready_for_matching",
            "overview": shot.get("description") or "", **saved}


def publish(analysis, directory, material_input):
    rows, pending = [], list(analysis.get("issues") or [])
    if not analysis.get("shots"):
        pending.extend(analysis.get("pending_items") or [{"type": "CATALOG_NO_SHOTS"}])
    model = observation_route()
    cache = material_cache.cache_root(directory) / "catalog"
    for shot in analysis.get("shots") or []:
        try:
            rows.append(_observe(shot, cache, model))
        except (ValueError, KeyError, TypeError, OSError, TimeoutError, RuntimeError) as exc:
            pending.append({"type": "CATALOG_INGEST_PENDING", "shot_id": shot.get("shot_id"), "message": str(exc)})
            rows.append({k: shot.get(k) for k in ("shot_id", "video", "source_start", "source_end")} |
                        {"status": "pending_analysis", "facts": [], "unknown": [], "overview": ""})
    table = {"schema": SCHEMA, "observation_model": model["model"], "observation_protocol": model, "sources": analysis.get("sources", []),
             "product": {k: material_input[k] for k in ("product", "sku", "product_key", "product_id") if material_input.get(k)},
             "shots": rows, "ok": bool(rows) and not pending, "pending_items": pending}
    table["catalog_id"] = contract.digest(table)
    atomic_write_text(directory / FILENAME, json.dumps(table, ensure_ascii=False, indent=2))
    if not pending:
        source_library.remember_complete(analysis.get("shots") or [], rows)
    return table


def combine_sources(known, fresh, directory, material_input):
    result = dict(fresh or {"schema": SCHEMA, "ok": True, "pending_items": [],
                      "product": {k: material_input[k] for k in ("product", "sku", "product_key", "product_id") if material_input.get(k)},
                      "observation_model": "as recorded in source library", "observation_protocol": {"mode": "source_library"}})
    result.pop("catalog_id", None)
    result["shots"] = [*known, *result.get("shots", [])]
    result["sources"] = list(dict.fromkeys([s["video"] for s in known] + list(result.get("sources", []))))
    result["reused_source_count"] = len({s["video"] for s in known})
    result["catalog_id"] = contract.digest(result)
    if result["ok"]:
        validate(result)
    atomic_write_text(directory / FILENAME, json.dumps(result, ensure_ascii=False, indent=2))
    return result


def validate(table):
    if not is_table(table) or table.get("ok") is not True or table.get("pending_items"):
        raise ValueError("CATALOG_INGEST_REQUIRED")
    if contract.digest({k: v for k, v in table.items() if k != "catalog_id"}) != table.get("catalog_id"):
        raise ValueError("CATALOG_CHANGED")
    shots = table["shots"]
    if not shots or len({r["shot_id"] for r in shots}) != len(shots):
        raise ValueError("CATALOG_SHOT_IDS_INVALID")
    for row in shots:
        lo, hi = (round(float(row[k]) * 1e6) for k in ("source_start", "source_end"))
        if not (0 <= lo < hi and row["source_identity"]["path"] == row["video"] and row["source_sha256"]
                and row["status"] == "ready_for_matching" and isinstance(row["facts"], list)
                and (row["facts"] or row["unknown"])):
            raise ValueError("CATALOG_SHOT_INVALID")
        for fact in row["facts"]:
            if not lo <= fact["start_us"] <= fact["last_frame_us"] < fact["end_us"] <= hi:
                raise ValueError("CATALOG_FACT_WINDOW_INVALID")
            if "action_complete" in fact and type(fact["action_complete"]) is not bool:
                raise ValueError("CATALOG_ACTION_COMPLETION_INVALID")
    records = [g for g in table.get("experiment_groups", []) if g.get("status") == "verified"]
    if records:
        from ..policy.catalog_points import verified_phases
        if len({g["id"] for g in records}) != len(records):
            raise ValueError("CATALOG_EXPERIMENT_IDS_INVALID")
        by_source = {}
        for shot in shots:
            key = (shot["video"], shot["source_sha256"])
            by_source[key] = max(by_source.get(key, 0), round(shot["source_end"] * 1_000_000))
        for group in records:
            if group["product"] != table.get("product", {}).get("product"):
                raise ValueError("CATALOG_EXPERIMENT_PRODUCT_INVALID")
            for p in verified_phases(group):
                if p["end_us"] > by_source.get((p["source_path"], p["source_sha256"]), 0):
                    raise ValueError("CATALOG_EXPERIMENT_PHASE_OUTSIDE_SOURCE")
