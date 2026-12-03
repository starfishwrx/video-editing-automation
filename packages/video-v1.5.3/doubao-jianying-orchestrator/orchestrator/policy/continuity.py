"""Joint pixel observations for a continuous demonstration across sentence boundaries.

This initial contract permits one source at real time. It grants neither a
cross-file pairing nor permission to compress a critical action or its result.
"""
from __future__ import annotations

import math
import re
if __package__:
    from . import paper_claims, presentation
else:
    import importlib.util
    from pathlib import Path
    def _load_policy(name):
        spec = importlib.util.spec_from_file_location('_chatcut_continuity_' + name, Path(__file__).with_name(name + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    presentation = _load_policy('presentation')
    paper_claims = _load_policy('paper_claims')

SCHEMA = "reviewed-sentence-continuity-v1"
EXPERIMENT_SCHEMA = "reviewed-experiment-sentence-group-v1"
MAX_MEMBERS = 3
# 反渗、干爽、不黏的按压验证只认纸巾。手掌或手指接触不是验证。
_REWET_CLAIM = re.compile(r"反渗|回流|不黏|不粘|干爽|黏腻|粘腻")


# These are observed actions, not a mention of a prop or a proposed test.
# Keep the affirmative sequence in one observation; never assemble it from reasons.
_TISSUE_SEQUENCE = re.compile(
    r"纸巾(?:由手拿着)?[^，,。！？;；手\n]{0,40}?(?:按压|压住|压在|接触|擦拭)"
    r"[^。！？;；手\n]{0,60}?(?:提起|举起|抬起|拿起|揭起|移开)")
_TISSUE_UNCERTAIN = re.compile(
    r"未|没|并非|不是|不可见|看不到|缺少|缺失|看不清|无法|不能确认|不确定|不清楚|疑似|似乎|可能|或许|"
    r"如果|假如|若|假设|需要|应当|应该|建议|待验证|准备|计划|将要|"
    r"(?:不|无)(?:见|含|存在|使用|用|接触|按压|提起|举起|抬起)|"
    r"\b(?:no|not|never|without|uncertain|unclear|possibly|maybe|might|could|"
    r"would|should|if|need|planned)\b", re.I)
# Negative wetness findings are positive results, not missing action evidence.
_DRY_RESULT = re.compile(r"未被染湿|没有变湿|(?:未见|没有|没见到|未发现)(?:明显(?:的)?)?(?:湿痕|水渍|湿印|蓝色液体|液体回渗|反渗)")
_HAND_LIFT = re.compile(r"(?:提起|举起|抬起|拿起|移开)(?:了)?(?:手掌|手指|手)(?!中)"
                        r"|(?:手掌|手指)(?:随后|然后|再)?(?:提起|举起|抬起|移开)(?!(?:了|这张|一张|白色的?)*(?:纸巾|纸面))")
_EN_TISSUE = r"(?:(?:a|the|this|white|folded|paper)\s+)*tissue"
_EN_PAD = (r"(?:the\s+)?(?:(?:cent(?:er|re)|surface)\s+of\s+(?:the\s+)?)?(?:sanitary\s+)?pad\b"
           r"(?!\s+(?:package|packaging|wrapper|box|label)\b)")
_EN_PANTS_SURFACE = r"(?:the\s+)?(?:(?:period|sanitary|absorbent)\s+)?pants\s+surface\.?\s*$"
_EN_TEST_SURFACE = rf"(?:{_EN_PAD}|{_EN_PANTS_SURFACE})"
_EN_HAND = r"(?:(?:a|the)\s+)?hand\s+"
_EN_TISSUE_EVENTS = {
    "press": re.compile(rf"^\s*{_EN_HAND}(?:press(?:es|ed)\s+{_EN_TISSUE}(?:\s+firmly)?\s+"
                        rf"(?:onto|against|on)\s+{_EN_TEST_SURFACE}|"
                        rf"plac(?:es|ed)\s+{_EN_TISSUE}\s+(?:over|on|onto)\s+(?:the\s+)?(?:blue\s+)?"
                        r"absorbed\s+area\s+and\s+press(?:es|ed)\s+down(?:\s+firmly)?\.?\s*$)", re.I),
    "lift": re.compile(rf"^\s*{_EN_HAND}lift(?:s|ed)\s+{_EN_TISSUE}(?:\s+away)?\s+"
                       rf"(?:from|off)\s+{_EN_TEST_SURFACE}", re.I),
}
_EN_UNCERTAIN = re.compile(r"\b(?:cannot|(?:can|could|did|does|is|was|were)n['’]t|appears?|seems?|"
                           r"only simulat(?:es|ed)|hypothetical)\b", re.I)


def tissue_press_missing(texts, observations, *, required=False) -> bool:
    """Require affirmative observed tissue contact followed by lifting, fail closed.

    Callers supply only visual observation fields. Explanations and claims cannot
    substitute for observed evidence; result/completeness gates still apply.
    """
    if not required and not any(_REWET_CLAIM.search(str(text or "")) for text in texts):
        return False
    return not any(isinstance(item, str) and _TISSUE_SEQUENCE.search(item)
                   and not _TISSUE_UNCERTAIN.search(_DRY_RESULT.sub("干燥", item))
                   and not _HAND_LIFT.search(item)
                   for item in observations)


def tissue_event_observed(fact, event):
    if not isinstance(fact, str):
        return False
    tissue = r"(?:纸巾|纸面)"
    if event == "press":
        action = r"(?:按压|压住|压在|接触|擦拭)"
        held = rf"{tissue}(?:被(?:手指|手掌|手)?|由手拿着|贴着|直接|轻轻|反复|放在巾体上|在巾面上|并|后|向下){{0,4}}{action}"
        laid = rf"{tissue}(?:放|铺|贴)在(?:样品|巾面|巾体|面层)上[，,]?\s*(?:手指|手掌|手)(?:轻轻|向下)?{action}"
        pattern = rf"{held}|{laid}|{action}(?:着|在巾体上的|表面的|这张|白色的?){{0,3}}{tissue}"
    else:
        action = r"(?:提起|举起|抬起|拿起|揭起|移开|掀起)"
        pattern = rf"{tissue}(?:被|随后|然后|再|向上|慢慢|轻轻|后|并){{0,4}}{action}|{action}(?:了|这张|一张|白色的?){{0,3}}{tissue}"
    english = _EN_TISSUE_EVENTS.get(event)
    return any((re.search(pattern, clause) or english and english.search(clause) and not _EN_UNCERTAIN.search(clause))
               and not _TISSUE_UNCERTAIN.search(_DRY_RESULT.sub("干燥", clause))
               and not _HAND_LIFT.search(clause) for clause in re.split(r"[。！？；;\n]", fact))


def adjacent(indices):
    """One ordering rule shared by source phases, sentence groups and previews."""
    return (bool(indices) and len(set(indices)) == len(indices)
            and all(type(i) is int for i in indices)
            and list(indices) == list(range(indices[0], indices[0] + len(indices))))


def source_chain(cuts, matched_pairs=()):
    """A source change/gap needs a reviewed directed pair; overlaps never do."""
    previous = None
    used = {}
    for source, start, end in cuts:
        _require(type(start) is int and type(end) is int and 0 <= start < end, "SOURCE_BOUNDARY")
        _require(not any(max(start, a) < min(end, b) for a, b in used.get(source, [])), "SOURCE_REPLAY")
        if previous:
            path, last = previous
            if source == path:
                _require(start >= last, "SOURCE_TIME_REVERSED")
            _require((source == path and start == last) or (path, source) in matched_pairs,
                     "SOURCE_GAP" if source == path else "EXPERIMENT_PAIR_EVIDENCE_REQUIRED")
        used.setdefault(source, []).append((start, end))
        previous = source, end


def is_experiment(group):
    return isinstance(group, dict) and group.get("schema") == EXPERIMENT_SCHEMA


def _require(condition, reason):
    if not condition:
        raise ValueError("CONTINUITY_" + reason)


def _intervals(intervals, start, end):
    _require(isinstance(intervals, list) and bool(intervals), "EVIDENCE_MISSING")
    for ev in intervals:
        _require(isinstance(ev, dict) and all(type(ev.get(k)) is int for k in ("start", "end"))
                 and start <= ev["start"] < ev["end"] <= end, "EVIDENCE_OUTSIDE_WINDOW")


def validate(group):
    """Validate review completeness and exact allocation; raises on uncertainty."""
    if is_experiment(group):
        return _validate_experiment(group)
    _require(isinstance(group, dict) and group.get("schema") == SCHEMA, "SCHEMA_INVALID")
    context, review = group["input"], group["review"]
    _require(isinstance(context, dict) and isinstance(review, dict), "REVIEW_INVALID")
    members, observations = context["members"], review["members"]
    presentation_group = context.get('purpose') == 'product_presentation'
    _require(context.get('purpose') in (None, 'product_presentation'), 'PURPOSE_INVALID')
    if presentation_group:
        _require(bool(context.get('presentation_observations')) and not presentation.group_errors(group),
                 'PRESENTATION_PHASE_REQUIRED')
    _require(isinstance(members, list) and isinstance(observations, list)
             and 2 <= len(members) <= MAX_MEMBERS and len(observations) == len(members)
             and all(isinstance(m, dict) for m in members + observations), "MEMBERS_INVALID")
    _require(review.get("verdict") == "matched" and all(review.get(k) is True for k in (
        "same_product", "same_demonstration", "semantic_continuity",
        "complete_action", "result_preserved")), "JOINT_REVIEW_UNCERTAIN")
    _require(review.get('same_presentation' if presentation_group else 'same_selling_point') is True,
             'JOINT_REVIEW_UNCERTAIN')
    for key in ("shared_point", "product_observation", "demonstration_observation", "observation", "reason"):
        _require(isinstance(review.get(key), str) and bool(review[key].strip()), "OBSERVATION_MISSING")
    confidence = review.get("confidence")
    _require(type(confidence) in (int, float) and math.isfinite(confidence)
             and .6 <= confidence <= 1, "CONFIDENCE_INVALID")
    start, end = context["window_us"]["start"], context["window_us"]["end"]
    _require(type(start) is int and type(end) is int and 0 <= start < end, "WINDOW_INVALID")
    _require(context["scene_us"]["start"] <= start < end <= context["scene_us"]["end"], "SOURCE_BOUNDARY")
    _intervals(review.get("complete_intervals_us"), start, end)
    cursor, previous = start, None
    for member, observed in zip(members, observations):
        index = member["index"]
        _require(type(index) is int and index > 0 and (previous is None or index == previous + 1), "NOT_ADJACENT")
        selling = member.get('kind') == 'selling_point' and bool(member.get('selling_points'))
        general = member.get('kind') in {'hook', 'product_intro'} and member.get('selling_points') == []
        _require(selling or (presentation_group and general), 'NOT_SELLING_POINT')
        _require(type(member["audio_duration_us"]) is int and member["audio_duration_us"] > 0
                 and type(member["target_us"]) is int and member["target_us"] >= member["audio_duration_us"], "AUDIO_INVALID")
        _require(member["start_us"] == cursor and member["end_us"] == cursor + member["target_us"], "DISCONTINUOUS")
        _require(observed.get("index") == index and observed.get("verdict") == "matched"
                 and observed.get("same_product") is True and type(observed.get("time_sensitive")) is bool,
                 "MEMBER_UNCERTAIN")
        required = {p["id"] for p in member["selling_points"]}
        supported = observed.get("supported_point_ids")
        _require(isinstance(supported, list) and set(supported) <= required
                 and (bool(supported) if selling else supported == []), "POINT_UNSUPPORTED")
        if presentation_group:
            _require(observed['time_sensitive'] is False and (not selling or set(supported) == required),
                     'PRESENTATION_MEMBER_UNSUPPORTED')
        for key in ("observation", "reason", "phase"):
            _require(isinstance(observed.get(key), str) and bool(observed[key].strip()), "MEMBER_OBSERVATION_MISSING")
        _require(observed.get("basis") in {"editorial_fit", "visible_result", "readable_label", "product_display"}, "BASIS_INVALID")
        _intervals(observed.get("evidence_intervals_us"), cursor, member["end_us"])
        if context.get("paper_point_checks"):
            samples = [t for t in group.get("frame_times_us") or [] if type(t) is int and cursor <= t < member["end_us"]]
            checks = [f for f in observed.get("claim_checks") or [] if isinstance(f, dict) and all(
                type(f.get(k)) is int and cursor <= f[k] < member["end_us"] for k in ("action_us", "result_us"))]
            _require(paper_claims.reusable(member["selling_points"], {**observed, "claim_checks": checks,
                        "frame_times_us": samples, "frame_clock": group.get("frame_clock")}),
                     "MEMBER_PAPER_EVIDENCE_REQUIRED")
        cursor, previous = member["end_us"], index
    _require(cursor == end, "GROUP_DURATION_CHANGED")
    _require(adjacent([m["index"] for m in members]), "NOT_ADJACENT")
    source_chain([(str(context["source_identity"]["path"]), m["start_us"], m["end_us"]) for m in members])
    if context.get("category") == "weipin" and tissue_press_missing(
            [member.get("text") for member in members],
            [review.get(key) for key in ("demonstration_observation", "observation")]
            + [row.get("observation") for row in observations]):
        _require(False, "TISSUE_PRESS_REQUIRED")
    return group


def member_errors(item, index):
    """Every slice keeps its own observed evidence and the full joint observation."""
    receipt = item.get("ai_selection") or {}
    group = item.get("continuity_group")
    if is_experiment(group) or is_experiment(receipt.get("continuity_group")):
        return _experiment_member_errors(item, index)
    if group is None and receipt.get("continuity_group") is None:
        return (["CONTINUITY_GROUP_MISSING"] if item.get("action_completeness_scope") in {
                    "continuous_sentence_group", "paired_experiment_group"}
                or receipt.get("action_completeness_scope") in {
                    "continuous_sentence_group", "paired_experiment_group"} else [])
    try:
        validate(group)
        _require(group == receipt.get("continuity_group"), "RECEIPT_CHANGED")
        context = group["input"]
        member = next(m for m in context["members"] if m["index"] == index)
        observed = next(m for m in group["review"]["members"] if m["index"] == index)
        _require(not item.get("multi_shot") and item.get("text") == member["text"], "MEMBER_CHANGED")
        _require(receipt.get("source_identity") == context["source_identity"]
                 and item.get("shot_id", item.get("temporary_shot_id")) == context["shot_id"], "SOURCE_CHANGED")
        _require(receipt.get("window_us") == {"start": member["start_us"], "end": member["end_us"]}
                 and item.get("audio_duration_us") == member["audio_duration_us"]
                 and item.get("video_speed") == 1, "ALLOCATION_CHANGED")
        # Point IDs express coverage, not sequence; assembly canonicalizes their order.
        # Compare only this field as a set, without rewriting the original observation.
        supported = receipt.get("supported_point_ids")
        _require(isinstance(supported, list)
                 and set(supported) == set(observed["supported_point_ids"]), "MEMBER_OBSERVATION_CHANGED")
        for key in ("evidence_intervals_us", "observation", "reason", "basis", "time_sensitive"):
            _require(receipt.get(key) == observed.get(key), "MEMBER_OBSERVATION_CHANGED")
        _require(item.get("selling_points") == member["selling_points"], "POINTS_CHANGED")
    except (ValueError, KeyError, TypeError, StopIteration, OverflowError) as exc:
        return [str(exc) if str(exc).startswith("CONTINUITY_") else "CONTINUITY_INVALID"]
    return []


def _validate_experiment(group):
    context, review = group["input"], group["review"]
    members, observed = context["members"], review["members"]
    _require(isinstance(members, list) and members and adjacent([m["index"] for m in members]),
             "NOT_ADJACENT")
    _require(isinstance(observed, list) and len(observed) == len(members), "MEMBERS_INVALID")
    _require(review.get("verdict") == "matched" and all(review.get(k) is True for k in (
        "same_product", "same_demonstration", "same_selling_point", "semantic_continuity",
        "complete_action", "result_preserved")), "JOINT_REVIEW_UNCERTAIN")
    for key in ("shared_point", "product_observation", "demonstration_observation", "observation", "reason"):
        _require(isinstance(review.get(key), str) and bool(review[key].strip()), "OBSERVATION_MISSING")
    _require(type(review.get("confidence")) in (int, float) and math.isfinite(review["confidence"])
             and .6 <= review["confidence"] <= 1, "CONFIDENCE_INVALID")
    roles = [m.get("experiment_role") for m in members]
    _require(set(roles) <= {"absorption", "rewet", "followup", "bridge"}
             and bool({"absorption", "rewet"}.intersection(roles))
             and ("rewet" not in roles or "absorption" not in roles or roles.index("absorption") < roles.index("rewet")), "EXPERIMENT_TOPIC_CHANGED")
    sources = context["sources"]
    allowed_speedup = context.get("allow_experiment_phase_speedup") is True
    _require("allow_experiment_phase_speedup" not in context or allowed_speedup, "EXPERIMENT_SPEED_AUTHORIZATION_INVALID")
    pair = group["evidence"]["pair"]
    _require(pair.get("observation", {}).get("verdict") == "matched", "EXPERIMENT_PAIR_UNCERTAIN")
    checks = pair["observation"].get("comparisons", {})
    _require(set(checks) == {"product", "setup", "material_state", "verification_correspondence"}
             and all(c.get("status") == "consistent" and c.get("observed") for c in checks.values()),
             "EXPERIMENT_PAIR_UNCERTAIN")
    paired = tuple(m["samples"]["original"]["path"] for m in pair["members"])
    _require(len(paired) == 2, "EXPERIMENT_PAIR_UNCERTAIN")
    chain = []
    phase_cuts = []
    for member, row in zip(members, observed):
        _require(type(member["audio_duration_us"]) is int and member["audio_duration_us"] > 0
                 and type(member["target_us"]) is int and member["target_us"] >= member["audio_duration_us"],
                 "AUDIO_INVALID")
        _require(row.get("index") == member["index"] and row.get("verdict") == "matched"
                 and row.get("same_product") is True and type(row.get("time_sensitive")) is bool,
                 "MEMBER_UNCERTAIN")
        required = {p["id"] for p in member["selling_points"]}
        supported = row.get("supported_point_ids")
        _require(isinstance(supported, list) and set(supported) <= required
                 and (bool(supported) or member["kind"] != "selling_point"), "POINT_UNSUPPORTED")
        for key in ("observation", "reason", "phase"):
            _require(isinstance(row.get(key), str) and bool(row[key].strip()), "MEMBER_OBSERVATION_MISSING")
        _require(row.get("basis") in {"editorial_fit", "visible_result", "readable_label", "product_display"},
                 "BASIS_INVALID")
        parts = member["parts"]
        _require(bool(parts) and isinstance(row.get("parts"), list) and len(parts) == len(row["parts"]),
                 "MEMBERS_INVALID")
        _require(sum(p["target_us"] for p in parts) == member["target_us"], "GROUP_DURATION_CHANGED")
        for part, fact in zip(parts, row["parts"]):
            source = sources[part["shot_id"]]
            start, end, target = part["start_us"], part["end_us"], part["target_us"]
            _require(type(start) is int and type(end) is int and type(target) is int and target > 0
                     and source["start_us"] <= start < end <= source["end_us"], "SOURCE_BOUNDARY")
            _require(source["identity"] == part["source_identity"] and source["identity"]["path"] in paired,
                     "SOURCE_CHANGED")
            speed = (end - start) / target
            _require(1 - 2 / target <= speed and (allowed_speedup or speed <= 3 + 2 / target)
                     and (allowed_speedup or part["process"] is True or abs(end - start - target) <= 2)
                     and (allowed_speedup or not row["time_sensitive"] or abs(end - start - target) <= 2), "ALLOCATION_CHANGED")
            if allowed_speedup:
                _require(part.get("experiment_phase") in {"context", "pour", "absorb", "press", "lift", "result"},
                         "EXPERIMENT_PHASE_INVALID")
                phase_cuts.append(part)
            _require(isinstance(fact.get("observation"), str) and bool(fact["observation"].strip()),
                     "MEMBER_OBSERVATION_MISSING")
            _intervals(fact.get("evidence_intervals_us"), start, end)
            chain.append((source["identity"]["path"], start, end))
    source_chain(chain, (paired,))
    if allowed_speedup:
        _validate_visible_phases(group, phase_cuts)
    if (allowed_speedup or context.get("category") == "weipin") and tissue_press_missing(
            [member.get("text") for member in members],
            [review.get(key) for key in ("demonstration_observation", "observation")]
            + [row.get("observation") for row in observed]
            + [part.get("observation") for row in observed for part in row["parts"]], required=allowed_speedup):
        by_event = {event: any(tissue_event_observed(fact["observation"], event)
                              for member, row in zip(members, observed)
                              for part, fact in zip(member["parts"], row["parts"])
                              if part.get("experiment_phase") == event) for event in ("press", "lift")}
        _require(allowed_speedup and all(by_event.values()), "TISSUE_PRESS_REQUIRED")
    return group


def experiment_minimum_frames(phase, fps, result_frames=15):
    if phase == "result":
        return result_frames
    if phase == "absorb":
        return max(2, math.ceil(0.3 * fps))
    return 1 if phase == "context" else 2


def _validate_visible_phases(group, cuts):
    from itertools import groupby
    context = group["input"]
    _require(context["rules"]["category"] == "weipin", "EXPERIMENT_SPEED_AUTHORIZATION_INVALID")
    fps = context["fps"]
    _require(type(fps) in (float, int) and math.isfinite(fps) and fps > 0, "EXPERIMENT_FPS_INVALID")
    required = ("pour", "absorb", "press", "lift", "result")
    stage_cuts = [(name, list(parts)) for name, parts in groupby(cuts, key=lambda p: p["experiment_phase"])
                  if name != "context"]
    _require(tuple(name for name, _ in stage_cuts) == required, "EXPERIMENT_COMPLETE_CHAIN_REQUIRED")
    members = group["evidence"]["pair"]["members"]
    observations = group["evidence"]["motion"]["observations"]
    for name, parts in stage_cuts:
        side = 0 if name in ("pour", "absorb") else 1
        source, observation = members[side]["samples"], observations[side]
        events = [s for s in observation["segments"] if s["kind"] == name]
        _require(bool(events), "EXPERIMENT_COMPLETE_CHAIN_REQUIRED")
        first = events[0]["first_frame"]
        after = events[-1]["last_frame"] + 1
        frames = source["frames"]
        end = (frames[after]["pts_us"] if after <= observation["effective_window_frame_ids"][1]
               else min(source["source_end_us"], frames[after - 1]["pts_us"] + 16_667))
        _require(all(p["source_identity"] == source["original"] and
                     frames[first]["pts_us"] <= p["start_us"] < p["end_us"] <= end for p in parts),
                 "EXPERIMENT_PHASE_WINDOW_CHANGED")
        cropping = (context.get("source_selection") or [None])[0] or {}
        focused_pour = name == "pour" and cropping.get("coverage") == "absorption_focus"
        _require((focused_pour or parts[0]["start_us"] == frames[first]["pts_us"])
                 and parts[-1]["end_us"] == end
                 and all(a["end_us"] == b["start_us"] for a, b in zip(parts, parts[1:])),
                 "EXPERIMENT_PHASE_WINDOW_CHANGED")
        minimum = math.ceil(experiment_minimum_frames(name, fps) * 1_000_000 / fps)
        _require(sum(p["target_us"] for p in parts) >= minimum, "EXPERIMENT_PHASE_VISIBILITY_TOO_SHORT")


def _experiment_member_errors(item, index):
    receipt = item.get("ai_selection") or {}
    group = item.get("continuity_group")
    try:
        validate(group)
        _require(group == receipt.get("continuity_group"), "RECEIPT_CHANGED")
        member = next(m for m in group["input"]["members"] if m["index"] == index)
        observed = next(m for m in group["review"]["members"] if m["index"] == index)
        _require(item.get("text") == member["text"], "MEMBER_CHANGED")
        if item.get("multi_shot"):
            _require(len(item.get("span_parts") or []) == len(member["parts"]), "MEMBERS_INVALID")
            for part, cut in zip(item["span_parts"], member["parts"]):
                _require((part.get("ai_selection") or {}).get("window_us") ==
                         {"start": cut["start_us"], "end": cut["end_us"]}, "ALLOCATION_CHANGED")
        else:
            matches = [(p, fact) for p, fact in zip(member["parts"], observed["parts"])
                       if receipt.get("shot_id") == p["shot_id"] and receipt.get("window_us") ==
                       {"start": p["start_us"], "end": p["end_us"]}]
            _require(len(matches) == 1, "ALLOCATION_CHANGED")
            cut, fact = matches[0]
            _require(receipt.get("source_identity") == cut["source_identity"]
                     and receipt.get("evidence_intervals_us") == fact["evidence_intervals_us"]
                     and receipt.get("observation") == fact["observation"]
                     and receipt.get("time_sensitive") == observed["time_sensitive"]
                     and set(receipt.get("supported_point_ids") or []) == set(observed["supported_point_ids"])
                     and abs(float(item.get("video_speed", 0)) -
                             (cut["end_us"] - cut["start_us"]) / cut["target_us"]) < 1e-8,
                     "MEMBER_OBSERVATION_CHANGED")
    except (ValueError, KeyError, TypeError, StopIteration, OverflowError) as exc:
        return [str(exc) if str(exc).startswith("CONTINUITY_") else "CONTINUITY_INVALID"]
    return []


def sequence_errors(segments):
    errors = []
    for index, item in enumerate(segments, 1):
        group = item.get("continuity_group")
        errors.extend(member_errors(item, index))
        if not group or errors:
            continue
        for member in group["input"]["members"]:
            target = member["index"] - 1
            if target >= len(segments) or segments[target].get("continuity_group") != group:
                errors.append("CONTINUITY_GROUP_INCOMPLETE")
                break
    return list(dict.fromkeys(errors))
