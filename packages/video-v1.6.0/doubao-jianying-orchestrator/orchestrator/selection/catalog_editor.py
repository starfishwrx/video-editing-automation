import json
from pathlib import Path

from .. import ai_editor_contract as contract, rulepack
from ..runtime.file_safety import atomic_write_text
from ..policy import catalog_points, continuity, sentence_visuals
from ..vision import window_catalog
from . import ai_editor, catalog_experiments, catalog_planning, edit_history, shot_analyzer, shot_notes, timing_contract

NARRATION_ALIGNMENT = (
    "先按口播顺序判断每句此刻要让观众看到什么。在真实句长内，优先让主体、动作或结果随这句话出现。"
    "同等可行的镜头，优先选关键内容更早看清、在屏时间足够的。邻镜可补充推论前提。"
    "动作从有效起点留到可辨结果，去掉等待和无效起手。只讲包装或密封时优先展示正面或小包封边，不插准备拆包的镜头。"
    "已有镜头贴合原句时优先保留；若改选，说明本句此时新增了什么可见信息。"
    "按整条片从头到尾比较每次切换。不同文件、角度或背景也可能重复同一主体、动作和结果。"
    "几句共说一个意思时，可延续同一动作的下一阶段。优先给观众新的可见信息；保留必要的标称、数量和实验全程。"
    "后句没有新卖点时可承接清楚结果，不能把动作结束后的反复停留当作推进。"
    "口播开始讲新对象、参数或操作时及时呈现，不按句长比例延后换镜；同画面已有对应信息则无需切换。"
    "参数须留足辨认时间，再按语义接使用或商品展示，不统一镜头秒数或镜头数量。"
)

DIRECTIONS = NARRATION_ALIGNMENT + "\n" + """你是短视频剪辑员。只依据提供的素材事实、原文、真实句长和候选窗口进行完整编排。
逐句看前后文和已经选定的画面：普通介绍或衔接可以用贴切的商品展示；卖点必须区分画面直接支持、依赖上下文、部分支持和仅展示。
静态包装标称只能支持该标称，不能当成实验结果；动作及实验应保留必要条件、过程与结果。不同来源不能仅凭相似画面假定是同一次实验。
证据可以来自相邻句实际选中的画面。上下文依赖须明确列出相邻句索引及该句实际选中的事实ID，不得引用未选入邻句真实窗口的事实。
参考全文决定哪些事实共同表达含义。借用前提时，本句仍应展示与当前口播相符的对象、动作或结果。画面未覆盖的内容要留在审片记录里。
每句候选option_id已由原生窗口求解器检查；一次多镜需将audio_us分配给多个候选，总和必须等于本句audio_us，每段仍须包含全部引用事实及末帧。
使用整数claim序号表明各段支持哪些已冻结卖点；未覆盖项自动保留为缺口。无需证明的展示镜，supports为空；卖点毫无依据时用illustration而非声称证明。
返回 JSON {"rows":[{"index":1,"kind":"沿用输入类型","relation":"direct|context|partial|illustration|gap","reason":"具体画面与依据",
"context_evidence":[{"index":2,"fact_ids":["相邻句已选事实ID"]}],
"parts":[{"option_id":"本句候选ID","claim_indices":[1],"audio_us":1000000}]}]}。
每句一个决策，原文、索引和类型不可变。gap的parts为空；illustration不支持任何claim，所有未证明claim都保持缺口。
同一候选中多条事实各自在该窗内可见，但它们之间未观察的时间不能当成连续动作或因果过程。整片尽量避免重复已占用源窗，有限的实证画面优先于可替换的普通展示。可多段配一句；候选为partial-only时只能作为多镜的一部分，实际分配时长与完整证据会再次求解。"""

def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


BRIEF_RULES = (
    "按语境判断每句的沟通目的：普通衔接、号召或产品介绍可用 hook 或 product_intro，"
    "明确规格、性能、数字、比较或其他客观承诺应使用 selling_point，问句也不例外。"
    "把泛化品牌赞语、个人好恶及未给出用量或频次的囤货感叹当作口播语境；"
    "同一句另有明确的规格、实物数量、赠品或实测结果时，仍逐字保留这些可核对的卖点。"
    "selling_point 必须有一个或多个 claims；hook 和 product_intro 的 claims 必须是空数组。"
    "每项 claim 必须是本句原文中连续出现的非空原词，不得重复、改写或遗漏关键条件和结果。"
    "分开可独立展示的卖点，同一实验证明所需条件及结果保留在一起。不要按单一词语机械分类。"
    '返回 JSON {"lines":[{"index":1,"kind":"selling_point|hook|product_intro","claims":["原文中的连续词句"]}]}。'
)


def expand_waist_refill_indices(segments, wanted, table):
    if not catalog_planning.waist_sources(table):
        return wanted
    affected = set(wanted)
    lines = [{"index": i, "text": segment["text"], "approved_visual": segment.get("approved_visual")}
             for i, segment in enumerate(segments, 1)]
    for group in catalog_points.set_visual_focus(lines, continuity.MAX_MEMBERS):
        indices = group["indices"]
        if lines[indices[0] - 1].get("visual_focus") == "waist_elasticity" and affected.intersection(indices):
            affected.update(indices)
    return sorted(affected)


def _brief_row_issue(entry, line):
    if not isinstance(entry, dict) or type(entry.get("index")) is not int or entry["index"] != line["index"]:
        return "INDEX_OR_ROW_INVALID"
    kind, claims = entry.get("kind"), entry.get("claims")
    if not isinstance(kind, str) or kind not in contract.KINDS or not isinstance(claims, list):
        return "KIND_OR_CLAIMS_INVALID"
    if any(not isinstance(c, str) or not c.strip() or c not in line["text"] for c in claims):
        return "CLAIM_NOT_LITERAL"
    if len(set(claims)) != len(claims):
        return "DUPLICATE_CLAIMS"
    if (kind == "selling_point") != bool(claims):
        return "KIND_CLAIMS_CONFLICT"
    return None


def _valid_claim_judgments(row, previous):
    if not previous:
        return True
    judgments = row.get("claim_judgments")
    if not isinstance(judgments, list) or len(judgments) != len(previous):
        return False
    for number, (judgment, claim) in enumerate(zip(judgments, previous), 1):
        if (not isinstance(judgment, dict) or type(judgment.get("index")) is not int
                or judgment["index"] != number or not isinstance(judgment.get("type"), str)
                or judgment["type"] not in {"objective", "context"}
                or not isinstance(judgment.get("reason"), str) or not judgment["reason"].strip()):
            return False
        if judgment["type"] == "objective" and claim not in row["claims"]:
            return False
    return True


def _bind_top_level_judgments(response, repairs):
    rows = response.get("lines") if isinstance(response, dict) else None
    if not isinstance(rows, list):
        return None
    if "claim_judgments" not in response:
        return rows
    judgments = response["claim_judgments"]
    if not isinstance(judgments, list):
        return None
    specs = {item["index"]: item for item in repairs}
    grouped = {}
    for judgment in judgments:
        if not isinstance(judgment, dict) or type(judgment.get("index")) is not int:
            return None
        sentence_index = judgment["index"]
        if sentence_index not in specs:
            return None
        count = len(specs[sentence_index]["previous_literal_claims"])
        number = judgment.get("claim_index", 1 if count == 1 else None)
        if type(number) is not int or not 1 <= number <= count:
            return None
        grouped.setdefault(sentence_index, []).append({"index": number,
            "type": judgment.get("type"), "reason": judgment.get("reason")})
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        group = grouped.get(row.get("index"))
        if group is not None and "claim_judgments" in row:
            return None
        result.append({**row, "claim_judgments": sorted(group, key=lambda x: x["index"])}
                      if group is not None else row)
    return result


