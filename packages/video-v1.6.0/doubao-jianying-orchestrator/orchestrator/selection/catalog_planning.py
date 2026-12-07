from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from functools import lru_cache
from itertools import combinations
from operator import itemgetter
import re

from .. import ai_editor_contract as contract
from ..policy import catalog_points
from . import shot_analyzer, timing_contract, usage_ledger


def waist_sources(table):
    annotations = table.get("selling_point_annotations", {}).get("by_source", {})
    return {path for path, note in annotations.items() if "腰腹卖点" in note.get("manual_folders", [])}


def chafe_display_options(lines, options, table):
    annotations = table.get("selling_point_annotations", {}).get("by_source", {})
    wrap_sources = {s["shot_id"] for s in table["shots"]
                    if "360°全包裹" in annotations.get(s["video"], {}).get("manual_folders", [])}
    if not wrap_sources:
        return options
    leg_facts = {f"{s['shot_id']}/{i}" for s in table["shots"] if s["shot_id"] in wrap_sources
                 for i, fact in enumerate(s["facts"], 1) if "leg_edge" in fact.get("selling_point_tags", [])}
    for line in lines:
        if re.search(r"不.{0,2}磨(?:大)?腿|防磨腿", line["text"]):
            index = line["index"]
            candidates = [o for o in options[index] if o["shot"] in wrap_sources and o["full_window_us"]]
            options[index] = [o for o in candidates if leg_facts.intersection(o["facts"])] or candidates
            line["visual_direction"] = "用360°全包裹组展示裤体侧围或腿口贴合。用illustration，保留未证实的穿着感受。"
    return options


def focused_options(lines, options, evidence, table):
    annotations = table.get("selling_point_annotations", {}).get("by_source", {})
    manual_waist = waist_sources(table)
    fact_points = {fid: catalog_points.fact_points(fact) for fid, (_, fact) in evidence.items()}
    for line in lines:
        focus = line.get("visual_focus")
        if not focus:
            continue
        choices = options[line["index"]]
        if focus == "waist_elasticity" and manual_waist:
            line["manual_waist_only"] = True
            choices = [o for o in choices if evidence[o["facts"][0]][0]["video"] in manual_waist]
            options[line["index"]] = choices
        if focus == "individual_seal":
            line["fallback_visual_focus"] = "packaging_display"
        wanted = {focus, line.get("fallback_visual_focus")}
        matching = [o for o in choices if any(wanted & fact_points[fid] for fid in o["facts"])]
        if not matching:
            continue

        def rank(option):
            shot, _ = evidence[option["facts"][0]]
            manual = annotations.get(shot["video"], {}).get("manual_folders", [])
            facts = [evidence[fid][1] for fid in option["facts"] if wanted & fact_points[fid]]
            return (option["full_window_us"] is None,
                    not any(focus in fact_points[fid] for fid in option["facts"]),
                    not any(focus in f.get("reviewed_visual_claims", []) for f in facts),
                    not any(focus in catalog_points.MANUAL.get(folder, ()) for folder in manual),
                    -max(f["confidence"] for f in facts), -len(facts))

        options[line["index"]] = sorted(matching, key=rank)
    return options


def _waist_group_candidate(members, shot, manifest):
    facts = [(i, fact) for i, fact in enumerate(shot["facts"], 1)
             if fact.get("verified_decoded_pts") is True
             and "waist_elasticity" in fact.get("reviewed_visual_claims", [])
             and fact.get("waist_phase") in {"stretch", "expanded", "release"}]
    facts.sort(key=lambda item: item[1]["start_us"])
    if (len(facts) != len(members) or facts[0][1]["waist_phase"] != "stretch"
            or any(fact["waist_phase"] == "stretch" for _, fact in facts[1:])):
        return None
    if any(catalog_points.requires_waist_release(line.get("approved_visual")) and fact["waist_phase"] != "release"
           for line, (_, fact) in zip(members, facts)):
        return None
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    pad = timing_contract.us_of(manifest.get("tail_pad_s"), timing_contract.DEFAULT_TAIL_PAD_US)
    lengths = [line["audio_us"] + pad for line in members]
    total = sum(lengths)
    lo = round(shot["source_start"] * 1e6)
    hi = round(shot["source_end"] * 1e6) - total
    offset = 0
    for (_, fact), length in zip(facts, lengths):
        lo = max(lo, max(fact["end_us"], fact["last_frame_us"] + frame) - offset - length)
        hi = min(hi, fact["start_us"] - offset)
        offset += length
    if lo > hi:
        return None
    start = max(lo, min(hi, facts[0][1]["start_us"] - 300_000))
    windows = {}
    for line, (fact_id, _), length in zip(members, facts, lengths):
        index = line["index"]
        windows[index] = {"id": f"{index}:waist", "shot": shot["shot_id"],
                          "facts": [f'{shot["shot_id"]}/{fact_id}'],
                          "min_audio_us": line["audio_us"],
                          "full_window_us": {"start": start, "end": start + length}}
        start += length
    return windows


