"""Fit reviewed catalog experiments to the current copy and narration as a unit."""
from collections import defaultdict
import math
import re

from .. import ai_editor_contract as contract
from ..policy import catalog_points, continuity
from . import ai_editor, experiment_groups, experiment_retiming, timing_contract


def expand_refill_indices(segments, wanted):
    affected = set(wanted)
    for index in wanted:
        if 1 <= index <= len(segments):
            group = segments[index - 1].get("continuity_group") or {}
            if group.get("input", {}).get("catalog_experiment_id"):
                affected.update(member["index"] for member in group["input"]["members"])
    # Old catalog runs often selected the same copy piecemeal.
    lines = [{"index": i, "text": row["text"], "claims": []} for i, row in enumerate(segments, 1)]
    for run in catalog_points.experiment_runs(lines):
        indices = {line["index"] for line in run}
        if affected & indices:
            affected.update(indices)
    return sorted(affected)


def phase_shot_id(record, phase):
    return f"{record['id']}:{phase['phase']}"


def phase_shots(table):
    """Represent a reviewed phase as a source window when preserving an existing selection."""
    by_path = {row["video"]: row for row in table["shots"]}
    for record in table.get("experiment_groups", []):
        if record.get("status") != "verified":
            continue
        for phase in catalog_points.verified_phases(record):
            row = by_path[phase["source_path"]]
            yield {**row, "shot_id": phase_shot_id(record, phase), "experiment": record,
                   "experiment_phase": phase, "source_start": phase["start_us"] / 1e6,
                   "source_end": phase["end_us"] / 1e6}


def _point_support(claim, tags):
    wanted = catalog_points.copy_points(claim)
    # The cut may be sped up. It can show qualitative absorption without proving a dosage or clock time.
    if re.search(r"[0-9一二两三四五六七八九十百]+\s*(?:秒|毫升|ml|杯|倍)|[≥≤]", claim, re.I):
        return False
    return bool(wanted) and wanted <= tags


