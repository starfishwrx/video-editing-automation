"""跨草稿镜头使用台账（v1.5.2）。

同一素材池的每条成稿落一次「用了哪些镜头」。选镜时：同一任务的其它版本用过的镜头
重罚（排在没用过的同级候选之后）；其它任务用过的，展示句（开场、品牌、促销）同样往后排，
用过的任务越多越靠后，效果演示句只轻罚（同一个演示可以复用）。
选完镜就先占位，并行跑的任务立刻能看到；成稿后改成正式记录，失败则撤掉占位。
台账只影响同级候选之间的先后，不会让一句话因此变成黑屏。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from ..runtime.file_safety import locked_json_update

LEDGER_DIR_ENV = "JY_USAGE_LEDGER_DIR"
OTHER_TASK_PENALTY = 8
MAX_USES_PER_SHOT = 50
# 占位比最长构建时间再留些余量；过期的占位是崩掉没撤的任务留下的。
RESERVATION_TTL_S = 4 * 3600
SAME_TASK = "same_task"
OTHER_TASK = "other_task"


def _norm_path(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").rstrip("/").casefold()


def pool_hash(manifest: dict[str, Any]) -> str:
    # 手机素材常同名（IMG_0001.MOV），只看文件名会让不同 SKU 的素材池串账。
    sources = manifest.get("material_sources") or []
    paths = sorted({_norm_path(s) for s in sources if str(s).strip()})
    if not paths:
        return ""
    return hashlib.sha1("\n".join(paths).encode("utf-8")).hexdigest()[:16]


def ledger_path(manifest: dict[str, Any], report_dir: Optional[Path] = None) -> Optional[Path]:
    explicit = str(manifest.get("usage_ledger_path") or "").strip()
    if explicit:
        return Path(explicit)
    digest = pool_hash(manifest)
    if not digest:
        return None
    base = os.environ.get(LEDGER_DIR_ENV, "").strip()
    if base:
        root = Path(base)
    elif os.environ.get("JY_WORK_ROOT", "").strip():
        root = Path(os.environ["JY_WORK_ROOT"]) / ".cache"
    elif report_dir is not None:
        # 固定落在 work/.cache：重试多套一层目录也是同一本账。
        resolved = Path(report_dir).resolve()
        work = next((p for p in resolved.parents if p.name.casefold() == "work"), None)
        root = (work or resolved.parent.parent) / ".cache"
    else:
        return None
    return root / f"shot_usage_{digest}.json"


def shot_key(video: Any, source_start: Any) -> str:
    try:
        start = float(source_start or 0.0)
    except (TypeError, ValueError):
        start = 0.0
    path = _norm_path(video)
    folder, _, name = path.rpartition("/")
    tag = hashlib.sha1(folder.encode("utf-8")).hexdigest()[:8] if folder else "-"
    return f"{tag}/{name}@{start:.2f}"


def _identity(manifest: dict[str, Any]) -> tuple[str, str]:
    task = str(manifest.get("ledger_task") or manifest.get("record_id")
               or manifest.get("task_id") or "").strip()
    draft = str(manifest.get("draft_name") or "").strip()
    return task, draft


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _live(use: Any, now: float) -> bool:
    if not isinstance(use, dict):
        return False
    if not use.get("reserved"):
        return True
    try:
        at = time.mktime(time.strptime(str(use.get("at") or ""), "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return False
    return now - at <= RESERVATION_TTL_S


def _other_uses(manifest: dict[str, Any]):
    raw = str(manifest.get("usage_ledger_path") or "").strip()
    if not raw:
        return
    data = _read(Path(raw))
    task, draft = _identity(manifest)
    now = time.time()
    for key, uses in (data.get("shots") or {}).items():
        for use in uses or []:
            if _live(use, now) and not (draft and use.get("draft") == draft):
                yield key, use, bool(task and use.get("task") == task)


def load_usage(manifest: dict[str, Any]) -> dict[str, str]:
    """``{shot_key: "same_task" | "other_task"}``；本草稿自己的旧记录不算。"""
    out: dict[str, str] = {}
    for key, _use, same in _other_uses(manifest):
        if same:
            out[key] = SAME_TASK
        else:
            out.setdefault(key, OTHER_TASK)
    return out


def other_task_counts(manifest: dict[str, Any]) -> dict[str, int]:
    """``{shot_key: 用过它的其它任务数}``。"""
    return other_task_usage(manifest)[0]


def other_task_usage(manifest: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    """Distinct other tasks that used each scene or physical source."""
    scenes, sources = {}, {}
    for key, use, same in _other_uses(manifest):
        if not same:
            task = str(use.get("task") or use.get("draft") or "")
            scenes.setdefault(key, set()).add(task)
            sources.setdefault(key.rpartition("@")[0], set()).add(task)
    return ({key: len(tasks) for key, tasks in scenes.items()},
            {key: len(tasks) for key, tasks in sources.items()})


def segment_uses(segments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One placed window per physical cut, so another task can avoid that segment."""
    found: list[dict[str, Any]] = []
    for seg in segments or []:
        if not isinstance(seg, dict) or seg.get("visual_missing"):
            continue
        parts = seg.get("span_parts") if seg.get("multi_shot") else None
        items = parts if isinstance(parts, list) and parts else [seg]
        for part in items:
            if not isinstance(part, dict):
                continue
            video = part.get("video") or seg.get("video")
            if not video:
                continue
            start = part.get("source_start")
            end = part.get("source_end")
            try:
                start_us = int(round(float(start) * 1_000_000))
                end_us = int(round(float(end) * 1_000_000))
            except (TypeError, ValueError, OverflowError):
                continue
            if not 0 <= start_us < end_us:
                continue
            found.append({"key": shot_key(video, part.get("scene_source_start", start)), "video": str(video),
                          "start_us": start_us, "end_us": end_us})
    return found