def bind_waist_groups(groups, lines, options, evidence, table, manifest, *, frozen=(), rejected=None, history=None):
    """Bind adjacent waist claims to one reviewed take from the manual category."""
    manual = waist_sources(table)
    if not manual:
        return []
    rejected, history = rejected or {}, history or {}
    by_index = {line["index"]: line for line in lines}
    source_ids = {shot["video"]: shot.get("source_sha256") or shot["video"] for shot in table["shots"]}
    reserved = {source_ids.get(part["video"], part["video"])
                for segment in (frozen or {}).values() for part in segment.get("span_parts") or [segment]}
    shots = [shot for shot in table["shots"] if shot["video"] in manual]
    windows_by_index, results = {}, []
    for group in groups:
        indices = group["indices"]
        members = [by_index.get(index, {}) for index in indices]
        if not all(line.get("manual_waist_only") for line in members):
            continue
        if frozen and all(index in frozen for index in indices):
            continue
        if frozen and any(index in frozen for index in indices):
            raise ValueError("CATALOG_WAIST_REFILL_REQUIRES_WHOLE_GROUP")
        offers = []
        for shot in shots:
            if source_ids[shot["video"]] in reserved or any(shot["shot_id"] in rejected.get(i, ()) for i in indices):
                continue
            windows = _waist_group_candidate(members, shot, manifest)
            if windows:
                offers.append((shot, windows))
        chosen, windows = min(
            offers, key=lambda item: (bool(history.get(item[0]["shot_id"])),
                                       -min(f["confidence"] for f in item[0]["facts"])),
            default=({}, {}))
        if chosen:
            reserved.add(source_ids[chosen["video"]])
        results.append({"indices": indices, "shot_id": chosen.get("shot_id"), "source": chosen.get("video"),
                        "windows": {i: option["full_window_us"] for i, option in windows.items()}})
        for line in members:
            index = line["index"]
            line["waist_group_member"] = True
            option = windows.get(index)
            windows_by_index[index] = option
            if option:
                line["waist_source_window"] = option["full_window_us"]
    if windows_by_index:
        used_sources = {source_ids[result["source"]] for result in results if result["source"]}
        for index, choices in options.items():
            if index in windows_by_index:
                option = windows_by_index[index]
                options[index] = [option] if option else []
            elif index not in frozen:
                options[index] = [option for option in choices
                                  if source_ids[evidence[option["facts"][0]][0]["video"]] not in used_sources]
    return results


def focus_repair_options(choices, evidence, focus):
    """Bound paid repairs by offering verified full windows from distinct sources first."""
    by_source = defaultdict(list)
    for option in choices:
        if option["full_window_us"] and any(
                focus in catalog_points.fact_points(evidence[fid][1]) for fid in option["facts"]):
            shot = evidence[option["facts"][0]][0]
            by_source[shot.get("source_sha256") or shot["video"]].append(option)
    return list(_round_robin(by_source.values()))


def display_sources(shots):
    result = {}
    for shot in shots:
        path = usage_ledger._norm_path(shot.get("video"))
        if "产品展示" in path.split("/")[:-1]:
            result[shot["shot_id"]] = shot.get("source_sha256") or path
    return result


def _round_robin(groups):
    active = deque(iter(group) for group in groups)
    while active:
        group = active.popleft()
        item = next(group, None)
        if item is not None:
            yield item
            active.append(group)


def display_window_order(shots, sources, manifest, history):
    """Vary interchangeable display candidates by order, preserving the observed windows."""
    task, draft = usage_ledger._identity(manifest)
    seed = task or draft
    if not sources or not seed:
        return shots
    groups = defaultdict(list)
    for shot in shots:
        if source := sources.get(shot["shot_id"]):
            groups[source].append(shot)

    def source_rank(source):
        used = any(history.get(shot["shot_id"]) for shot in groups[source])
        return used, contract.digest([seed, source])

    def window_rank(shot):
        return bool(history.get(shot["shot_id"])), contract.digest([seed, shot["shot_id"]])

    varied = _round_robin(sorted(groups[source], key=window_rank)
                          for source in sorted(groups, key=source_rank))
    return [next(varied) if shot["shot_id"] in sources else shot for shot in shots]