def _brief_lines(brief, lines, calls):
    rows = brief.get("lines") if isinstance(brief, dict) else None
    rows = rows if isinstance(rows, list) else []
    expected = {line["index"]: line for line in lines}
    by_index = {index: [] for index in expected}
    unbound = []
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        if type(index) is int and index in by_index:
            by_index[index].append(row)
        else:
            unbound.append(row)
    accepted, repairs, normalized = {}, [], []
    for line in lines:
        candidates = by_index[line["index"]]
        approval = line.get("approved_visual") or {}
        if approval.get("sentence_kind") == "hook":
            accepted[line["index"]] = {"index": line["index"], "kind": "hook", "claims": []}
            normalized.append({"index": line["index"], "previous": candidates,
                               "new_kind": "hook", "claims": [], "approval": approval,
                               "reason": "本单已批准无卖点钩子；指定画面仍须独立复核"})
            continue
        issue = ("MISSING_OR_DUPLICATE_INDEX" if len(candidates) != 1
                 else _brief_row_issue(candidates[0], line))
        if not issue:
            accepted[line["index"]] = candidates[0]
            continue
        if (issue == "KIND_CLAIMS_CONFLICT" and len(candidates) == 1
                and candidates[0]["kind"] == "product_intro" and candidates[0]["claims"]):
            previous = candidates[0]
            accepted[line["index"]] = {**previous, "kind": "selling_point"}
            normalized.append({"index": line["index"], "original_kind": "product_intro",
                               "new_kind": "selling_point", "claims": list(previous["claims"]),
                               "reason": "商品介绍含逐字卖点，按卖点要求匹配及独立质检"})
            continue
        keep = []
        for candidate in candidates:
            claims = candidate.get("claims") if isinstance(candidate, dict) else None
            for claim in claims if isinstance(claims, list) else []:
                if isinstance(claim, str) and claim.strip() and claim in line["text"] and claim not in keep:
                    keep.append(claim)
        repairs.append({"index": line["index"], "text": line["text"], "issue": issue,
                        "previous": candidates, "previous_literal_claims": keep})
    response = None
    if repairs or unbound:
        prompt = ("只修复下列不合规句子的分类；其他句已有合法结果，不要重新输出或修改。"
                  + BRIEF_RULES + "对 previous_literal_claims 逐项判断：具体规格、性能、数量、"
                  "条件、比较、结果和可验证承诺是 objective，必须在 claims 中逐字保留；"
                  "纯号召、主观感受或背景上下文是 context，可不放入 claims。"
                  "不能因为画面难以证明就把客观卖点当成上下文。每项都须返回原数组从1开始的序号、"
                  '类型和具体理由："claim_judgments":[{"index":1,"type":"objective|context","reason":"判断理由"}]。'
                  "无匹配原句的多余行不能作为任何句的结论。只返回待修复 index，数量和顺序与待修复列表一致。\n"
                  + _json({"script_context": lines, "repairs": repairs, "unbound_rows": unbound}))
        response = ai_editor._call(prompt, calls / "script-repair-1.json")
        repaired = _bind_top_level_judgments(response, repairs)
        if (not isinstance(repaired, list) or len(repaired) != len(repairs)
                or any(_brief_row_issue(row, expected[spec["index"]])
                       or not _valid_claim_judgments(row, spec["previous_literal_claims"])
                       for row, spec in zip(repaired, repairs))):
            raise ValueError("CATALOG_BRIEF_INVALID_AFTER_REPAIR")
        accepted.update({row["index"]: row for row in repaired})
    resolved = [accepted[line["index"]] for line in lines]
    if repairs or unbound or normalized:
        atomic_write_text(calls / "script-resolved.json", _json({"lines": resolved,
            "normalized": normalized, "repaired_indices": [row["index"] for row in repairs],
            "repair_inputs": repairs, "repair_response": response, "unbound_rows": unbound}))
    return resolved


def _inventory(table, history, display_sources):
    rows, evidence = [], {}
    unread_source_notes = dict(table.get("source_readable_text") or {})
    annotations = table.get("selling_point_annotations", {}).get("by_source", {})
    for shot in table["shots"]:
        sid = shot["shot_id"]
        facts = []
        for n, fact in enumerate(shot["facts"], 1):
            fid = f"{sid}/{n}"
            evidence[fid] = (shot, fact)
            facts.append({"id": fid, **fact})
        overview = shot["overview"]
        folder_labels = annotations.get(shot["video"], {}).get("manual_folders", [])
        if folder_labels:
            overview += " 人工检索分类：" + "、".join(folder_labels) + "。画面能否支持口播仍以本窗事实为准。"
        note = unread_source_notes.pop(shot.get("source_sha256"), None)
        if note and note.get("text"):
            overview += " 原片级检索提示（已读到，但具体时刻未知）：" + "、".join(note["text"]) + "。本窗可读文字须有带时点的独立事实。"
        rows.append({"shot": sid, "window_s": [shot["source_start"], shot["source_end"]], "overview": overview,
                     "facts": facts, "unknown": shot["unknown"], "prior_uses": history.get(sid, [])})
        if sid in display_sources:
            rows[-1]["display_source"] = contract.digest(display_sources[sid])[:16]
    return rows, evidence


def _menu(rows, context, directory):
    if len(_json(rows)) <= 55000:
        return rows
    entries = [{k: row[k] for k in ("shot", "window_s", "unknown", "overview", "prior_uses", "display_source") if k in row} | {"fact": fact}
               for row in rows for fact in row["facts"] or [None]]
    pages, page, size = [], [], 0
    for entry in entries:
        length = len(_json(entry))
        if page and size + length > 24000:
            pages.append(page)
            page, size = [], 0
        page.append(entry)
        size += length
    if page:
        pages.append(page)
    picked = []
    for n, page in enumerate(pages):
        candidates = [entry for entry in page if isinstance(entry.get("fact"), dict)]
        if not candidates:
            continue
        page_ids = [entry["fact"]["id"] for entry in candidates]
        if len(set(page_ids)) != len(page_ids):
            raise ValueError("CATALOG_RETRIEVAL_DUPLICATE_PAGE_FACT")
        numbered = [{**entry, "n": i} for i, entry in enumerate(candidates, 1)]
        prompt = ("读本页所有事实，为各句保留可能有用的候选，覆盖不同动作、可见结果及使用情境。"
                  '只返回本页整数 n，格式 JSON {"picks":[1,2]}；不确定时保留候选，禁止使用页外编号。\n'
                  + _json(context) + "\n" + _json(numbered))

        def resolve(response):
            if not isinstance(response, dict) or ("picks" in response and "ids" in response):
                return None
            if "picks" in response:
                values = response["picks"]
                if (not isinstance(values, list) or
                        any(type(i) is not int or not 1 <= i <= len(page_ids) for i in values) or
                        len(values) != len(set(values))):
                    return None
                return [page_ids[i - 1] for i in values]
            values = response.get("ids")
            if (not isinstance(values, list) or any(not isinstance(i, str) for i in values) or
                    len(values) != len(set(values)) or not set(values) <= set(page_ids)):
                return None
            return values

        attempts = []
        ids = None
        for attempt in range(2):
            path = directory / (f"retrieve-{n}.json" if attempt == 0 else f"retrieve-{n}-retry-1.json")
            request = prompt if attempt == 0 else prompt + "\n上次输出格式或页内编号无效，请只按本页整数 n 返回。"
            response = ai_editor._call(request, path)
            ids = resolve(response)
            attempts.append({"file": str(path), "valid": ids is not None})
            if ids is not None:
                break
        fallback = ids is None
        if fallback:
            ids = page_ids
        atomic_write_text(directory / f"retrieve-{n}.menu-resolution.json", _json({
            "page": n, "attempts": attempts, "fallback": "all_real_page_facts" if fallback else None,
            "page_candidate_count": len(page_ids), "ids": ids,
        }))
        chosen = set(ids)
        picked.extend(entry for entry in candidates if entry["fact"]["id"] in chosen)
    return picked


def _normalize_response(data, lines, options):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("CATALOG_DECISION_INVALID")
    by_index = {line["index"]: line for line in lines}
    result = []
    for raw in data["rows"]:
        if not isinstance(raw, dict) or raw.get("index") not in by_index:
            raise ValueError("CATALOG_SENTENCE_ORDER_INVALID")
        row = dict(raw)
        line = by_index[row["index"]]
        parts = row.get("parts")
        if not isinstance(parts, list):
            raise ValueError("CATALOG_DECISION_INVALID")
        if any(isinstance(part, dict) and "option_id" in part for part in parts):
            allowed = {option["id"]: option for option in options.get(row["index"], [])}
            converted = []
            used = set()
            for part in parts:
                if not isinstance(part, dict) or part.get("option_id") not in allowed:
                    raise ValueError(f"CATALOG_UNKNOWN_OPTION:{row['index']}:{part.get('option_id') if isinstance(part, dict) else None}")
                indices = part.get("claim_indices")
                if (not isinstance(indices, list) or
                        any(type(index) is not int or not 1 <= index <= len(line["claims"])
                            for index in indices) or len(set(indices)) != len(indices)):
                    raise ValueError(f"CATALOG_CLAIM_INDEX_INVALID:{row['index']}:{indices}")
                used.update(indices)
                converted.append({"facts": allowed[part["option_id"]]["facts"],
                                  "supports": [line["claims"][index - 1] for index in indices],
                                  "audio_us": part.get("audio_us", line["audio_us"] if len(parts) == 1 else None)})
            row["parts"] = converted
            row["missing"] = [claim for index, claim in enumerate(line["claims"], 1) if index not in used]
        elif len(parts) == 1 and isinstance(parts[0], dict) and "audio_us" not in parts[0]:
            row["parts"] = [{**parts[0], "audio_us": line["audio_us"]}]
        elif not parts and "missing" not in row:
            row["missing"] = list(line["claims"])
        result.append(row)
    return {**data, "rows": result}