def other_task_windows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Physical windows used by other tasks with known bounds."""
    found: list[dict[str, Any]] = []
    for key, use, same in _other_uses(manifest):
        if same or not isinstance(use, dict):
            continue
        # Legacy key-only uses still contribute to scene ranking. They cannot
        # establish overlap between two cuts. Older single-window uses can.
        for window in use.get("windows", [use]):
            start, end = window.get("start_us"), window.get("end_us")
            if isinstance(window.get("video"), str) and type(start) is int and type(end) is int and end > start:
                found.append({"video": window["video"], "start_us": start, "end_us": end})
    return found


def overlaps_recorded_window(video: Any, start_us: int, end_us: int,
                             others: Iterable[dict[str, Any]], *, frame_us: int) -> bool:
    """True when this cut replays more than one frame of another task's segment."""
    if type(start_us) is not int or type(end_us) is not int or end_us <= start_us:
        return False
    path = _norm_path(video)
    for other in others:
        if not isinstance(other, dict):
            continue
        recorded_start, recorded_end = other.get("start_us"), other.get("end_us")
        if isinstance(other.get("video"), str) and type(recorded_start) is int and type(recorded_end) is int:
            if _norm_path(other["video"]) != path:
                continue
            if min(end_us, recorded_end) - max(start_us, recorded_start) > frame_us:
                return True
    return False


def segment_keys(segments: Iterable[dict[str, Any]]) -> list[str]:
    keys: list[str] = []
    for seg in segments or []:
        if not isinstance(seg, dict) or seg.get("visual_missing"):
            continue
        parts = seg.get("span_parts") if seg.get("multi_shot") else None
        if isinstance(parts, list) and parts:
            for part in parts:
                if isinstance(part, dict):
                    keys.append(shot_key(part.get("video") or seg.get("video"),
                                         part.get("scene_source_start", part.get("source_start"))))
        elif seg.get("video"):
            keys.append(shot_key(seg.get("video"),
                                 seg.get("scene_source_start", seg.get("source_start"))))
    return list(dict.fromkeys(keys))


def _category_path(manifest):
    from .. import rulepack
    path = str(manifest.get("usage_ledger_path") or "").strip()
    category = rulepack.detect_category(manifest)[0]
    if path and category in {"zhipin", "weipin"}:
        return Path(path).parent / f"recent_displays_{category}.json"
    return None


def recent_presentations(manifest):
    """Recent observed presentations from other tasks, including other SKUs."""
    path = _category_path(manifest)
    task, _ = _identity(manifest)
    if not path or not task:
        return []
    result = []
    for item in reversed(list(_read(path).values())):
        if isinstance(item, dict) and item.get("task") != task:
            for observation in item.get("presentations", []):
                if observation not in result:
                    result.append(observation)
                    if len(result) == 32:
                        return result
    return result