def spread_display_options(options, sources, manifest, history):
    """Offer one feasible choice per source before repeating a source's other facts."""
    if not sources:
        return options
    task, draft = usage_ledger._identity(manifest)
    seed = task or draft

    @lru_cache(maxsize=None)
    def preference(facts):
        return contract.digest([seed, facts])

    def option_rank(choice):
        window = choice["full_window_us"]
        replay = window and any(prior["start_us"] < window["end"] and prior["end_us"] > window["start"]
                                for prior in history.get(choice["shot"], []))
        return window is None, bool(replay), preference(tuple(choice["facts"]))

    result = {}
    for index, choices in options.items():
        groups = defaultdict(list)
        for choice in choices:
            if source := sources.get(choice["shot"]):
                groups[source].append(choice)
        if seed:
            for group in groups.values():
                group.sort(key=option_rank)
        varied = _round_robin(groups.values())
        result[index] = [next(varied) if choice["shot"] in sources else choice for choice in choices]
    return result


def solve(shot, facts, duration, manifest, *, tail_pad_s, source_window=None):
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    intervals = [{"start": fact["start_us"],
                  "end": max(fact["end_us"], fact["last_frame_us"] + frame)}
                 for fact in facts]
    if any(catalog_points.incomplete_action(fact) for fact in facts):
        return None
    observed = {**shot, "selection_mode": "ai_editor",
                "evidence_intervals": [{"start": v["start"] / 1e6, "end": v["end"] / 1e6,
                                        "evidence_source": "catalog_window"} for v in intervals],
                "speed_range_override": [1., 1.]}
    settings = {**manifest, "tail_pad_s": tail_pad_s}
    if source_window is not None:
        start, end = source_window["start"], source_window["end"]
        if not round(shot["source_start"] * 1e6) <= start < end <= round(shot["source_end"] * 1e6):
            return None
        result = timing_contract.solve_window(timing_contract.WindowRequest(
            source_in_us=start, source_out_us=end, audio_duration_us=duration,
            tail_pad_us=timing_contract.us_of(tail_pad_s, 0), speed_min=1, speed_max=1,
            head_guard_us=0, tail_guard_us=0,
            preferred_start_us=start, fps=manifest.get("fps") or 30, exact_source_timing=True,
            evidence_start_us=min(v["start"] for v in intervals),
            evidence_end_us=max(v["end"] for v in intervals)))
        return result if result.ok and result.source_end_us == end else None
    result = shot_analyzer.candidate_window(observed, audio_duration_us=duration,
                                           manifest=settings, time_sensitive=True)
    # Archived observations are already cut to the visible action. The generic
    # head/tail trim is for whole footage and can hide the recorded boundary.
    if not result.ok and shot["source_start"] > 0 and "_archive_" in shot["shot_id"]:
        result = shot_analyzer.candidate_window(observed, audio_duration_us=duration, time_sensitive=True,
            manifest={**settings, "head_trim_s": 0, "tail_trim_s": 0})
    if not result.ok or any(v["start"] < result.source_start_us or v["end"] > result.source_end_us
                            for v in intervals):
        return None
    return result


def _shot_groups(shot, frame, longest):
    facts = sorted(((n, fact) for n, fact in enumerate(shot["facts"], 1)
                    if not catalog_points.incomplete_action(fact)),
                   key=lambda item: (item[1]["start_us"], item[1]["end_us"]))
    groups = []
    for count, limit in ((1, None), (2, 96), (3, 48)):
        eligible = []
        for pos, first in enumerate(facts):
            start = first[1]["start_us"]
            stop = bisect_right(facts, start + longest, lo=pos + 1, key=lambda item: item[1]["start_us"])
            for rest in combinations(facts[pos + 1:stop], count - 1):
                members = (first, *rest)
                end = max(max(f["end_us"], f["last_frame_us"] + frame) for _, f in members)
                if end - start <= longest:
                    eligible.append((end - start, start, members))
        if limit:
            eligible.sort(key=itemgetter(0, 1))
        groups.append((limit, eligible))
    return groups


def options(lines, table, manifest):
    durations = {line["index"]: line["audio_us"] for line in lines}
    result = {index: [] for index in durations}
    if not durations:
        return result
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    longest = max(durations.values())
    full_pad = manifest.get("tail_pad_s", shot_analyzer.NARRATION_TAIL_PAD)
    for shot in table["shots"]:
        groups = _shot_groups(shot, frame, longest)
        windows = {}

        def window(members, start, span, duration, full):
            key = (start, span, duration, full)
            if key not in windows:
                windows[key] = solve(shot, [fact for _, fact in members], duration, manifest,
                                     tail_pad_s=full_pad if full else 0)
            return windows[key]

        for index, duration in durations.items():
            choices = result[index]
            for limit, candidates in groups:
                if limit:
                    size = bisect_right(candidates, duration, key=itemgetter(0))
                    indices = (range(size) if size <= limit else
                               (round(i * (size - 1) / (limit - 1)) for i in range(limit)))
                else:
                    indices = range(len(candidates))
                for i in indices:
                    span, start, members = candidates[i]
                    minimum = max(frame, span)
                    if minimum > duration:
                        continue
                    fitted = window(members, start, span, duration, True)
                    if fitted is None and window(members, start, span, minimum, False) is None:
                        continue
                    choices.append({"id": f"{index}:{len(choices) + 1}", "shot": shot["shot_id"],
                                    "facts": [f'{shot["shot_id"]}/{n}' for n, _ in members],
                                    "min_audio_us": minimum,
                                    "full_window_us": ({"start": fitted.source_start_us,
                                                        "end": fitted.source_end_us} if fitted else None)})
    return result