def _part(choice, evidence, sentence, manifest, identity, pad, reason, *, source_window=None):
    ids = choice["facts"]
    if not isinstance(ids, list) or not ids or not all(i in evidence for i in ids):
        raise ValueError("CATALOG_UNKNOWN_FACT")
    shot = evidence[ids[0]][0]
    if any(evidence[i][0] is not shot for i in ids):
        raise ValueError("CATALOG_CROSS_SHOT_CLAIM")
    facts = [evidence[i][1] for i in ids]
    index, text = sentence["index"], sentence["text"]
    if shot["shot_id"] in ai_editor.qc_rejected_shots(manifest).get(index, set()):
        raise ValueError("CATALOG_QC_REJECTED_SHOT")
    supports = choice["supports"]
    required = [p for p in sentence["selling_points"] if p["text"] in supports]
    if len(required) != len(supports) or (sentence["kind"] == "selling_point") != bool(required):
        raise ValueError("CATALOG_UNSUPPORTED_PART")
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    intervals = [{"start": f["start_us"], "end": max(f["end_us"], f["last_frame_us"] + frame)} for f in facts]
    spans = [{"start": v["start"]/1e6, "end": v["end"]/1e6, "claim": text, "evidence_source": "catalog_window"}
             for v in intervals]
    solution = catalog_planning.solve(shot, facts, choice["audio_us"], manifest, tail_pad_s=pad,
                                      source_window=source_window)
    if solution is None:
        raise ValueError(f"CATALOG_EVIDENCE_DOES_NOT_FIT:{index}:{ids}")
    placement = solution.to_dict()
    part = {**placement, "video": shot["video"], "shot_id": shot["shot_id"], "temporary_shot_id": shot["shot_id"],
            "duration": solution.material_us/1e6, "video_speed": solution.speed, "visual_role": "direct",
            "text": text, "time_sensitive": True, "speed_range_override": [1., 1.], "preferred_speed": 1.,
            "scene_source_start": shot["source_start"], "scene_source_end": shot["source_end"],
            "evidence_intervals": spans, "window_solution": placement}
    observation = " / ".join(" ".join(f[k] for k in ("view","before","action","after","continuity","label","limits") if f[k])
                             for f in facts)
    review = {"basis": "catalog_window", "observation": observation, "reason": reason, "confidence": min(f["confidence"] for f in facts),
              "time_sensitive": True, "evidence_intervals_us": intervals, "supported_point_ids": [p["id"] for p in required]}
    receipt = contract.make_receipt(part, index=index, sentence={**sentence, "selling_points": required},
        observation=review, source_identity=shot["source_identity"], identity=identity,
        task_speed_cap=contract.playback.task_absorb_speed_cap(manifest))
    receipt["catalog_reference"] = {"catalog_id": identity["catalog_id"], "source_sha256": shot["source_sha256"],
                                    "facts": [{"id": i, **evidence[i][1]} for i in ids]}
    part["ai_selection"] = receipt
    return part


def _assemble(response, lines, original, evidence, manifest, identity, frozen):
    rows = response["rows"]
    if not isinstance(rows, list) or [r["index"] for r in rows] != [l["index"] for l in lines if l["index"] not in frozen]:
        raise ValueError("CATALOG_SENTENCE_ORDER_INVALID")
    by_index = {r["index"]: r for r in rows}
    segments, gaps = [], []
    for line, source in zip(lines, original):
        index, text = line["index"], line["text"]
        if index in frozen:
            segments.append(frozen[index])
            continue
        row = by_index[index]
        kind, reason, choices = row["kind"], row["reason"], row["parts"]
        relation = row.get("relation", "direct" if choices else "gap")
        if (kind not in contract.KINDS or not isinstance(reason, str) or not reason.strip()
                or not isinstance(choices, list)
                or relation not in {"direct", "context", "partial", "illustration", "gap"}):
            raise ValueError("CATALOG_DECISION_INVALID")
        if line["kind"] != kind:
            raise ValueError(f"CATALOG_SCRIPT_KIND_CHANGED:{index}")
        refs = row.get("context_evidence", [])
        if not isinstance(refs, list) or (relation == "context" and not refs):
            raise ValueError("CATALOG_CONTEXT_REQUIRED")
        if not choices:
            gaps.append({"type": "CATALOG_FACT_MISSING", "index": index, "text": text,
                         "message": reason, "missing": list(line["claims"])})
            continue
        if relation == "gap":
            raise ValueError("CATALOG_GAP_HAS_PARTS")
        if any(type(c["audio_us"]) is not int or c["audio_us"] <= 0 for c in choices) or sum(c["audio_us"] for c in choices) != line["audio_us"]:
            raise ValueError(f"CATALOG_AUDIO_ALLOCATION_INVALID:{index}")
        missing = row["missing"]
        if not isinstance(missing, list) or any(not isinstance(c["supports"], list) for c in choices):
            raise ValueError("CATALOG_POINTS_INVALID")
        words = list(dict.fromkeys(s for c in choices for s in c["supports"]))
        if set(words) & set(missing) or any(not isinstance(s,str) or not s or s not in text for s in words + missing):
            raise ValueError("CATALOG_POINTS_NOT_IN_COPY")
        if set(line["claims"]) != set(words + missing):
            raise ValueError(f"CATALOG_SCRIPT_CLAIMS_CHANGED:{index}")
        points = [{"id": f"p{n}", "text": s} for n,s in enumerate(words + missing, 1)]
        illustration = relation == "illustration" and kind == "selling_point"
        if illustration and (words or refs):
            raise ValueError("CATALOG_ILLUSTRATION_CANNOT_SUPPORT")
        if not illustration and ((kind == "selling_point") != bool(words) or (kind != "selling_point" and missing)):
            raise ValueError("CATALOG_POINTS_MISSING")
        if relation == "context" and not words:
            raise ValueError("CATALOG_CONTEXT_WITHOUT_CLAIM")
        sentence = {"index": index, "text": text, "kind": "product_intro" if illustration else kind,
                    "selling_points": [] if illustration else points}
        parts = [_part(c, evidence, sentence, manifest, identity,
                       manifest.get("tail_pad_s", shot_analyzer.NARRATION_TAIL_PAD) if n == len(choices)-1 else 0, reason,
                       source_window=line.get("waist_source_window"))
                 for n, c in enumerate(choices)]
        if illustration:
            for part in parts:
                part["visual_role"] = "illustration"
                part["ai_selection"].update(judgment="illustration", sentence_kind=kind,
                                            selling_points=points, supported_point_ids=[])
        receipt = dict(parts[0]["ai_selection"])
        receipt.update(selling_points=points, supported_point_ids=[p["id"] for p in points if p["text"] in words],
                       support_type=relation)
        if refs:
            receipt["context_evidence"] = refs
        item = {**source, **parts[0], "index": index, "selection_mode": "ai_editor", "ai_selection": receipt,
                "text": text, "claim_text": text, "sentence_kind": kind, "selling_points": points,
                "uncovered_selling_points": [p for p in points if p["text"] in missing],
                "audio_duration_us": line["audio_us"], "timing_certainty": line["timing_certainty"],
                "visual_description": receipt["observation"], "multi_shot": len(parts)>1,
                "span_parts": parts if len(parts)>1 else None}
        if illustration:
            item.update(visual_role="illustration", preview_only=True)
        if line.get("approved_visual"):
            item["approved_visual"] = line["approved_visual"]
        if not illustration:
            check = contract.validate_segment_receipt(item, index=index, manifest=manifest)
            if not check["ok"]:
                raise ValueError(",".join(check["reasons"]))
        segments.append(item)
    return segments, gaps


def _review_rows(lines, segments, gaps, decisions):
    selected = {int(segment.get("index") or (segment.get("ai_selection") or {}).get("index")): segment
                for segment in segments}
    decisions = {row["index"]: row for row in decisions}
    gap_by_index = {gap["index"]: gap for gap in gaps}
    output = []
    for line in lines:
        index = line["index"]
        segment = selected.get(index)
        decision = decisions.get(index) or {}
        if segment is None:
            status = "gap"
            missing = list(line["claims"])
            reason = (gap_by_index.get(index) or {}).get("message", "没有可放置的事实")
        else:
            missing = [point["text"] for point in segment.get("uncovered_selling_points", [])]
            receipt = segment.get("ai_selection") or {}
            unverified = segment.get("catalog_unverified_claims") or []
            missing.extend(word for word in unverified if word not in missing)
            status = ("illustration" if receipt.get("judgment") == "illustration" or segment.get("preview_only")
                      or unverified else "partial" if missing else "selected")
            reason = decision.get("reason") or receipt.get("reason") or ""
        output.append({"index": index, "text": line["text"], "audio_duration_us": line["audio_us"],
                       "status": status, "segment": segment, "reason": reason, "missing": missing})
    return output

