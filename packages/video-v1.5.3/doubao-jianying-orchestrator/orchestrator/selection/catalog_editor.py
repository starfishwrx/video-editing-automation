"""Choose cuts from verified source-time observations using text only."""
import json
from pathlib import Path

from .. import ai_editor_contract as contract
from ..runtime.file_safety import atomic_write_text
from ..policy import sentence_visuals
from ..vision import window_catalog
from . import ai_editor, edit_history, shot_analyzer, shot_notes, timing_contract

DIRECTIONS = """你在剪辑无声产品动作素材。只依据表中带编号的画面事实，对照原文、句长、画面备注和历史使用区间。
整句原文和顺序已经锁定。没有卖点的开场由画面承担；根据具体拍摄和上次开头自主变化。允许多段配一行。
区分包装标称和实测；看清起因、动作和结果才匹配相应卖点。不能把不同物体、不同拍摄拼成一次实验。
有多个卖点时把未能覆盖的原词列入 missing；关键卖点无凭据就留空 parts，给出具体缺口。勿用概述、未确认项代替时间证据。
每段列出它引用的同一镜头事实编号和所覆盖原文词句，时长分配的整数微秒之和等于该句 audio_us。
返回 JSON {"rows":[{"index":1,"kind":"selling_point 或 product_intro 或 hook","reason":"取舍依据或缺口",
"missing":[],"parts":[{"facts":["事实编号"],"supports":["原句中的卖点原词"],"audio_us":1000000}]}]}。
把同一卖点全部必要的条件、动作与结果放在同一段内，无法确认同一对象连续出现的动作请勿合并。
展示或钩子用空 supports；有具体卖点的句子不能降为展示。不能仅凭完整不破来证明没有变形。
可为同一镜头的静态展示选择一条短事实。短动作看不清、时长塞不下时可选别的事实或报告缺口。"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _inventory(manifest, table):
    openings = []
    history = edit_history.candidate_history(manifest, table["shots"], openings=openings)
    rows, evidence = [], {}
    for shot in table["shots"]:
        sid = shot["shot_id"]
        facts = []
        for n, fact in enumerate(shot["facts"], 1):
            fid = f"{sid}/{n}"
            evidence[fid] = (shot, fact)
            facts.append({"id": fid, **fact})
        rows.append({"shot": sid, "window_s": [shot["source_start"], shot["source_end"]], "overview": shot["overview"],
                     "facts": facts, "unknown": shot["unknown"], "prior_uses": history.get(sid, [])})
    return rows, evidence, openings


def _menu(rows, context, directory):
    # Every observation is read, including later pages of large product libraries.
    if len(_json(rows)) <= 55000:
        return rows
    entries = [{k: row[k] for k in ("shot", "window_s", "unknown", "overview", "prior_uses")} | {"fact": fact}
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
        prompt = ("读本页所有事实，为各句保留确有依据的候选和同类镜头中值得比较的不同拍摄。"
                  '返回 JSON {"ids":["事实编号"]}。\n' + _json(context) + "\n" + _json(page))
        response = ai_editor._call(prompt, directory / f"retrieve-{n}.json")
        ids = response.get("ids")
        if not isinstance(ids, list) or not set(ids) <= {e["fact"]["id"] for e in page if e["fact"]}:
            raise ValueError("CATALOG_RETRIEVAL_INVALID")
        picked.extend(e for e in page if e["fact"] and e["fact"]["id"] in ids)
    return picked


def _part(choice, evidence, sentence, manifest, identity, pad, reason):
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
    # Preserve a displayed frame after the last required observation.
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    intervals = [{"start": f["start_us"], "end": max(f["end_us"], f["last_frame_us"] + frame)} for f in facts]
    spans = [{"start": v["start"]/1e6, "end": v["end"]/1e6, "claim": text, "evidence_source": "catalog_window"}
             for v in intervals]
    observed = {**shot, "selection_mode": "ai_editor", "evidence_intervals": spans,
                "speed_range_override": [1., 1.]}
    solution = shot_analyzer.candidate_window(observed, audio_duration_us=choice["audio_us"],
        manifest={**manifest, "tail_pad_s": pad}, time_sensitive=True)
    if not solution.ok or any(v["start"] < solution.source_start_us or v["end"] > solution.source_end_us for v in intervals):
        raise ValueError(f"CATALOG_EVIDENCE_DOES_NOT_FIT:{index}:{ids}")
    placement = solution.to_dict()
    part = {**placement, "video": shot["video"], "shot_id": shot["shot_id"], "temporary_shot_id": shot["shot_id"],
            "duration": solution.material_us/1e6, "video_speed": solution.speed, "visual_role": "direct",
            "text": text, "time_sensitive": True, "speed_range_override": [1., 1.], "preferred_speed": 1.,
            "scene_source_start": shot["source_start"], "scene_source_end": shot["source_end"],
            "evidence_intervals": spans, "window_solution": placement}
    observation = " / ".join(" ".join(f[k] for k in ("view","before","action","after","continuity","label","limits") if f[k])
                             for f in facts)
    # A catalog judgment refers to ingest pixels, never to an editor-side visual review.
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
        if kind not in contract.KINDS or not isinstance(reason, str) or not reason.strip() or not isinstance(choices, list):
            raise ValueError("CATALOG_DECISION_INVALID")
        if line["kind"] != kind:
            raise ValueError(f"CATALOG_SCRIPT_KIND_CHANGED:{index}")
        if not choices:
            gaps.append({"type": "CATALOG_FACT_MISSING", "index": index, "text": text, "message": reason})
            continue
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
        sentence = {"index": index, "text": text, "kind": kind, "selling_points": points}
        if (kind == "selling_point") != bool(words) or (kind != "selling_point" and missing):
            raise ValueError("CATALOG_POINTS_MISSING")
        parts = [_part(c, evidence, sentence, manifest, identity,
                       manifest.get("tail_pad_s", shot_analyzer.NARRATION_TAIL_PAD) if n == len(choices)-1 else 0, reason)
                 for n, c in enumerate(choices)]
        receipt = dict(parts[0]["ai_selection"])
        receipt.update(selling_points=points, supported_point_ids=[p["id"] for p in points if p["text"] in words])
        item = {**source, **parts[0], "index": index, "selection_mode": "ai_editor", "ai_selection": receipt,
                "text": text, "claim_text": text, "sentence_kind": kind, "selling_points": points,
                "uncovered_selling_points": [p for p in points if p["text"] in missing], "audio_duration_us": line["audio_us"],
                "timing_certainty": line["timing_certainty"], "visual_description": receipt["observation"],
                "multi_shot": len(parts)>1, "span_parts": parts if len(parts)>1 else None}
        if line.get("approved_visual"):
            item["approved_visual"] = line["approved_visual"]
        check = contract.validate_segment_receipt(item, index=index, manifest=manifest)
        if not check["ok"]:
            raise ValueError(",".join(check["reasons"]))
        segments.append(item)
    return segments, gaps


def match(manifest, table, report_dir, timing=None, *, frozen=None, base_dir=None):
    frozen = frozen or {}
    result = {"ok": False, "selection_mode": "ai_editor", "selection_policy": "catalog_text_only",
              "segments": [], "manifest": dict(manifest), "pending_items": [], "recommendations": [], "material_gaps": []}
    try:
        window_catalog.validate(table)
        if any(manifest.get(k) and manifest[k] != table["product"].get(k) for k in ("product","sku","product_id","product_key")):
            raise ValueError("CATALOG_PRODUCT_MISMATCH")
        if manifest.get("material_sources") or manifest.get("videos"):
            allowed = set(shot_analyzer.manifest_sources(manifest, base_dir or Path.cwd()))
            inventory_paths = {Path(path).resolve() for path in table["sources"]}
            if inventory_paths != allowed or any(Path(row["video"]).resolve() not in allowed for row in table["shots"]):
                raise ValueError("CATALOG_SOURCE_SCOPE_MISMATCH")
        # Keep the exact table alongside the match for recovery and independent QC.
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
        brief = ai_editor._call("只读原稿及画面备注，逐句确定类型和必须对照的卖点原词，包含数字、条件、比较对象和结果。"
            "分开可独立展示的卖点，同一实验证明所需条件及结果保留在一起。含具体卖点的原句即便是问句也属 selling_point。"
            '返回 JSON {"lines":[{"index":1,"kind":"selling_point 或 hook 或 product_intro","claims":["原文中的连续词句"]}]}。'
            + _json(lines), calls / "script.json")
        outline = brief["lines"]
        if not isinstance(outline, list) or len(outline) != len(lines):
            raise ValueError("CATALOG_BRIEF_INVALID")
        for line, entry in zip(lines, outline):
            claims, kind = entry["claims"], entry["kind"]
            if (entry["index"] != line["index"] or kind not in contract.KINDS or not isinstance(claims, list)
                    or (kind == "selling_point") != bool(claims) or len(set(claims)) != len(claims)
                    or any(not isinstance(c, str) or not c.strip() or c not in line["text"] for c in claims)):
                raise ValueError("CATALOG_BRIEF_INVALID")
            line.update(kind=kind, claims=claims)
        inventory, evidence, openings = _inventory(manifest, table)
        context = {"script": lines, "product": manifest.get("product"), "prior_openings": openings,
                   "frozen": {i: s["temporary_shot_id"] for i,s in frozen.items()},
                   "rejected_shots": {k: sorted(v) for k,v in ai_editor.qc_rejected_shots(manifest).items()},
                   "tail_pad_s": manifest.get("tail_pad_s", shot_analyzer.NARRATION_TAIL_PAD)}
        context["general_notes"] = manifest.get("shot_notes_general")
        context["revision_feedback"] = manifest.get("ai_refill_feedback") or manifest.get("revision_feedback")
        marker["phase"] = "selection_edit"
        atomic_write_text(directory / "state.json", _json(marker))
        menu = _menu(inventory, context, calls)
        prompt = DIRECTIONS + "\n冻结句子无需输出。\n" + _json(context) + "\n" + _json(menu)
        identity = {"model": ai_editor._editor_model(), "catalog_id": table["catalog_id"],
                    "analysis_sha256": table["catalog_id"], "manifest_sha256": contract.digest(manifest),
                    "timing_sha256": contract.digest(timing), "editorial_rules": contract.rules_identity(manifest)}
        for attempt in range(3):
            data = ai_editor._call(prompt, calls / f"plan-{attempt}.json")
            try:
                segments, gaps = _assemble(data, lines, original, evidence, manifest, identity, frozen)
                if gaps:
                    result.update(pending_items=gaps, material_gaps=gaps, material_gap_count=len(gaps))
                    return result
                overlap = contract.sequence_errors(segments, manifest=manifest)
                if overlap:
                    raise ValueError(",".join(overlap))
                break
            except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                if attempt == 2:
                    raise
                prompt += "\n上版选择及其校验失败原因，请只用原表重新决策。\n" + _json(data) + "\n" + str(exc)
        atomic_write_text(directory / "state.json", _json({**marker, "ok": True}))
        result.update(ok=True, segments=segments, manifest={**manifest, "segments": segments,
                      "selection_mode": "ai_editor", "catalog_id": table["catalog_id"],
                      "temporary_shot_ids": [s["temporary_shot_id"] for s in segments]})
    except (ValueError, KeyError, OSError, TypeError, RuntimeError, AttributeError, IndexError) as exc:
        result["pending_items"] = [{"type": "CATALOG_MATCH_BLOCKED", "message": str(exc)}]
        if str(exc).startswith("AI_EDITOR_CALL_FAILED:"):
            result.update(ai_editor.failure_fields(str(exc)))
    return result