def filter_menu(inventory, options_by_line):
    allowed = {fid for options in options_by_line.values() for option in options for fid in option["facts"]}
    return [{**row, "facts": [fact for fact in row["facts"] if fact["id"] in allowed]}
            for row in inventory if any(fact["id"] in allowed for fact in row["facts"])]


def ids_in_menu(menu):
    found = set()
    for entry in menu:
        if isinstance(entry.get("fact"), dict):
            found.add(entry["fact"]["id"])
        for fact in entry.get("facts", []):
            found.add(fact["id"])
    return found


def available(options_by_line, menu):
    allowed = ids_in_menu(menu)
    return {index: [option for option in values if all(fid in allowed for fid in option["facts"])]
            for index, values in options_by_line.items()}

def share(options_by_line):
    groups, per_line = {}, {}
    for index, options in options_by_line.items():
        per_line[index] = []
        for option in options:
            key = tuple(option["facts"])
            if key not in groups:
                groups[key] = {"id": f'o{len(groups) + 1}', "facts": list(key),
                               "shot": option["shot"], "min_audio_us": option["min_audio_us"],
                               "full_windows": [], "part_only": []}
            shared = groups[key]
            full = option["full_window_us"]
            if full:
                shared["full_windows"].append([index, full["start"], full["end"]])
            else:
                shared["part_only"].append(index)
            per_line[index].append({**option, "id": shared["id"]})
    return list(groups.values()), per_line


def continuing_options(indices, options_by_line, frame_us, source_ids=None):
    source_ids = source_ids or {}
    following = {}
    for index in indices[1:]:
        shots = {}
        for option in options_by_line[index]:
            window = option["full_window_us"]
            if window:
                source = source_ids.get(option["shot"], option["shot"])
                shots.setdefault(source, []).append((window["start"], window["end"], option["id"]))
        following[index] = {shot: sorted(rows) for shot, rows in shots.items()}

    @lru_cache(maxsize=None)
    def suffix(position, shot, end):
        if position == len(indices):
            return ()
        rows = following[indices[position]].get(shot, [])
        lo = bisect_left(rows, end, key=itemgetter(0))
        hi = bisect_right(rows, end + frame_us, key=itemgetter(0))
        for _, out, oid in rows[lo:hi]:
            tail = suffix(position + 1, shot, out)
            if tail is not None:
                return (oid, *tail)
        return None

    sequences = []
    offered = set()
    for option in options_by_line[indices[0]]:
        first = option["full_window_us"]
        source = source_ids.get(option["shot"], option["shot"])
        identity = (source, first["start"], first["end"]) if first else None
        if not first or identity in offered:
            continue
        tail = suffix(1, source, first["end"])
        if tail is not None:
            offered.add(identity)
            sequences.append([option["id"], *tail])
        if len(sequences) == 16:
            break
    return sequences


def compact_menu(menu):
    facts, shots = {}, {}
    for entry in menu:
        shot = entry["shot"]
        shots.setdefault(shot, {key: entry.get(key) for key in
                                ("window_s", "overview", "unknown", "prior_uses")})
        if "display_source" in entry:
            shots[shot]["display_source"] = entry["display_source"]
        members = [entry["fact"]] if isinstance(entry.get("fact"), dict) else entry.get("facts", [])
        for fact in members:
            facts[fact["id"]] = {key: value for key, value in fact.items() if key != "id"}
    return {"shots": shots, "facts": facts}


def preserve_labels(menu, eligible_inventory, wanted_points=()):
    kept = ids_in_menu(menu)
    result = list(menu)
    for row in eligible_inventory:
        additions = [fact for fact in row["facts"] if fact["id"] not in kept and (
            isinstance(fact.get("label"), str) and fact["label"].strip()
            or set(wanted_points).intersection(catalog_points.fact_points(fact)))]
        if additions:
            result.append({**row, "facts": additions})
            kept.update(fact["id"] for fact in additions)
    return result