def _one_row(raw, line, source, options, evidence, manifest, identity):
    normalized = _normalize_response({"rows": [raw]}, [line], options)["rows"][0]
    if line.get("manual_waist_only") and normalized["parts"]:
        allowed = {tuple(o["facts"]) for o in options.get(line["index"], [])}
        if any(tuple(p.get("facts", ())) not in allowed for p in normalized["parts"]):
            raise ValueError(f"CATALOG_MANUAL_WAIST_OPTION_REQUIRED:{line['index']}")
    if normalized["parts"] and normalized.get("relation") == "context" and not line["claims"]:
        normalized.update(relation="direct", context_evidence=[],
                          reason="承接相邻卖点，只展示本窗记录的商品动作。")
    if line.get("visual_direction") and normalized["parts"] and line["kind"] == "selling_point":
        allowed = {tuple(o["facts"]) for o in options.get(line["index"], [])}
        if any(tuple(p.get("facts", [])) not in allowed for p in normalized["parts"]):
            raise ValueError(f"CATALOG_VISUAL_DIRECTION_OPTION_REQUIRED:{line['index']}")
        normalized.update(relation="illustration", context_evidence=[], missing=list(line["claims"]))
        normalized["parts"] = [{**part, "supports": []} for part in normalized["parts"]]
    segments, gaps = _assemble({"rows": [normalized]}, [line], [source], evidence, manifest, identity, {})
    return normalized, segments[0] if segments else None, gaps[0] if gaps else None


def _gap_row(line, reason):
    return {"index": line["index"], "kind": line["kind"], "relation": "gap",
            "reason": str(reason) or "没有可用画面", "missing": list(line["claims"]), "parts": []}


def _neighbor_context(index, selected):
    result = []
    for adjacent in (index - 1, index + 1):
        segment = selected.get(adjacent)
        if not isinstance(segment, dict):
            continue
        parts = segment.get("span_parts") or [segment]
        result.append({"index": adjacent, "text": segment.get("text"),
            "status": "illustration" if segment.get("preview_only") else "selected",
            "parts": [{"shot": part.get("temporary_shot_id") or part.get("shot_id"),
                       "window_us": (part.get("ai_selection") or {}).get("window_us"),
                       "facts": ((part.get("ai_selection") or {}).get("catalog_reference") or {}).get("facts", [])}
                      for part in parts]})
    return result


def _repair_options(index, options, selected, evidence, manifest):
    occupied, counts = [], {}
    for other_index, segment in selected.items():
        if other_index == index:
            continue
        for part in segment.get("span_parts") or [segment]:
            source = str(part.get("video") or "").replace("/", "\\").casefold()
            receipt = part.get("ai_selection") or {}
            window = receipt.get("window_us") or {}
            sha = str((receipt.get("catalog_reference") or {}).get("source_sha256") or "").lower()
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                sha = ""
            if not source or type(window.get("start")) is not int or type(window.get("end")) is not int:
                continue
            identity = "sha256:" + sha if sha else source
            counts[identity] = counts.get(identity, 0) + 1
            occupied.append({"index": other_index, "source": source,
                             "source_sha256": sha, "start": window["start"], "end": window["end"],
                             "time_sensitive": receipt.get("time_sensitive") is True})
    limit = contract.source_reuse_limit(manifest)
    rejected = ai_editor.qc_rejected_shots(manifest).get(index, set())
    feedback = (manifest.get("ai_refill_feedback") or {}).get(str(index), {})
    accepted = []
    for option in options:
        shot = evidence[option["facts"][0]][0]
        if shot.get("shot_id", option.get("shot")) in rejected:
            continue
        source = str(shot.get("video") or "").replace("/", "\\").casefold()
        sha = str(shot.get("source_sha256") or "").lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            sha = ""
        identity = "sha256:" + sha if sha else source
        if limit is not None and counts.get(identity, 0) >= limit:
            continue
        window = option["full_window_us"]
        if window and feedback and ai_editor._repeats_failed_cut({
                "video": shot["video"], "source_start": window["start"] / 1e6,
                "source_end": window["end"] / 1e6,
                "ai_selection": {"source_identity": shot.get("source_identity")}}, feedback):
            continue
        if window:
            tolerance = contract.SOURCE_WINDOW_TOLERANCE_US
            same_source = [item for item in occupied if item["source"] == source or sha and sha == item["source_sha256"]]
            overlaps = any(min(item["end"], window["end"]) - max(item["start"], window["start"]) > tolerance
                           for item in same_source)
            reversed_adjacent = any(
                item["time_sensitive"] and abs(index - item["index"]) == 1
                and (index - item["index"]) * (window["start"] - item["start"]) < -tolerance
                for item in same_source)
            if overlaps or reversed_adjacent:
                continue
        accepted.append(option)
    accepted.sort(key=lambda option: option["full_window_us"] is None)
    return accepted, occupied

def _repair_prompt(line, options, evidence, selected, failure, previous, occupied, manifest=None):
    ids = {fid for option in options for fid in option["facts"]}
    facts = {fid: {key: fact.get(key) for key in
                   ("view", "before", "action", "after", "continuity", "label", "limits",
                    "confidence", "start_us", "end_us", "last_frame_us", "selling_point_tags")}
             for fid in sorted(ids) for _, fact in [evidence[fid]]}
    compact_options = [{"id": option["id"], "facts": option["facts"], "shot": option["shot"],
                        "min_audio_us": option["min_audio_us"], "full_window_us": option["full_window_us"]}
                       for option in options]
    directions = "\n".join([DIRECTIONS, *rulepack.weipin_match_rules(manifest or {})])
    return (directions + "\n只修复本句，保留其他句已选的事实和真实源窗；相邻信息仅供校对上下文。"
            "优先从full_window_us有值的候选中挑单镜。full_window_us为空的候选只能用于分配更短时长的多镜组合。"
            "有本句完整可用候选时必须尽力选择贴切展示：卖点无证据则用illustration且claim_indices为空，保留全部未支持卖点；仅无完整候选时才留gap。不得使用已占用的重复原片窗口。"
            "只返回 JSON {\"rows\":[单个本句决定]}。\n" +
            _json({"line": {**line, "numbered_claims": [{"index": n, "text": claim} for n, claim in enumerate(line["claims"], 1)]}, "failure": failure, "previous": previous,
                   "selected_neighbors": _neighbor_context(line["index"], selected), "occupied_windows": occupied,
                   "facts": facts, "options": compact_options}))


def _conflict_targets(errors, selected, frozen):
    ordered = sorted(selected)
    cited = {ref.get("index") for segment in selected.values()
             for ref in ((segment.get("ai_selection") or {}).get("context_evidence") or [])
             if isinstance(ref, dict)}

    def priority(index):
        segment = selected[index]
        receipt = segment.get("ai_selection") or {}
        supported = bool(receipt.get("supported_point_ids"))
        return (int(index in cited) * 4 + int(supported) * 2 +
                int(bool(receipt.get("context_evidence"))), -index)

    targets = set()
    for error in errors:
        code, *parts = str(error).split(":")
        numbers = [int(value) for value in parts if value.isdigit()]
        if not numbers:
            continue
        if code.startswith("CONTEXT_EVIDENCE_"):
            candidates = [numbers[0]]
        else:
            positions = numbers[-2:] if code in {
                "AI_EDITOR_REPEATED_SOURCE_WINDOW", "AI_EDITOR_EXPERIMENT_TIME_REVERSED"} else numbers[-1:]
            candidates = [ordered[position - 1] for position in positions if 1 <= position <= len(ordered)]
            if code == "AI_EDITOR_SOURCE_REUSE_LIMIT" and candidates:
                source = selected[candidates[0]].get("video")
                candidates = [index for index, segment in selected.items()
                              if segment.get("video") == source]
        candidates = [index for index in candidates if index in selected and index not in frozen]
        if candidates:
            targets.add(min(candidates, key=priority))
    return targets

def _chosen_fact_ids(segment):
    return {fact["id"] for part in segment.get("span_parts") or [segment]
            for fact in ((part.get("ai_selection") or {}).get("catalog_reference") or {}).get("facts", [])
            if isinstance(fact, dict) and isinstance(fact.get("id"), str)}


