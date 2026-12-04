"""Find reusable source observations by the SHA-256 of the original footage."""
from pathlib import Path
import os

from .. import ai_editor_contract as contract
from ..runtime.file_safety import file_lock
from . import material_cache


def root():
    configured = os.environ.get("JY_SOURCE_LIBRARY")
    if configured:
        return None if configured.casefold() == "off" else Path(configured)
    local = Path("D:/jy_material_library")
    return local if os.name == "nt" and local.is_dir() else None


def save(directory, sha, duration_us, shots):
    if not shots or duration_us <= 0 or any(s.get("source_sha256") != sha or s.get("status") != "ready_for_matching" for s in shots):
        raise ValueError("SOURCE_LIBRARY_IDENTITY_INVALID")
    if not covers_source(shots, duration_us):
        raise ValueError("SOURCE_LIBRARY_INCOMPLETE")
    destination = Path(directory) / "sources" / sha[:2] / (sha + ".json")
    with file_lock(destination, timeout=120):
        previous = material_cache._read(destination)
        paths = {s["video"] for s in shots}
        combined = list(shots)
        if isinstance(previous, dict) and previous.get("source_sha256") == sha and previous.get("duration_us") == duration_us:
            signature = previous.pop("digest", None)
            if signature == contract.digest(previous):
                seen = {(s["source_start"],s["source_end"],contract.digest(s["facts"])) for s in shots}
                for s in previous["shots"]:
                    key = (s["source_start"],s["source_end"],contract.digest(s["facts"]))
                    if s["video"] not in paths and key not in seen:
                        combined.append(s)
                        seen.add(key)
        payload = {"schema": "verified-source-observations-v1", "source_sha256": sha,
                   "duration_us": duration_us, "shots": combined}
        payload["digest"] = contract.digest(payload)
        material_cache._save(destination, payload)


def covers_source(shots, duration_us):
    end = 0
    for s in sorted(shots, key=lambda s: s["source_start"]):
        left, right = (round(s[k] * 1e6) for k in ("source_start", "source_end"))
        if left < 0 or right <= left or left > end or right > duration_us:
            return False
        end = max(end, right)
    return end == duration_us


def remember_complete(originals, rows):
    directory = root()
    if directory is None:
        return
    grouped = {}
    for source, row in zip(originals, rows, strict=True):
        if row.get("status") == "ready_for_matching" and source.get("material_duration_us"):
            grouped.setdefault((row["source_sha256"], source["material_duration_us"]), []).append(row)
    for (sha, duration), shots in grouped.items():
        if covers_source(shots, duration) and load(sha) is None:
            save(directory, sha, duration, shots)


def load(sha):
    directory = root()
    if directory is None:
        return None
    saved = material_cache._read(directory / "sources" / sha[:2] / (sha + ".json"))
    if not isinstance(saved, dict) or saved.get("source_sha256") != sha or saved.get("schema") != "verified-source-observations-v1":
        return None
    signature = saved.pop("digest", None)
    if signature != contract.digest(saved):
        return None
    saved["digest"] = signature
    return saved


def lookup(sha, lo, hi):
    saved = load(sha)
    if saved is None or not 0 <= lo < hi <= saved["duration_us"]:
        return None
    covered_to = lo
    facts, unknown, provenance = {}, [], []
    for shot in sorted(saved["shots"], key=lambda s: s["source_start"]):
        a, z = (round(shot[k] * 1e6) for k in ("source_start", "source_end"))
        if z <= lo or hi <= a:
            continue
        if a > covered_to or shot.get("source_sha256") != sha:
            return None
        covered_to = max(covered_to, z)
        for fact in shot["facts"]:
            if lo <= fact["start_us"] <= fact["last_frame_us"] < fact["end_us"] <= hi:
                facts[contract.digest(fact)] = fact
        for gap in shot["unknown"]:
            left, right = max(lo, gap["start_us"]), min(hi, gap["end_us"])
            if left < right:
                unknown.append({**gap, "start_us": left, "end_us": right})
        if shot.get("observation_provenance"):
            provenance.append(shot["observation_provenance"])
    if covered_to < hi:
        return None
    if not facts and not unknown:
        unknown.append({"start_us":lo, "end_us":hi, "description":"旧表覆盖此区间，已有动作记录跨越当前切点。"})
    return {"facts":list(facts.values()), "unknown":unknown, "source_library_digest":saved["digest"],
            "historical_observations":list(dict.fromkeys(provenance))}


def partition(inputs, base):
    from ..selection import shot_analyzer
    from . import evidence_store
    directory = root()
    if directory is None:
        return [], [], []
    known, missing, aliases = [], [], []
    unseen_by_digest = {}
    for index, source in enumerate(shot_analyzer.manifest_sources(inputs, base)):
        try:
            signature = contract.source_identity(source)
            sha = evidence_store.identity(source)
            saved = load(sha)
        except (OSError, ValueError):
            missing.append(str(source))
            continue
        if saved is None:
            if sha in unseen_by_digest:
                aliases.append((unseen_by_digest[sha], signature, sha, index + 1))
                continue
            missing.append(str(source))
            unseen_by_digest[sha] = str(source)
            continue
        for position,shot in enumerate(saved["shots"], 1):
            known.append({**shot, "shot_id": f"library_{index+1}_{position}_{shot['shot_id']}",
                          "source_identity": signature, "video": signature["path"]})
    return known, missing, aliases


def same_source(signature):
    try:
        return contract.source_identity(signature["path"]) == signature
    except OSError:
        return False
