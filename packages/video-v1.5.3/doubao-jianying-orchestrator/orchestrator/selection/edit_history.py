"""Actual source windows available to the editor for this product."""
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import hashlib
import os

from . import usage_ledger
from ..runtime.file_safety import locked_json_update


def _product(manifest):
    nested = manifest.get("manifest")
    fields = dict(nested) if isinstance(nested, dict) else {}
    fields.update({k: v for k, v in manifest.items() if isinstance(v, str) and v.strip()})
    product = fields.get("product_id") or fields.get("product_key") or fields.get("product")
    sku = str(fields.get("sku") or "").strip().casefold()
    if not product and sku:
        product = "sku:" + str(fields.get("brand") or "").strip() + "/" + sku
    return (str(product or "").strip().casefold(), sku)


def _path(manifest):
    ledger = manifest.get("usage_ledger_path")
    product, sku = _product(manifest)
    if not ledger or not product:
        return None
    token = hashlib.sha256((product + "\0" + sku).encode()).hexdigest()[:24]
    root = os.environ.get("JY_EDIT_HISTORY_ROOT")
    directory = Path(root) / ".cache" if root else Path(ledger).parent
    return directory / f"edit_history_{token}.json"


def _signature(video):
    try:
        stat = Path(video).stat()
    except OSError:
        return None
    return [stat.st_size, stat.st_mtime_ns]


def record(manifest, cuts, segments):
    path = _path(manifest)
    task, draft = usage_ledger._identity(manifest)
    if path is None or not draft:
        return
    windows = [{k: cut[k] for k in ("video", "start_us", "end_us")}
               for cut in usage_ledger.segment_uses(cuts)]
    signatures = {w["video"]: _signature(w["video"]) for w in windows}
    for window in windows:
        window["signature"] = signatures[window["video"]]
    if windows and segments:
        segment = next((s for s in segments if not s.get("visual_missing")), {})
        first = next(iter(segment.get("span_parts") or [segment]), {})
        receipt = first.get("ai_selection") or {}
        if (usage_ledger._norm_path(first.get("video")) == usage_ledger._norm_path(windows[0]["video"])
                and receipt.get("judgment") == "matched" and isinstance(receipt.get("observation"), str)):
            windows[0]["scene_observation"] = receipt["observation"][:240]
    entry = {"draft": draft, "record_id": manifest.get("record_id") or task,
             "batch": manifest.get("batch_id"), "windows": windows,
             "work_root": os.environ.get("JY_WORK_ROOT") or str(Path(manifest["usage_ledger_path"]).parent.parent)}
    def replace(data):
        data = dict(data or {})
        data[draft] = entry
        return data
    locked_json_update(path, replace, default={})


def _state(done, draft, old_batch, batch, *, placed):
    if (done.get("distribution_status") in {"VERIFIED", "GROUPED_VERIFIED", "SHIPPED_VERIFIED"}
            and any(isinstance(r, dict) and r.get("draft_name") == draft and r.get("distribution_verified") is True
                    for r in done.get("distribution_receipts") or [])):
        return "delivered"
    if old_batch and old_batch == batch and placed:
        return "batch_drafts"
    if old_batch and old_batch == batch:
        retained = [*(done.get("drafts") or []), *(done.get("local_only_drafts") or [])]
        if draft in retained:
            return "batch_drafts"
    return None


def _legacy_uses(pool, sources):
    for uses in (usage_ledger._read(pool).get("shots") or {}).values():
        for use in uses if isinstance(uses, list) else []:
            if not isinstance(use, dict) or use.get("reserved"):
                continue
            for window in use.get("windows") or [use]:
                if isinstance(window, dict) and usage_ledger._norm_path(window.get("video")) in sources:
                    yield use, window


def _placed_windows(manifest, path, sources):
    drafts = usage_ledger._read(path)
    current, batch = manifest.get("draft_name"), manifest.get("batch_id")
    pool_path = Path(manifest["usage_ledger_path"])
    root = Path(os.environ.get("JY_WORK_ROOT") or pool_path.parent.parent)

    @lru_cache(maxsize=None)
    def read(work, record, filename):
        if not isinstance(record, str) or Path(record).name != record or record in ("", ".", ".."):
            return {}
        return usage_ledger._read(work / record / filename)

    for draft, entry in drafts.items():
        if draft == current or not isinstance(entry, dict):
            continue
        done = read(Path(entry.get("work_root") or root), entry.get("record_id"), "done.json")
        state = _state(done, draft, entry.get("batch"), batch, placed=True)
        if state:
            for index, window in enumerate(entry.get("windows") or []):
                yield window, draft, state, index == 0

    # Before product history, source windows were grouped by material pool.
    # Legacy ledgers have no cut position, so opening use is unknown.
    pools = {p: path.parent.parent for p in path.parent.glob("shot_usage_*.json")}
    pools.update({p: root for p in pool_path.parent.glob("shot_usage_*.json")})
    pools[pool_path] = root
    for pool, work in pools.items():
        for use, window in _legacy_uses(pool, sources):
            task, draft = use.get("task"), use.get("draft")
            if not draft or draft == current or draft in drafts:
                continue
            old = read(work, task, "task.json")
            if _product(old) != _product(manifest):
                continue
            done = read(work, task, "done.json")
            old_batch = old.get("batch_id") or old.get("batch_identity") or done.get("first_pass_business_batch")
            state = _state(done, draft, old_batch, batch, placed=False)
            if state:
                yield window, draft, state, False


def candidate_history(manifest, shots, *, openings=None):
    """Map eligible prior windows to candidate IDs using half-open source time."""
    path = _path(manifest)
    if path is None:
        return {}
    shots = list(shots)
    sources = {usage_ledger._norm_path(shot.get("video")) for shot in shots}
    by_source = defaultdict(dict)
    catalog_signatures = {usage_ledger._norm_path(shot["video"]): [s["size"], s["mtime_ns"]]
                          for shot in shots if isinstance(s := shot.get("source_identity"), dict)
                          and "size" in s and "mtime_ns" in s}
    signature = lru_cache(maxsize=None)(_signature)
    for window, draft, state, opening in _placed_windows(manifest, path, sources):
        if not isinstance(window, dict) or not window.get("video"):
            continue
        start, end = window.get("start_us"), window.get("end_us")
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            continue
        source = usage_ledger._norm_path(window["video"])
        if window.get("signature"):
            current = catalog_signatures.get(source) or signature(window["video"])
            if current != window["signature"]:
                continue
        if opening and openings is not None and window.get("scene_observation"):
            observation = window["scene_observation"]
            if observation not in openings:
                openings.append(observation)
        counts = by_source[source].setdefault((start, end), defaultdict(set))
        counts[state].add(draft)
        if opening:
            counts["opening"].add(draft)
    result = {}
    for shot in shots:
        windows = by_source.get(usage_ledger._norm_path(shot.get("video")), {})
        if not windows:
            continue
        start = round(float(shot["source_start"]) * 1e6)
        end = round(float(shot["source_end"]) * 1e6)
        used = [{"start_us": lo, "end_us": hi, **{k: len(v) for k, v in counts.items()}}
                for (lo, hi), counts in sorted(windows.items()) if lo < end and hi > start]
        if used:
            result[str(shot["shot_id"])] = used
    return result