def _repair_pair(indices, by_index, options, evidence, selected, manifest, identity, calls, table):
    left, right = sorted(indices)
    if right - left != 1 or left not in selected or right not in selected:
        return None
    left_facts = _chosen_fact_ids(selected[left])
    right_facts = _chosen_fact_ids(selected[right])
    required = left_facts | right_facts
    if len(required) < 2:
        return None
    other = {i: segment for i, segment in selected.items() if i not in {left, right}}
    ordered = sorted(selected)
    baseline_segments = [selected[index] for index in ordered]
    baseline_errors = (contract.sequence_errors_all(baseline_segments, manifest=manifest) +
                       contract.validate_context_evidence(baseline_segments, table, manifest=manifest)["reasons"])

    def involves_pair(error):
        code, *fields = str(error).split(":")
        numbers = [int(value) for value in fields if value.isdigit()]
        if code.startswith("CONTEXT_EVIDENCE_"):
            return bool(set(numbers) & {left, right})
        return any(1 <= position <= len(ordered) and ordered[position - 1] in {left, right}
                   for position in numbers)

    candidates, occupied = {}, []
    for index in (left, right):
        available, occupied = _repair_options(index, options.get(index, []), other, evidence, manifest)
        candidates[index] = [option for option in available if option["full_window_us"] is not None]
    combined = {index: [option for option in candidates[index] if required <= set(option["facts"])]
                for index in (left, right)}
    if not any(combined.values()):
        return None

    def source(option):
        return str(evidence[option["facts"][0]][0].get("video") or "").replace("/", "\\").casefold()

    counts = {}
    for item in occupied:
        counts[item["source"]] = counts.get(item["source"], 0) + 1
    limit = contract.source_reuse_limit(manifest)
    feasible = []
    for a in candidates[left]:
        for b in candidates[right]:
            if not (required <= set(a["facts"]) or required <= set(b["facts"])):
                continue
            first, second = a["full_window_us"], b["full_window_us"]
            a_source, b_source = source(a), source(b)
            if a_source == b_source:
                if (min(first["end"], second["end"]) - max(first["start"], second["start"])
                        > contract.SOURCE_WINDOW_TOLERANCE_US
                        or second["start"] < first["start"] - contract.SOURCE_WINDOW_TOLERANCE_US):
                    continue
                if limit is not None and counts.get(a_source, 0) + 2 > limit:
                    continue
            feasible.append((a, b))
    if not feasible:
        return None
    if len(feasible) > 128:
        chosen = {round(i * (len(feasible) - 1) / 127) for i in range(128)}
        feasible = [feasible[i] for i in sorted(chosen)]
    pairs = [{"pair_id": f"p{i}", "left_option_id": a["id"], "right_option_id": b["id"],
              "left_facts_in_original_line": sorted(left_facts.intersection(a["facts"])),
              "right_facts_in_original_line": sorted(right_facts.intersection(b["facts"]))}
             for i, (a, b) in enumerate(feasible, 1)]
    offered = {}
    for index, position in ((left, 0), (right, 1)):
        unique = {}
        for pair in feasible:
            option = pair[position]
            unique.setdefault(option["id"], option)
        offered[index] = list(unique.values())
    fact_ids = {fid for values in offered.values() for option in values for fid in option["facts"]}
    facts = {fid: {key: fact.get(key) for key in
             ("view", "before", "action", "after", "continuity", "label", "limits",
              "confidence", "start_us", "end_us", "last_frame_us")}
             for fid in sorted(fact_ids) for _, fact in [evidence[fid]]}
    payload = {"lines": [{**by_index[i][0], "numbered_claims": [
                    {"index": n, "text": claim} for n, claim in enumerate(by_index[i][0]["claims"], 1)]}
                    for i in (left, right)],
               "already_chosen": [_neighbor_context(left, {right: selected[right]})[0],
                                  _neighbor_context(right, {left: selected[left]})[0]],
               "required_fact_ids": sorted(required), "facts": facts,
               "options": {i: offered[i] for i in (left, right)}, "feasible_pairs": pairs,
               "occupied_windows": occupied}
    directions = "\n".join([DIRECTIONS, *rulepack.weipin_match_rules(manifest)])
    prompt = (directions + "\n只修复两个相邻句的重复源窗。先从feasible_pairs中选择一个pair_id；"
              "每个pair_id的左右窗口已通过不重叠检查，并共同保留原先选中的全部事实。"
              "两句只需填写claim_indices、context_evidence和理由；程序按pair_id绑定窗口及真实句长。"
              "先比较左右各句在自身时长内能看见什么。left_facts_in_original_line与right_facts_in_original_line列出仍在原句的旧事实。"
              "替代来源也可以贴合本句。优先保留原句已经说准的画面，再考虑另一句所需的补充。"
              "不得从独立状态推断中间动作，其他句窗口保持不变。"
              "只返回 JSON {\"pair_id\":\"p1\",\"rows\":[{\"index\":1,\"claim_indices\":[],"
              "\"context_evidence\":[],\"reason\":\"...\"}]}，两句按原顺序。\n" + _json(payload))
    try:
        reply = ai_editor._call(prompt, calls / f"repair-pair-{left}-{right}.json")
        rows = reply.get("rows") if isinstance(reply, dict) else None
        chosen_id = reply.get("pair_id") if isinstance(reply, dict) else None
        pair_number = next((i for i, pair in enumerate(pairs) if pair["pair_id"] == chosen_id), None)
        if (pair_number is None or not isinstance(rows, list)
                or [row.get("index") for row in rows] != [left, right]):
            raise ValueError("CATALOG_PAIR_RESPONSE_INVALID")
        rebuilt = {}
        selected_pair = feasible[pair_number]
        for position, (index, raw) in enumerate(zip((left, right), rows)):
            line, source_row = by_index[index]
            claim_indices = raw.get("claim_indices")
            refs = raw.get("context_evidence", [])
            relation = raw.get("relation") or (
                "context" if refs and claim_indices else
                "illustration" if line["kind"] == "selling_point" and not claim_indices else
                "partial" if line["kind"] == "selling_point" and isinstance(claim_indices, list)
                    and len(claim_indices) < len(line["claims"]) else "direct")
            decision = {"index": index, "kind": line["kind"], "relation": relation,
                        "reason": raw.get("reason"), "context_evidence": refs,
                        "parts": [{"option_id": selected_pair[position]["id"],
                                   "claim_indices": claim_indices, "audio_us": line["audio_us"]}]}
            row, segment, gap = _one_row(decision, line, source_row, {index: offered[index]},
                                         evidence, manifest, identity)
            if gap or segment is None:
                raise ValueError("CATALOG_PAIR_PICTURE_MISSING")
            rebuilt[index] = (row, segment)
        if not required <= (_chosen_fact_ids(rebuilt[left][1]) | _chosen_fact_ids(rebuilt[right][1])):
            raise ValueError("CATALOG_PAIR_FACTS_DROPPED")
        merged = {**other, **{index: value[1] for index, value in rebuilt.items()}}
        segments = [merged[index] for index in sorted(merged)]
        errors = (contract.sequence_errors_all(segments, manifest=manifest) +
                  contract.validate_context_evidence(segments, table, manifest=manifest)["reasons"])
        if set(errors) - set(baseline_errors):
            raise ValueError("CATALOG_PAIR_INTRODUCED_CONFLICT")
        if any(error in errors and involves_pair(error) for error in baseline_errors):
            raise ValueError("CATALOG_PAIR_CONFLICT_NOT_RESOLVED")
        return rebuilt
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, OSError):
        return None