def _record_presentations(manifest, segments, task, draft):
    path = _category_path(manifest)
    if not path or not task:
        return
    rows = []
    for seg in segments:
        if not isinstance(seg, dict) or seg.get("visual_missing"):
            continue
        for part in seg.get("span_parts") or [seg]:
            if not isinstance(part, dict) or not isinstance(part.get("ai_selection"), dict):
                continue
            receipt = part["ai_selection"]
            observed = receipt.get("observation")
            if receipt.get("judgment") != "matched" or not isinstance(observed, str) or not observed.strip():
                continue
            supported = receipt.get("supported_point_ids") or []
            points = [p["text"] for p in receipt.get("selling_points") or []
                      if isinstance(p, dict) and p.get("id") in supported and isinstance(p.get("text"), str)]
            item = {"kind": receipt.get("sentence_kind"), "points": points, "observed": observed[:200]}
            if item not in rows:
                rows.append(item)
    def update(data):
        data = dict(data or {})
        data.pop(draft, None)
        if rows:
            data[draft] = {"task": task, "presentations": rows[:32]}
        return dict(list(data.items())[-32:])
    locked_json_update(path, update, default={})


def record(manifest: dict[str, Any], segments: Iterable[dict[str, Any]], *,
           reserved: bool = False, placed_cuts: Iterable[dict] | None = None) -> dict[str, Any]:
    """落本草稿用到的镜头；``reserved`` 是选镜后、成稿前的占位。"""
    raw = str(manifest.get("usage_ledger_path") or "").strip()
    task, draft = _identity(manifest)
    if not raw or not draft:
        return {"recorded": 0, "path": raw}
    segments = list(segments or [])
    cuts = segments if placed_cuts is None else list(placed_cuts)
    keys = segment_keys(cuts)
    windows = {}
    for cut in segment_uses(cuts):
        key = cut.pop("key")
        if cut not in windows.setdefault(key, []):
            windows[key].append(cut)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    use = {"task": task, "draft": draft, "at": now, **({"reserved": True} if reserved else {})}

    def mutate(data):
        data = _drop_draft(data, draft, reserved_only=reserved)
        shots = data.setdefault("shots", {})
        for key in keys:
            uses = shots.setdefault(key, [])
            uses.append({**use, "windows": windows.get(key, [])})
            del uses[:-MAX_USES_PER_SHOT]
        if not reserved:
            data.setdefault("drafts", {})[draft] = {"task": task, "at": now, "shots": keys}
        data["schema"] = "shot-usage-v1"
        return data

    data = locked_json_update(Path(raw), mutate, default={})
    out = {"recorded": len(keys), "path": raw}
    if not reserved:
        from . import edit_history
        edit_history.record(manifest, cuts, segments)
        out["overlap"] = overlap_for(data, draft)
        _record_presentations(manifest, segments, task, draft)
    return out


def release(manifest: dict[str, Any]) -> None:
    """撤掉本草稿没成稿的占位；已正式记录的不动。"""
    raw = str(manifest.get("usage_ledger_path") or "").strip()
    _task, draft = _identity(manifest)
    if not raw or not draft:
        return

    def mutate(data):
        return _drop_draft(data, draft, reserved_only=True)

    locked_json_update(Path(raw), mutate, default={})


def _drop_draft(data: Any, draft: str, *, reserved_only: bool = False) -> dict[str, Any]:
    data = data if isinstance(data, dict) else {}
    shots = data.setdefault("shots", {})
    for key in list(shots):
        shots[key] = [u for u in shots[key] or [] if not (
            isinstance(u, dict) and u.get("draft") == draft
            and (u.get("reserved") or not reserved_only))]
        if not shots[key]:
            shots.pop(key)
    return data


def overlap_for(data: dict[str, Any], draft: str) -> list[dict[str, Any]]:
    """本草稿与台账里其它草稿的镜头重合率（重合数 ÷ 两者中较少的镜头数）。"""
    drafts = (data or {}).get("drafts") or {}
    mine = drafts.get(draft) or {}
    mine_keys = set(mine.get("shots") or [])
    rows = []
    for other, info in drafts.items():
        if other == draft or not isinstance(info, dict):
            continue
        keys = set(info.get("shots") or [])
        if not keys or not mine_keys:
            continue
        shared = len(mine_keys & keys)
        rows.append({"draft": other, "same_task": info.get("task") == mine.get("task"),
                     "shared": shared,
                     "ratio": round(shared / float(min(len(keys), len(mine_keys))), 3)})
    rows.sort(key=lambda r: (not r["same_task"], -r["ratio"]))
    return rows[:20]
