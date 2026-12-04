from bisect import bisect_left, bisect_right
from functools import lru_cache
from itertools import combinations
from operator import itemgetter

from . import shot_analyzer, timing_contract


def solve(shot, facts, duration, manifest, *, tail_pad_s):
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


def continuing_options(indices, options_by_line, frame_us):
    """Point the editor to existing, non-replayed full windows in source order."""
    following = {}
    for index in indices[1:]:
        shots = {}
        for option in options_by_line[index]:
            window = option["full_window_us"]
            if window:
                shots.setdefault(option["shot"], []).append((window["start"], window["end"], option["id"]))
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
        identity = (option["shot"], first["start"], first["end"]) if first else None
        if not first or identity in offered:
            continue
        tail = suffix(1, option["shot"], first["end"])
        if tail is not None:
            offered.add(identity)
            sequences.append([option["id"], *tail])
        # These are prompt examples. All individual options remain available.
        if len(sequences) == 16:
            break
    return sequences


def compact_menu(menu):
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