def _assemble_resilient(data, lines, original, options, evidence, manifest, identity, frozen, calls, table):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("CATALOG_DECISION_INVALID")
    expected = {line["index"] for line in lines if line["index"] not in frozen}
    proposed, duplicates = {}, set()
    for raw in data["rows"]:
        if not isinstance(raw, dict) or type(raw.get("index")) is not int or raw["index"] not in expected:
            continue
        if raw["index"] in proposed:
            duplicates.add(raw["index"])
        proposed[raw["index"]] = raw
    selected = dict(frozen)
    normalized, gaps, failures = {}, {}, {}
    repair_counts = {}
    by_index = {line["index"]: (line, source) for line, source in zip(lines, original)}

    def build(index, raw, allowed=None):
        line, source = by_index[index]
        permitted = options if allowed is None else {**options, index: allowed}
        row, segment, gap = _one_row(raw, line, source, permitted, evidence, manifest, identity)
        normalized[index] = row
        if segment is None:
            selected.pop(index, None)
            gaps[index] = gap
        else:
            selected[index] = segment
            gaps.pop(index, None)
        return segment

    def repair(index, error, previous, *, budget=2):
        line, _ = by_index[index]
        if index in frozen:
            return False
        if line.get("waist_group_member") and not options.get(index):
            build(index, _gap_row(line, "人工腰腹卖点目录里没有可覆盖整组口播的已复核连续腰口镜头"))
            return False
        prior_segment = selected.get(index)
        prior_row, prior_gap = normalized.get(index), gaps.get(index)
        fit_failure = False
        invalid_option = False
        wanted = set().union(*(catalog_points.copy_points(claim) for claim in line["claims"]))
        focus = line.get("visual_focus")
        if not focus and len(wanted) == 1 and table.get("selling_point_annotations"):
            focus = next(iter(wanted))
        timing_conflict = any(code in error for code in (
            "AI_EDITOR_EXPERIMENT_TIME_REVERSED", "AI_EDITOR_REPEATED_SOURCE_WINDOW"))
        focused = []
        for attempt in range(budget):
            available, occupied = _repair_options(index, options.get(index, []), selected, evidence, manifest)
            fit_failure |= "CATALOG_EVIDENCE_DOES_NOT_FIT" in error
            invalid_option |= "CATALOG_UNKNOWN_OPTION" in error
            complete = [option for option in available if option["full_window_us"] is not None]
            if fit_failure and wanted:
                reviewed = [o for o in complete if wanted.intersection(
                    tag for fact_id in o["facts"] for tag in evidence[fact_id][1].get("reviewed_visual_claims", []))]
                if reviewed:
                    complete = reviewed
            if (fit_failure and complete or any(code in error for code in (
                    "CATALOG_NO_PICTURE", "CATALOG_DISPLAY_OPTION_REQUIRED", "CATALOG_POINTS_MISSING"))):
                available = complete
            if invalid_option:
                previous = None
            elif fit_failure and complete and isinstance(previous, dict):
                previous = {k: v for k, v in previous.items() if k != "parts"}
            if wanted:
                available.sort(key=lambda o: (o["full_window_us"] is None, -len(wanted.intersection(
                    tag for fact_id in o["facts"] for tag in evidence[fact_id][1].get("selling_point_tags", [])))))
            if focus:
                focused = catalog_planning.focus_repair_options(available, evidence, focus)
                if not focused and line.get("fallback_visual_focus"):
                    focused = catalog_planning.focus_repair_options(available, evidence, line["fallback_visual_focus"])
                if focused:
                    available = focused[:18]
            hint = error
            if error.startswith("CATALOG_UNKNOWN_OPTION"):
                hint = f"CATALOG_UNKNOWN_OPTION:{index}。号码已失效。请只在本次 options 中重新选择。"
            prompt = _repair_prompt(line, available, evidence, selected, hint, previous, occupied, manifest)
            try:
                serial = repair_counts.get(index, 0)
                repair_counts[index] = serial + 1
                reply = ai_editor._call(prompt, calls / f"repair-{index}-{serial}.json")
                rows = reply.get("rows") if isinstance(reply, dict) else None
                raw = rows[0] if isinstance(rows, list) and len(rows) == 1 else (
                    reply.get("row") if isinstance(reply, dict) and isinstance(reply.get("row"), dict) else reply)
                if not isinstance(raw, dict) or raw.get("index") != index:
                    raise ValueError(f"CATALOG_REPAIR_INDEX_INVALID:{index}")
                segment = build(index, raw, available)
                if segment is None and any(option["full_window_us"] for option in available):
                    raise ValueError(f"CATALOG_DISPLAY_OPTION_REQUIRED:{index}")
                return True
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, OSError) as exc:
                error = str(exc)
                failures[index] = error
                previous = raw if "raw" in locals() else previous
                if focused and error.startswith("AI_EDITOR_CALL_FAILED:") and "[BALANCE]" in error:
                    break
        if focused and (prior_segment is None or timing_conflict):
            fallback = {"index": index, "kind": line["kind"],
                        "relation": "illustration" if line["claims"] else "direct",
                        "reason": "返修未取得可用答复，按组内卖点使用素材表中有对应画面且能覆盖整句的源窗。"
                                  "画面未独立支持的原词保留在审片记录里。",
                        "parts": [{"option_id": focused[0]["id"], "claim_indices": []}]}
            if build(index, fallback, focused):
                return True
        if prior_segment is not None:
            selected[index] = prior_segment
            if prior_row is not None:
                normalized[index] = prior_row
            if prior_gap is None:
                gaps.pop(index, None)
            else:
                gaps[index] = prior_gap
        else:
            build(index, _gap_row(line, error))
        return False

    for index in sorted(expected):
        line, _ = by_index[index]
        raw = proposed.get(index)
        if index in duplicates or raw is None:
            failures[index] = f"CATALOG_SENTENCE_COVERAGE_INVALID:{index}"
            continue
        try:
            segment = build(index, raw)
            if segment is None and options.get(index):
                failures[index] = f"CATALOG_NO_PICTURE:{index}"
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            failures[index] = str(exc)

    for index in sorted(failures):
        repair(index, failures[index], proposed.get(index))

    paired_attempts = set()
    for _ in range(2):
        segments = [selected[i] for i in sorted(selected)]
        sequence = contract.sequence_errors_all(segments, manifest=manifest)
        checked = contract.validate_context_evidence(segments, table, manifest=manifest)
        errors = sequence + checked["reasons"]
        if not errors:
            break
        paired = False
        ordered = sorted(selected)
        for error in sequence:
            fields = str(error).split(":")
            if (fields[0] != "AI_EDITOR_REPEATED_SOURCE_WINDOW" or len(fields) < 3
                    or not fields[1].isdigit() or not fields[2].isdigit()):
                continue
            positions = [int(fields[1]), int(fields[2])]
            if any(position < 1 or position > len(ordered) for position in positions):
                continue
            indices = tuple(sorted(ordered[position - 1] for position in positions))
            if (indices in paired_attempts or any(index in frozen for index in indices)
                    or indices[1] - indices[0] != 1):
                continue
            paired_attempts.add(indices)
            rebuilt = _repair_pair(indices, by_index, options, evidence, selected, manifest, identity, calls, table)
            if rebuilt:
                for index, (row, segment) in rebuilt.items():
                    normalized[index], selected[index] = row, segment
                    gaps.pop(index, None)
                paired = True
                break
        if paired:
            continue
        targets = _conflict_targets(errors, selected, frozen)
        if not targets:
            raise ValueError(",".join(errors))
        for index in sorted(targets):
            if index in by_index:
                repair(index, ",".join(errors), normalized.get(index), budget=1)

    for _ in range(len(lines) + 1):
        segments = [selected[i] for i in sorted(selected)]
        errors = (contract.sequence_errors_all(segments, manifest=manifest) +
                  contract.validate_context_evidence(segments, table, manifest=manifest)["reasons"])
        if not errors:
            break
        targets = _conflict_targets(errors, selected, frozen)
        if not targets:
            raise ValueError(",".join(errors))
        context_owners = {int(fields[1]) for error in errors
                          for fields in [str(error).split(":")]
                          if fields[0].startswith("CONTEXT_EVIDENCE_")
                          and len(fields) > 1 and fields[1].isdigit()}
        for index in targets:
            if index not in by_index:
                continue
            line, _ = by_index[index]
            decision = normalized.get(index)
            if (index in context_owners and line["kind"] == "selling_point"
                    and decision and decision.get("parts")):
                decision = {**decision, "relation": "illustration", "context_evidence": [],
                            "parts": [{**part, "supports": []} for part in decision["parts"]],
                            "missing": list(line["claims"]),
                            "reason": decision["reason"] + "；相邻证据未通过核验，仅作展示"}
                build(index, decision)
            else:
                build(index, _gap_row(line, ",".join(errors)))
    else:
        raise ValueError("CATALOG_CONFLICT_CASCADE_UNRESOLVED")
    return segments, [gaps[i] for i in sorted(gaps)], [normalized[i] for i in sorted(normalized)]

def _apply_placed_review(feedback, rows, decisions, lines, original, options, evidence, manifest, identity, frozen, table):
    selected = {row["index"]: row["segment"] for row in rows if row["segment"] is not None}
    gap_map = {row["index"]: {"type": "CATALOG_FACT_MISSING", "index": row["index"],
               "text": row["text"], "message": row["reason"], "missing": row["missing"]}
               for row in rows if row["segment"] is None}
    decisions_by_index = {row["index"]: row for row in decisions}
    source_by_index = {line["index"]: (line, source) for line, source in zip(lines, original)}

    def rebuild(index, decision):
        line, source = source_by_index[index]
        normalized, segment, gap = _one_row(decision, line, source, options, evidence, manifest, identity)
        decisions_by_index[index] = normalized
        if segment is None:
            selected.pop(index, None)
            gap_map[index] = gap
        else:
            selected[index] = segment
            gap_map.pop(index, None)

    for row in rows:
        index = row["index"]
        if index in frozen or row["status"] not in {"selected", "partial"}:
            continue
        decision = decisions_by_index.get(index)
        if not decision or not decision.get("parts"):
            continue
        proposed = list(dict.fromkeys(word for part in decision["parts"] for word in part["supports"]))
        if not proposed:
            continue
        checked = feedback.get(index) if isinstance(feedback, dict) else None
        kept = checked.get("supports") if isinstance(checked, dict) else None
        reason = checked.get("reason") if isinstance(checked, dict) else None
        if not isinstance(kept, list) or any(not isinstance(value, str) for value in kept):
            kept, reason = [], "独立文字复核未完成"
        kept = [claim for claim in proposed if claim in kept]
        line, _ = source_by_index[index]
        parts = [{**part, "supports": [claim for claim in part["supports"] if claim in kept]}
                 for part in decision["parts"]]
        if not kept or any(not part["supports"] for part in parts):
            kept = []
            parts = [{**part, "supports": []} for part in parts]
            relation, refs = "illustration", []
        else:
            refs = decision.get("context_evidence", [])
            relation = "context" if refs else "partial" if len(kept) < len(line["claims"]) else "direct"
        updated = {**decision, "parts": parts, "relation": relation, "context_evidence": refs,
                   "missing": [claim for claim in line["claims"] if claim not in kept],
                   "reason": decision["reason"] + "；独立文字复核：" + str(reason or "未给出理由")}
        rebuild(index, updated)

    for _ in range(len(lines) + 1):
        segments = [selected[i] for i in sorted(selected)]
        checked = contract.validate_context_evidence(segments, table, manifest=manifest)
        if checked["ok"]:
            break
        owners = set()
        for reason in checked["reasons"]:
            fields = str(reason).split(":")
            if len(fields) > 1 and fields[1].isdigit():
                owners.add(int(fields[1]))
        owners.difference_update(frozen)
        if not owners:
            raise ValueError(",".join(checked["reasons"]))
        for index in owners:
            decision = decisions_by_index.get(index)
            if not decision or not decision.get("parts"):
                continue
            line, _ = source_by_index[index]
            if line["kind"] == "selling_point":
                decision = {**decision, "relation": "illustration", "context_evidence": [],
                            "parts": [{**part, "supports": []} for part in decision["parts"]],
                            "missing": list(line["claims"]),
                            "reason": decision["reason"] + "；相邻证据未通过最终核验，仅作展示"}
            else:
                decision = _gap_row(line, "相邻证据未通过最终核验")
            rebuild(index, decision)
    else:
        raise ValueError("CATALOG_REVIEW_CONTEXT_UNRESOLVED")
    segments = [selected[i] for i in sorted(selected)]
    sequence = contract.sequence_errors_all(segments, manifest=manifest)
    if sequence:
        raise ValueError(",".join(sequence))
    return segments, [gap_map[i] for i in sorted(gap_map)], [decisions_by_index[i] for i in sorted(decisions_by_index)]

