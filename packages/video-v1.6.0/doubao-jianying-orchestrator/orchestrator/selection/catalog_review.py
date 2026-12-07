import json

from . import ai_editor


PROMPT = """你是第二位剪辑审片者。只看已经放到时间线上的观察记录，并考虑观众在实际句长内能看到什么。
逐项检查原文中的主张。相邻句已经上屏的前提可以和本镜的事实组成推论，不要求在一帧里再次展示前提。
使用邻句论证时只能采用本句 context_evidence 所引用的事实。区分标称、实际动作、结果、主观体验和普通展示。
检查对象、因果关系以及动作后的状态是否真的出现在切片中。若主张某种变化没有发生，要能看见相关动作后应当检查的位置和结果。观察没提到的情况保持未知。
对可感觉的比喻，符合语境的可见表现就可以支持；涉及明确条件、数量或结果时，不能靠宣传常识或字幕作证。
把限定范围和修饰词作为原主张的一部分核对。只看见其中一部分或一种状态时，保留这个观察，但不要勾选含有更大范围、多个状态或完整过程的整项主张。
同一商品的可读包装原文可以支持含义等价或更精确的标称说法，例如可读的规格单位和同一计数单位的中文称呼。仍要核对数值、范围和材质，不可把标称当实验结论。
不要推测素材表以外的画面，也不要因单个观察帧间缺信息而宣布整库没有素材。
逐项回答 targets，每项单独一条。返回 JSON {"checks":[{"id":"1/p1","unseen":[],"supported":true,"why":"简述观众看见的内容及局限"}]}。
先列出这一项尚不可确认的原词或限定范围 unseen，所有必要前提都已展示或可由引用事实推出时填空数组。
再判断该项完整原文是否得到支持 supported。id 必须照抄。"""


def _placed(row):
    segment = row.get("segment") or {}
    receipt = segment.get("ai_selection") or {}
    cuts = []
    for part in segment.get("span_parts") or ([segment] if segment else []):
        part_receipt = part.get("ai_selection") or {}
        ref = part_receipt.get("catalog_reference") or part.get("catalog_reference") or {}
        cuts.append({"source": part.get("shot_id"), "source_in": part.get("source_start"),
                     "source_out": part.get("source_end"), "facts": ref.get("facts", []),
                     **({"experiment": ref["experiment_id"], "phase": ref["phase"]} if ref.get("experiment_id") else {})})
    return {"index": row["index"], "copy": row["text"], "duration_us": row["audio_duration_us"],
            "cuts": cuts, "context_evidence": receipt.get("context_evidence") or []}


def repeated_displays(review_rows, directory):
    strip = []
    for row in review_rows:
        placed = _placed(row)
        for part, cut in enumerate(placed["cuts"], 1):
            if cut.get("experiment") and strip:
                previous = strip[-1]
                if (previous.get("experiment") == cut["experiment"] and previous.get("phase") == cut["phase"]
                        and previous["source"] == cut["source"] and previous["source_out"] == cut["source_in"]):
                    previous["source_out"] = cut["source_out"]
                    previous["copy"] += " / " + placed["copy"]
                    previous["facts"] = [*previous["facts"], *cut["facts"]]
                    continue
            strip.append({"id": f"{placed['index']}.{part}", "copy": placed["copy"], **cut})
    if len(strip) < 2:
        return []
    prompt = (
        "你是整片审片员。按时间顺序对照已选窗口中的事实，比较片头、中段和片尾，包括同一句内的多个切镜。"
        "找出不同镜头再次给观众展示相同的主体、动作和结果，且这次没有新增可见信息的位置。文件名、换手、换角度、"
        "换背景及口播措辞都不能令相同展示变成新信息。观察不到的动作不要推测。"
        "具体规格读字、数量证据、有进展的拆取过程、同一次实验的各阶段各有作用。请保留有信息的镜头。"
        "每处冗余配一对不同的镜号，keep 是更值得保留的镜头，reconsider 是要重新选择的镜头，"
        "reason 说明两处实际让观众看到了什么。没有冗余时填空数组。"
        '返回 JSON {"pairs":[{"keep":"1.1","reconsider":"5.1","reason":"两镜重复的可见内容"}]}。\n'
        + json.dumps(strip, ensure_ascii=False, separators=(",", ":"))
    )
    answer = ai_editor._call(prompt, directory / "whole-film-displays.json")
    pairs = answer.get("pairs") if isinstance(answer, dict) else None
    if not isinstance(pairs, list):
        raise ValueError("CATALOG_VISUAL_REVIEW_INVALID")
    valid_ids = {shot["id"] for shot in strip}
    pending = []
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError("CATALOG_VISUAL_REVIEW_INVALID")
        keep, reconsider, why = (pair.get(k) for k in ("keep", "reconsider", "reason"))
        if (not isinstance(keep, str) or not isinstance(reconsider, str) or keep == reconsider
                or keep not in valid_ids or reconsider not in valid_ids or not isinstance(why, str) or not why.strip()):
            raise ValueError("CATALOG_VISUAL_REVIEW_INVALID")
        pending.append({"type": "CATALOG_REPEATED_VISUAL_ACTION", "keep": keep, "reconsider": reconsider,
                        "index": int(reconsider.split(".")[0]), "message": why.strip()})
    return pending


def evaluate(review_rows, directory, *, frozen=()):
    shots = {row["index"]: _placed(row) for row in review_rows}
    proposals = {}
    for row in review_rows:
        receipt = (row.get("segment") or {}).get("ai_selection") or {}
        if row["index"] in frozen or row["status"] not in ("selected", "partial"):
            continue
        approved = set(receipt.get("supported_point_ids") or [])
        claims = {p["id"]: p["text"] for p in receipt.get("selling_points") or [] if p["id"] in approved}
        if claims:
            proposals[row["index"]] = claims
    decisions = {}
    indices = list(proposals)
    for pos in range(0, len(indices), 4):
        targets = indices[pos:pos + 4]
        neighbors = sorted({n for i in targets for n in (i-1, i, i+1) if n in shots})
        context = {"placed": [shots[i] for i in neighbors],
                   "targets": [{"id": f"{i}/{key}", "index": i, "claim": claim}
                               for i in targets for key, claim in proposals[i].items()]}
        prompt = PROMPT + "\n" + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        try:
            answer = ai_editor._call(prompt, directory / f"placed-review-{pos//4}.json")
            rows = answer.get("checks") if isinstance(answer, dict) else None
            if not isinstance(rows, list):
                raise ValueError("CATALOG_REVIEW_ROWS_INVALID")
        except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
            rows = []
            failure = str(exc)
        else:
            failure = "CATALOG_REVIEW_ROW_INVALID"
        for idx in targets:
            verified, reasons = [], []
            for key, claim in proposals[idx].items():
                matches = [r for r in rows if isinstance(r, dict) and r.get("id") == f"{idx}/{key}"]
                row = matches[0] if len(matches) == 1 else {}
                unseen, reason, supported = row.get("unseen"), row.get("why"), row.get("supported")
                if (not isinstance(unseen, list) or any(not isinstance(v, str) or not v.strip() for v in unseen)
                        or type(supported) is not bool or not isinstance(reason, str) or not reason.strip()):
                    reasons.append(f"{claim}的复核未完成：" + failure)
                    continue
                reasons.append(reason.strip())
                if supported and not unseen:
                    verified.append(claim)
            decisions[idx] = {"supports": verified, "reason": " / ".join(reasons)}
    return decisions
