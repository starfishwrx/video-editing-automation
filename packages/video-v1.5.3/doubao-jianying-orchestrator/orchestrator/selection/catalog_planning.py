"""Precompute source-time options without interpreting a product or its copy."""
from bisect import bisect_right
from itertools import combinations
from operator import itemgetter

from . import shot_analyzer, timing_contract


def solve(shot, facts, duration, manifest, *, tail_pad_s):
    """Use the same unshortened evidence window as catalog_editor._part."""
    frame = timing_contract.frame_us(manifest.get("fps") or 30)
    intervals = [{"start": fact["start_us"],
                  "end": max(fact["end_us"], fact["last_frame_us"] + frame)}
                 for fact in facts]
    observed = {**shot, "selection_mode": "ai_editor",
                "evidence_intervals": [{"start": v["start"] / 1e6, "end": v["end"] / 1e6,
                                        "evidence_source": "catalog_window"} for v in intervals],
                "speed_range_override": [1., 1.]}
    result = shot_analyzer.candidate_window(observed, audio_duration_us=duration,
             manifest={**manifest, "tail_pad_s": tail_pad_s}, time_sensitive=True)
    if not result.ok or any(v["start"] < result.source_start_us or v["end"] > result.source_end_us
                            for v in intervals):
        return None
    return result


def _shot_groups(shot, frame, longest):
    facts = sorted(enumerate(shot["facts"], 1), key=lambda item: (item[1]["start_us"], item[1]["end_us"]))
    groups = []
    for count, limit in ((1, None), (2, 96), (3, 48)):
        eligible = []
        for pos, first in enumerate(facts):
            start = first[1]["start_us"]
            # Subsequent facts are ordered by onset. Once outside the longest
            # sentence they cannot participate in any combination starting here.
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
    """Return full-sentence and multi-part candidates plus their exact fact IDs."""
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
            # The solver fits the outer endpoints. Distinct observations with
            # those endpoints keep their own fact IDs and original source cuts.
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
    """Eliminate facts that cannot fit any sentence, including as a multi-shot part."""
    allowed = {fid for options in options_by_line.values() for option in options for fid in option["facts"]}
    return [{**row, "facts": [fact for fact in row["facts"] if fact["id"] in allowed]}
            for row in inventory if any(fact["id"] in allowed for fact in row["facts"])]


def ids_in_menu(menu):
    """Support both short whole-shot menus and paged fact retrieval."""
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
    """Describe each fact combination once; per-sentence windows stay explicit."""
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

def compact_menu(menu):
    """Keep each observed fact and shot context once, even after paged retrieval."""
    facts, shots = {}, {}
    for entry in menu:
        shot = entry["shot"]
        shots.setdefault(shot, {key: entry.get(key) for key in
                                ("window_s", "overview", "unknown", "prior_uses")})
        members = [entry["fact"]] if isinstance(entry.get("fact"), dict) else entry.get("facts", [])
        for fact in members:
            facts[fact["id"]] = {key: value for key, value in fact.items() if key != "id"}
    return {"shots": shots, "facts": facts}


def preserve_labels(menu, eligible_inventory):
    """Do not discard readable catalog labels solely through paged retrieval."""
    kept = ids_in_menu(menu)
    result = list(menu)
    for row in eligible_inventory:
        additions = [fact for fact in row["facts"]
                     if isinstance(fact.get("label"), str) and fact["label"].strip()
                     and fact["id"] not in kept]
        if additions:
            result.append({**row, "facts": additions})
            kept.update(fact["id"] for fact in additions)
    return result