def _replace_repeated_displays(review, repeats, lines, original, options, evidence, manifest, identity, frozen, calls, table):
    from . import catalog_review
    selected = {row["index"]: row["segment"] for row in review if row["segment"]}
    by_index = {line["index"]: (line, source) for line, source in zip(lines, original)}
    changed = {}
    failures = {}
    for issue in repeats:
        failures.setdefault(issue["index"], []).append(issue)
    for index, issues in failures.items():
        if index not in by_index:
            continue
        line, source = by_index[index]
        segment = selected[index]
        if (index in frozen or segment.get("multi_shot") or segment.get("span_parts")
                or (segment.get("ai_selection") or {}).get("supported_point_ids")):
            continue
        available, occupied = _repair_options(index, options.get(index, []), selected, evidence, manifest)
        old_facts = _chosen_fact_ids(segment)
        available = [option for option in available if set(option["facts"]) != old_facts]
        if not available:
            continue
        film = [catalog_review._placed({**row, "segment": selected[row["index"]]})
                for row in review if row["segment"]]
        failure = {"visual_repetition": issues, "placed_film": film}
        prompt = _repair_prompt(line, available, evidence, selected, failure, None, occupied, manifest)
        try:
            answer = ai_editor._call(prompt, calls / f"replace-display-{index}.json")
            rows = answer["rows"]
            if not isinstance(rows, list) or len(rows) != 1 or rows[0]["index"] != index:
                continue
            decision, candidate, _ = _one_row(rows[0], line, source, {index: available},
                                              evidence, manifest, identity)
            if not candidate or candidate["ai_selection"].get("supported_point_ids"):
                continue
            if not candidate.get("span_parts") and (candidate["video"], candidate["ai_selection"]["window_us"]) == (
                    segment["video"], segment["ai_selection"]["window_us"]):
                continue
            proposed = {**selected, index: candidate}
            ordered = [proposed[i] for i in sorted(proposed)]
            full = [proposed.get(row["index"], {}) for row in review]
            if (contract.sequence_errors_all(full, manifest=manifest, ai_only=True)
                    or not contract.validate_context_evidence(ordered, table, manifest=manifest)["ok"]):
                continue
            changed[index] = decision
            selected = proposed
        except (KeyError, IndexError, TypeError, ValueError, RuntimeError, OSError, AttributeError):
            continue
    return selected, changed