def _fit(record, lines, fps, tail_pad_us):
    phases = catalog_points.verified_phases(record)
    frame = math.ceil(1_000_000 / fps)
    minimum_pour_us = 330_000
    durations = [line["audio_us"] + tail_pad_us for line in lines]
    rewet = next((i for i, line in enumerate(lines) if line["experiment_role"] == "rewet"), None)
    followup = next((i for i, line in enumerate(lines)
                     if i > (rewet if rewet is not None else 0) and line["experiment_role"] == "followup"), None)
    first = rewet if rewet is not None and rewet > 0 else followup
    split_result = followup if first is not None and followup is not None and first < followup else None

    def window(group):
        return {"phase_intervals": [
            {"kind": p["phase"], "start": p["start_us"], "end": p["end_us"],
             "minimum_us": max(math.ceil(continuity.experiment_minimum_frames(p["phase"], fps) * 1_000_000 / fps),
                               minimum_pour_us if p["phase"] == "pour" else 0)}
            for p in group]}

    if split_result is not None:
        verification_us = sum(durations[first:split_result])
        result_lead_us = min(6 * frame, verification_us // 4)
        groups, budgets = (phases[:2], phases[2:4], phases[4:]), (
            sum(durations[:first]), verification_us - result_lead_us,
            sum(durations[split_result:]) + result_lead_us)
    elif first is not None:
        groups, budgets = (phases[:2], phases[2:]), (sum(durations[:first]), sum(durations[first:]))
    else:
        groups, budgets = (phases,), (sum(durations),)
    aligned_pour_us = 0
    later_pour = next((i for i, line in enumerate(lines)
                       if i and re.search(r"(?:你看.{0,10}倒|洪水量.{0,4}倒入)", line["text"])), None)
    if later_pour is not None and first is not None and later_pour < first:
        # Play the opening of the pour across the lead-in and preserve its middle
        # for the callout. Uniform speed can leave only the end of the pour there.
        before_cue = sum(durations[:later_pour])
        pour, absorb = phases[:2]
        midpoint = (pour["start_us"] + pour["end_us"]) // 2
        source_anchor = max(midpoint, pour["start_us"] + before_cue)
        minimum_absorb_us = math.ceil(continuity.experiment_minimum_frames("absorb", fps) * 1_000_000 / fps)
        on_cue = min(durations[later_pour] * 2 // 3, pour["end_us"] - source_anchor,
                     budgets[0] - before_cue - minimum_absorb_us)
        if min(before_cue, on_cue) >= minimum_pour_us:
            groups = (({**pour, "end_us": source_anchor},), ({**pour, "start_us": source_anchor},),
                      (absorb,), *groups[1:])
            budgets = (before_cue, on_cue, budgets[0] - before_cue - on_cue, *budgets[1:])
            aligned_pour_us = on_cue
    fitted = []
    for group, budget in zip(groups, budgets):
        # A long final hold has equivalent visible information throughout. Shorten it
        # first, so duration fitting spends its frame budget on the press and lift.
        if group[-1]["phase"] == "result" and budget >= math.ceil(15 * 1_000_000 / fps):
            tail = group[-1]
            shortened = {**tail, "end_us": min(tail["end_us"], tail["start_us"] + budget)}
            group = [*group[:-1], shortened]
        fitted.extend(experiment_retiming.fit_group([window(group)], budget, fps=fps,
                                                     max_speed=None, allow_phase_speedup=True))
    experiment_groups._align_short_phase_fragments(fitted, durations, fps)
    playback = [part for fit in fitted for part in fit["retiming"]["parts"]]
    allocated = defaultdict(list)
    remaining, line_pos = durations[0], 0
    for part in playback:
        start, end, length = part["source_start_us"], part["source_end_us"], part["segment_us"]
        used, left = 0, start
        while used < length:
            taken = min(remaining, length - used)
            right = start + round((end - start) * (used + taken) / length)
            # Existing rendering rounds on the global frame clock. Do not plan subframe cuts.
            if taken < frame - 1 or right <= left:
                raise ValueError("CATALOG_EXPERIMENT_PHASE_TOO_SHORT")
            allocated[lines[line_pos]["index"]].append((part["phase"], left, right, taken))
            used += taken
            left = right
            remaining -= taken
            if not remaining:
                line_pos += 1
                remaining = durations[line_pos] if line_pos < len(lines) else 0
    if line_pos != len(lines) or any(parts[-1][3] <= tail_pad_us for parts in allocated.values()):
        raise ValueError("CATALOG_EXPERIMENT_TIMING_CHANGED")
    return allocated, aligned_pour_us


def _proposal(record, lines, original, shots_by_path, manifest, table_id, selection_identity):
    if any(line["timing_certainty"] == "estimated" for line in lines):
        raise ValueError("CATALOG_EXPERIMENT_REAL_NARRATION_REQUIRED")
    fps = float(manifest.get("fps") or 30)
    tail_pad_us = timing_contract.us_of(manifest.get("tail_pad_s"), 0)
    allocations, aligned_pour_us = _fit(record, lines, fps, tail_pad_us)
    phase_boundaries = {p["phase"]: p for p in record["phases"]}
    kinds = {p["phase"]: p["observation"] for p in record["phases"]}
    sources = {}
    for phase in record["phases"]:
        shot = shots_by_path[phase["source_path"]]
        sid = phase_shot_id(record, phase)
        sources[sid] = {"identity": shot["source_identity"], "start_us": phase["start_us"], "end_us": phase["end_us"]}
    members, rows, missing_by_index = [], [], {}
    tags = set(record["selling_points"])
    rejected = ai_editor.qc_rejected_shots(manifest)
    feedback = manifest.get("ai_refill_feedback") or {}
    for line in lines:
        index, text = line["index"], line["text"]
        claims = [{"id": f"p{i}", "text": claim} for i, claim in enumerate(line["claims"], 1)]
        supported = [point for point in claims if _point_support(point["text"], tags)]
        missing = [point["text"] for point in claims if point not in supported]
        if missing:
            missing_by_index[index] = missing
        parts, observations = [], []
        for name, start, end, target in allocations[index]:
            phase = phase_boundaries[name]
            shot_id = phase_shot_id(record, phase)
            matching_source = sources[shot_id]["identity"]
            if (shot_id in rejected.get(index, set())
                    or ai_editor._repeats_failed_cut({"video": matching_source["path"], "source_start": start/1e6,
                                                     "source_end": end/1e6}, feedback.get(str(index), {}))):
                raise ValueError("CATALOG_EXPERIMENT_REJECTED_WINDOW")
            parts.append({"shot_id": shot_id, "source_identity": matching_source, "start_us": start, "end_us": end,
                          "target_us": target, "process": False, "experiment_phase": name})
            observations.append({"observation": kinds[name],
                                 "evidence_intervals_us": [{"start": start, "end": end}]})
        # An unsupported claim can appear in a diagnostic group, and will keep it
        # from becoming a formal selection. It does not become supported by the press.
        effective_kind = line["kind"] if supported or not claims else "product_intro"
        members.append({"index": index, "text": text, "kind": effective_kind, "experiment_role": line["experiment_role"],
                        "selling_points": supported, "scene_ids": [], "audio_duration_us": line["audio_us"],
                        "target_us": line["audio_us"] + tail_pad_us, "parts": parts})
        reason = "使用素材表中同一组实验，按口播放置已核对的阶段。"
        if missing:
            reason += "该组未覆盖“" + "”“".join(missing) + "”。"
        rows.append({"index": index, "verdict": "matched", "same_product": True, "basis": "visible_result",
                     "phase": " / ".join(catalog_points.PHASE_LABELS[p["experiment_phase"]] for p in parts),
                     "observation": " / ".join(o["observation"] for o in observations),
                     "reason": reason, "supported_point_ids": [p["id"] for p in supported],
                     "time_sensitive": True, "scene_ids": [], "parts": observations})
    group = {"schema": continuity.EXPERIMENT_SCHEMA,
             "input": {"product": manifest.get("product"), "category": manifest.get("category"),
                       "rules": contract.rules_identity(manifest), "members": members, "sources": sources,
                       "fps": fps, "allow_experiment_phase_speedup": True, "catalog_id": table_id,
                       "catalog_experiment_id": record["id"]},
             "review": {"verdict": "matched", "same_product": True, "same_demonstration": True,
                        "same_selling_point": True, "semantic_continuity": True, "complete_action": True,
                        "result_preserved": True, "confidence": .9, "shared_point": "吸收与纸巾验证",
                        "product_observation": record["product"],
                        "demonstration_observation": record["verification_note"],
                        "observation": " / ".join(kinds.values()), "reason": "已在素材表中按源片核对阶段和结果。",
                        "members": rows},
             "evidence": {"catalog": {"catalog_id": table_id, "record": record}}}
    continuity.validate(group)
    result = {}
    for index in (line["index"] for line in lines):
        chosen = experiment_groups.assemble_member(manifest, {"identity": selection_identity}, group, index,
                                                    original[index - 1], verify_source=False)
        chosen.update(index=index, catalog_unverified_claims=missing_by_index.get(index, []))
        result[index] = chosen
    return result, sum(map(len, missing_by_index.values())), aligned_pour_us


def select(table, lines, original, manifest, identity, frozen, feedback_group_ids=()):
    if not (table.get("selling_point_annotations")
            or any(r.get("status") == "verified" for r in table.get("experiment_groups", []))):
        return {}, {}, []
    shots = {shot["video"]: shot for shot in table["shots"]}
    eligible = [r for r in table.get("experiment_groups", [])
                if r.get("status") == "verified" and r["product"] == manifest.get("product")]
    selected, failures, report = {}, {}, []
    for run in catalog_points.experiment_runs(lines):
        indices = [line["index"] for line in run]
        preserved = [frozen[index] for index in indices if index in frozen]
        if preserved:
            if len(indices) != len(preserved):
                raise ValueError("CATALOG_EXPERIMENT_REFILL_REQUIRES_WHOLE_GROUP")
            continue
        offers, errors = [], []
        for record in eligible:
            try:
                cuts, missing, aligned_pour_us = _proposal(record, run, original, shots, manifest,
                                                           table["catalog_id"], identity)
                combined = [v for _, v in sorted({**frozen, **selected, **cuts}.items())]
                if contract.sequence_conflict_details(combined, source_reuse_limit=contract.source_reuse_limit(manifest)):
                    raise ValueError("CATALOG_EXPERIMENT_SOURCE_REUSE")
            except ValueError as exc:
                errors.append({"group": record["id"], "reason": str(exc)})
                continue
            speeds = [part["video_speed"] for seg in cuts.values() for part in seg.get("span_parts") or [seg]]
            offers.append(((missing, record["id"] in feedback_group_ids, -aligned_pour_us,
                            max(speeds), record["id"]), cuts))
        if offers:
            score, cuts = min(offers, key=lambda v: v[0])
            selected.update(cuts)
            report.append({"indices": indices, "experiment_group": score[-1], "uncovered_claims": score[0],
                           "feasible_groups": [offer[0][-1] for offer in offers], "rejected_groups": errors})
        else:
            failures.update({index: "素材表没有可在本组口播内完整放下的已核验实验。" for index in indices})
            report.append({"indices": indices, "experiment_group": None, "rejected_groups": errors})
    return selected, failures, report