def match(manifest, table, report_dir, timing=None, *, frozen=None, base_dir=None, replaced_groups=()):
    frozen = frozen or {}
    result = {"ok": False, "selection_mode": "ai_editor", "selection_policy": "catalog_text_only",
              "segments": [], "manifest": dict(manifest), "pending_items": [], "recommendations": [], "material_gaps": [], "review_rows": []}
    try:
        window_catalog.validate(table)
        if any(manifest.get(k) and manifest[k] != table["product"].get(k) for k in ("product","sku","product_id","product_key")):
            raise ValueError("CATALOG_PRODUCT_MISMATCH")
        if manifest.get("material_sources") or manifest.get("videos"):
            allowed = set(shot_analyzer.manifest_sources(manifest, base_dir or Path.cwd()))
            inventory_paths = {Path(path).resolve() for path in table["sources"]}
            if inventory_paths != allowed or any(Path(row["video"]).resolve() not in allowed for row in table["shots"]):
                raise ValueError("CATALOG_SOURCE_SCOPE_MISMATCH")
        atomic_write_text(report_dir / window_catalog.FILENAME, json.dumps(table, ensure_ascii=False, indent=2))
        original = timing_contract.split_sentences(manifest)
        if not original:
            raise ValueError("CATALOG_SCRIPT_EMPTY")
        lines = []
        for i, row in enumerate(original, 1):
            duration, certainty = timing_contract.duration_for(timing, i, segment=row)
            text = timing_contract.sentence_text(row)
            lines.append({"index": i, "text": text, "audio_us": duration, "timing_certainty": certainty,
                          "approved_visual": sentence_visuals.approved(manifest, i, text),
                          "visual_requirements": row.get("visual_requirements"),
                          "notes": shot_notes.note_for(manifest, i, row)})
        directory = report_dir / "catalog_editor"
        marker = {"attempt_run_id": manifest.get("_selection_attempt"), "phase": "selection_inventory",
                  "catalog_id": table["catalog_id"], "ok": False}
        atomic_write_text(directory / "state.json", _json(marker))
        calls = directory / contract.digest([ai_editor._editor_model(), table["catalog_id"]])[:16]
        visual_rules = rulepack.weipin_match_rules(manifest)
        consider_groups = bool(visual_rules and len(lines) >= 2)
        grouping = (continuity.EDITORIAL_GROUPS + "在同一 JSON 内同时保留 lines 与 groups。") if consider_groups else ""
        brief = ai_editor._call("只读原稿及画面备注，逐句确定类型和必须对照的卖点原词。"
                                + "\n".join([BRIEF_RULES, *visual_rules, grouping, _json(lines)]),
                                calls / "script.json")
        outline = _brief_lines(brief, lines, calls)
        for line, entry in zip(lines, outline):
            claims = catalog_points.literal_claims(entry["claims"]) if visual_rules else entry["claims"]
            line.update(kind=entry["kind"], claims=claims)
        point_groups = catalog_points.set_visual_focus(lines, continuity.MAX_MEMBERS) if visual_rules else []
        experiment_sources = catalog_points.absorption_source_paths(table)
        frozen = {i: segment for i, segment in frozen.items()
                  if (segment.get("continuity_group") or {}).get("input", {}).get("catalog_experiment_id")
                  or not any(part["video"] in experiment_sources for part in segment.get("span_parts") or [segment])}
        identity = {"model": ai_editor._editor_model(), "catalog_id": table["catalog_id"],
                    "analysis_sha256": table["catalog_id"], "manifest_sha256": contract.digest(manifest),
                    "timing_sha256": contract.digest(timing), "editorial_rules": contract.rules_identity(manifest)}
        experiments, experiment_gaps, experiment_report = ({}, {}, [])
        if visual_rules:
            experiments, experiment_gaps, experiment_report = catalog_experiments.select(
                table, lines, original, manifest, identity, frozen, replaced_groups)
        if experiment_report:
            result["catalog_experiments"] = experiment_report
        all_lines = lines
        preserved_experiments = {i: v for i, v in frozen.items()
                                 if (v.get("continuity_group") or {}).get("input", {}).get("catalog_experiment_id")}
        reserved = set(experiments) | set(experiment_gaps) | set(preserved_experiments)
        lines = [line for line in lines if line["index"] not in reserved]
        original = [row for i, row in enumerate(original, 1) if i not in reserved]
        frozen = {i: row for i, row in frozen.items() if i not in reserved}
        openings = []
        history = edit_history.candidate_history(manifest, table["shots"], openings=openings)
        display_sources = catalog_planning.display_sources(table["shots"])
        ordinary_shots = [shot for shot in table["shots"] if shot["video"] not in experiment_sources]
        planning_table = {**table, "shots": catalog_planning.display_window_order(
            ordinary_shots, display_sources, manifest, history)}
        inventory, evidence = _inventory(planning_table, history, display_sources)
        frozen_context = []
        for index, segment in frozen.items():
            parts = segment.get("span_parts") or [segment]
            frozen_context.append({"index": index, "text": segment.get("text"),
                "parts": [{"shot": part.get("temporary_shot_id") or part.get("shot_id"),
                           "window_us": (part.get("ai_selection") or {}).get("window_us"),
                           "fact_ids": [fact.get("id") for fact in
                               ((part.get("ai_selection") or {}).get("catalog_reference") or {}).get("facts", [])],
                           "facts": ((part.get("ai_selection") or {}).get("catalog_reference") or {}).get("facts", [])}
                          for part in parts]})
        context = {"script": [{**line, "numbered_claims": [
                       {"index": n, "text": claim} for n, claim in enumerate(line["claims"], 1)]}
                       for line in lines],
                   "product": manifest.get("product"), "prior_openings": openings,
                   "frozen": frozen_context,
                   "rejected_shots": {k: sorted(v) for k,v in ai_editor.qc_rejected_shots(manifest).items()},
                   "tail_pad_s": manifest.get("tail_pad_s", shot_analyzer.NARRATION_TAIL_PAD)}
        context["general_notes"] = manifest.get("shot_notes_general")
        ordinary_groups = []
        if consider_groups and lines:
            try:
                ordinary_groups = continuity.editorial_groups(brief, len(all_lines))
            except ValueError:
                # A malformed single group must not discard the other valid groups.
                candidates = brief.get("groups") if isinstance(brief, dict) else None
                for raw in candidates if isinstance(candidates, list) else []:
                    try:
                        ordinary_groups = continuity.editorial_groups(
                            {"groups": [*ordinary_groups, raw]}, len(all_lines))
                    except ValueError:
                        continue
                if not ordinary_groups and not reserved and not point_groups:
                    retry = ai_editor._call(continuity.EDITORIAL_GROUPS + "\n" + _json(lines), calls / "script-groups.json")
                    ordinary_groups = continuity.editorial_groups(retry, len(all_lines))
            point_groups = [group for group in point_groups if not reserved.intersection(group["indices"])]
            focused_indices = {index for group in point_groups for index in group["indices"]}
            ordinary_groups = sorted(point_groups + [group for group in ordinary_groups
                if not (reserved | focused_indices).intersection(group["indices"])],
                key=lambda group: group["indices"][0])
            context["continuity_groups"] = ordinary_groups
            for group in ordinary_groups:
                for index in group["indices"]:
                    all_lines[index - 1]["continuity_group"] = group
        if visual_rules:
            context["visual_rules"] = visual_rules
        context["revision_feedback"] = manifest.get("ai_refill_feedback") or manifest.get("revision_feedback")
        marker["phase"] = "selection_edit"
        atomic_write_text(directory / "state.json", _json(marker))
        feasible = catalog_planning.options(lines, planning_table, manifest)
        if visual_rules:
            feasible = catalog_planning.focused_options(lines, feasible, evidence, planning_table)
            waist_groups = catalog_planning.bind_waist_groups(
                ordinary_groups, lines, feasible, evidence, planning_table, manifest, frozen=frozen,
                rejected=ai_editor.qc_rejected_shots(manifest), history=history)
            if waist_groups:
                result["catalog_waist_groups"] = waist_groups
                context["catalog_waist_groups"] = [{"indices": g["indices"], "placed": bool(g["source"])}
                                                  for g in waist_groups]
            feasible = catalog_planning.chafe_display_options(lines, feasible, planning_table)
            for line, cue in zip(lines, context["script"]):
                if "visual_direction" in line:
                    cue["visual_direction"] = line["visual_direction"]
        feasible = catalog_planning.spread_display_options(feasible, display_sources, manifest, history)
        eligible_inventory = catalog_planning.filter_menu(inventory, feasible)
        wanted_points = set().union(*(catalog_points.copy_points(claim)
                                      for line in lines for claim in line["claims"]))
        wanted_points.update(line["visual_focus"] for line in lines
                             if line.get("visual_focus") and line["visual_focus"] != "packaging_display")
        menu = catalog_planning.preserve_labels(
            _menu(eligible_inventory, context, calls), eligible_inventory, wanted_points)
        shared_options, sentence_options = catalog_planning.share(catalog_planning.available(feasible, menu))
        if consider_groups:
            frame = timing_contract.frame_us(manifest.get("fps") or 30)
            source_ids = {shot["shot_id"]: shot.get("source_sha256") or shot["video"]
                          for shot in planning_table["shots"]}
            context["continuity_options"] = [
                {"indices": group["indices"], "ordered_option_ids": catalog_planning.continuing_options(
                        group["indices"], sentence_options, frame, source_ids)} for group in ordinary_groups]
        compact = catalog_planning.compact_menu(menu)
        prompt = (DIRECTIONS + "\n先读continuity_groups。对同一动作优先查看continuity_options里的原片前后相接组合，"
                  "检查各句可见事实与阶段再采用。没有合适组合时可自然换角，各段需推进组意。同源重复回放不算衔接。"
                  "\n先比较各项卖点能看到的动作、结果和标称。selling_point_tags 是随事实标注的检索线索，仍要核对事实原文。"
                  "visual_focus 表示当前句和前后组句要展示的具体部位或动作。catalog_waist_groups 的可用窗口已由程序按人工腰腹分组绑定；"
                  "同组沿用原片先拉伸再看撑开的腰口或回弹。"
                  "分别核对弹力和尺寸，腰围拉伸不支持某个体重的适用性。无独立主张的衔接句沿用组内动作，relation填direct，"
                  "claim_indices及context_evidence留空。"
                  "普通展示按组比较候选中的使用情境、景别和动作阶段。开场在对应口播内交代商品或使用场景，"
                  "收尾留一个看得清的动作或结果。display_source 相同表示同一展示原片。"
                  "同样贴合的候选，结合 prior_uses、prior_openings 优先考虑其他场景。"
                  "原片中后段也按可见事实选用，按口播需要保留标称、数量和实验。"
                  "\n冻结句子无需输出。事实字典的键为事实ID；每个候选只出现一次，"
                  "full_windows每项是[句号,原片入点微秒,原片出点微秒]；part_only列出仅可作多镜一部分的句号。"
                  "\n" + _json({"context": context, "catalog": compact, "options": shared_options}))
        data = (ai_editor._call(prompt, calls / "plan-0.json")
                if any(line["index"] not in frozen for line in lines) else {"rows": []})
        segments, gaps, decisions = _assemble_resilient(
            data, lines, original, sentence_options, evidence, manifest, identity, frozen, calls, table)
        review = _review_rows(lines, segments, gaps, decisions)
        try:
            from . import catalog_review
            feedback = catalog_review.evaluate(review, calls, frozen=tuple(frozen))
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError) as exc:
            feedback = {row["index"]: {"supports": [], "reason": "独立文字复核未完成：" + str(exc)}
                        for row in review}
        segments, gaps, decisions = _apply_placed_review(
            feedback, review, decisions, lines, original, sentence_options,
            evidence, manifest, identity, frozen, table)
        segments = sorted([*segments, *experiments.values(), *preserved_experiments.values()], key=lambda r: r["index"])
        gaps.extend({"index": index, "message": reason} for index, reason in experiment_gaps.items())
        review = _review_rows(all_lines, segments, gaps, decisions)
        from . import catalog_review
        try:
            repetitions = catalog_review.repeated_displays(review, calls)
            if repetitions:
                revised, changed = _replace_repeated_displays(
                    review, repetitions, lines, original, sentence_options, evidence, manifest, identity,
                    {**frozen, **experiments, **preserved_experiments}, calls, table)
                if changed:
                    candidates = [revised[i] for i in sorted(revised)]
                    proposal = [changed.get(row["index"], row) for row in decisions]
                    updated = _review_rows(all_lines, candidates, gaps, proposal)
                    after = catalog_review.repeated_displays(updated, calls / "after-replacement")
                    if len(after) < len(repetitions):
                        segments, review, repetitions = candidates, updated, after
        except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
            repetitions = [{"type": "CATALOG_VISUAL_REVIEW_UNAVAILABLE", "message": str(exc)}]
        result["review_rows"] = review
        result["review_ready"] = True
        complete = len(segments) == len(review) and all(row["segment"] is not None for row in review)
        issues = contract.sequence_errors_all(segments, manifest=manifest) if complete else []
        if issues:
            repetitions = [*repetitions, *({"type": "CATALOG_SEQUENCE_INVALID", "message": issue} for issue in issues)]
        result["visual_repetition_review"] = repetitions
        unresolved = [{"type": "CATALOG_REVIEW_" + row["status"].upper(),
                       "index": row["index"], "text": row["text"], "message": row["reason"],
                       "missing": row["missing"]}
                      for row in review if row["status"] in {"illustration", "gap"}]
        if unresolved or repetitions:
            result.update(pending_items=unresolved + repetitions, material_gaps=unresolved,
                          material_gap_count=len(unresolved))
            if not (manifest.get("delivery_mode") == "preview" and manifest.get("allow_partial_selling_points") is True
                    and complete and not issues):
                return result
            for segment in segments:
                validator = (contract.validate_preview_illustration_receipt if segment.get("preview_only")
                             else contract.validate_segment_receipt)
                if not validator(segment, index=segment["index"], manifest=manifest)["ok"]:
                    return result
            result["preview_uncertified"] = True
        atomic_write_text(directory / "state.json", _json({**marker, "ok": True}))
        group_metadata = {"editorial_groups": ordinary_groups} if consider_groups else {}
        result.update(ok=True, segments=segments, manifest={**manifest, **group_metadata, "segments": segments,
                      "selection_mode": "ai_editor", "catalog_id": table["catalog_id"],
                      "temporary_shot_ids": [s["temporary_shot_id"] for s in segments]})
    except (ValueError, KeyError, OSError, TypeError, RuntimeError, AttributeError, IndexError) as exc:
        result["pending_items"] = [{"type": "CATALOG_MATCH_BLOCKED", "message": str(exc)}]
        if str(exc).startswith("AI_EDITOR_CALL_FAILED:"):
            result.update(ai_editor.failure_fields(str(exc)))
    return result
