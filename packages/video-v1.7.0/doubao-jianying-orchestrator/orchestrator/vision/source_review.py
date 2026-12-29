"""Media sampling and evidence calls for a single named source."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

from .. import ai_editor_contract as contract


def _save(path: Path, data: dict) -> None:
    from ..runtime.file_safety import atomic_write_text
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def observe(prompt: str, path: Path, sheet: Path) -> dict:
    from . import evidence_store
    token = evidence_store.request_kind.set(path.parent.name)
    try:
        return _model_call(prompt, path, sheet)
    finally:
        evidence_store.request_kind.reset(token)


def _request_binding(prompt: str, sheet: Path):
    from . import vision_analyzer as vision
    transport = vision._vision_transport()
    editor_qwen = transport == "qwen" or os.environ.get("JY_AI_EDITOR_QWEN", "").strip() == "1"
    text_cfg = (vision._qwen_settings() if transport == "qwen" else
                vision._text_settings())
    if editor_qwen and (not text_cfg or not all(text_cfg.values())):
        raise ValueError("AI_EDITOR_QWEN_ROUTE_MISSING")
    if text_cfg:
        route_model, route_endpoint = text_cfg["model"], text_cfg["base_url"]
    else:
        volc = vision._volc_settings()
        route_model, route_endpoint = volc["model"], volc["base_url"]
    identity = {"prompt_sha256": contract.digest(prompt),
                "image_sha256": contract.file_sha256(sheet),
                "model": route_model, "endpoint": route_endpoint}
    if text_cfg:
        identity["thinking"] = "enable_thinking=false"
    return transport, text_cfg, identity


def _cached_response(path: Path, identity: dict):
    from . import vision_analyzer as vision

    request_path = path.with_suffix(".request.json")
    if path.is_file() and request_path.is_file():
        try:
            previous = json.loads(request_path.read_text(encoding="utf-8"))
            if previous == identity:
                cached = vision._json_from_text(path.read_text(encoding="utf-8"))
                if isinstance(cached, dict):
                    json.dumps(cached, allow_nan=False)
                    return cached
        except (OSError, ValueError, TypeError):
            pass
    return None


def _model_call(prompt: str, path: Path, sheet: Path) -> dict:
    from . import material_cache, vision_analyzer as vision
    from ..runtime.file_safety import file_lock

    path.parent.mkdir(parents=True, exist_ok=True)
    transport, text_cfg, identity = _request_binding(prompt, sheet)
    cached = _cached_response(path, identity)
    if cached is not None:
        return cached
    request_path = path.with_suffix(".request.json")
    (path.with_suffix(".prompt.txt")).write_text(prompt, encoding="utf-8")
    def valid(payload):
        if not isinstance(payload, dict):
            return False
        json.dumps(payload, allow_nan=False)
        return True
    shared = material_cache.cache_root(path.parent) / "editor_calls" / f"{contract.digest(identity)}.json"
    with file_lock(shared.with_suffix(".editor"), timeout=7200):
        raw_timeout = os.environ.get("JY_AI_EDITOR_TIMEOUT_S", os.environ.get("JY_VISION_TIMEOUT", "360"))
        try:
            timeout_s = int(float(str(raw_timeout).strip()))
        except (TypeError, ValueError):
            timeout_s = 360
        if transport == "qwen":
            ok, text = vision._run_qwen_chat(sheet, prompt, shared, validator=valid, timeout=timeout_s)
        elif text_cfg:
            ok, text = vision._run_text_chat(sheet, prompt, shared, validator=valid, timeout=timeout_s)
        else:
            ok, text = vision._run_volc_chat(sheet, prompt, shared, validator=valid, timeout=timeout_s)
    if not ok:
        raise ValueError("AI_EDITOR_CALL_FAILED:" + str(text)[-500:])
    payload = vision._json_from_text(text)
    if not valid(payload):
        raise ValueError("AI_EDITOR_RESPONSE_NOT_OBJECT")
    path.write_text(text, encoding="utf-8")
    _save(request_path, identity)
    return payload


def sample_window(shot: dict, directory: Path) -> dict:
    from . import vision_analyzer as vision
    from ..runtime import platform_env
    from ..media import action_frames
    from . import material_cache
    from ..runtime.runtime_policy import media_slot
    start, end = float(shot["source_start"]), float(shot["source_end"])
    if not math.isfinite(start + end) or not 0 <= start < end:
        raise ValueError("AI_EDITOR_SOURCE_WINDOW_INVALID")
    source = str(shot["video"])
    before = contract.source_identity(source)
    from . import evidence_store
    sha = evidence_store.identity(source) if evidence_store.database() else None
    count = 16
    last = end - min(.04, (end - start) / 10)
    times = [start + (last - start) * n / (count - 1) for n in range(count)]
    protocol = f"candidate-even-window-{count}-v1"
    hints = []
    segments = shot.get("action_segments")
    for row in (segments if isinstance(segments, list) else [])[:3]:
        if not isinstance(row, dict):
            continue
        a, b = row.get("start"), row.get("end")
        if (type(a) in (int, float) and type(b) in (int, float)
                and math.isfinite(a + b) and start <= a < b <= end):
            hints.extend([min(float(a), last), min((a + b) / 2, last), min(float(b), last)])
    if hints:
        times = sorted(set([*times, *hints]))
        protocol += ":phase-hints:" + contract.digest(hints)[:12]
    protocol += ":decoded-source-pts-v1:" + contract.digest(times)

    def prepare_frames(frame_dir):
        ffmpeg, ffprobe = platform_env.find_ffmpeg()
        if not ffmpeg or not ffprobe:
            raise ValueError("SOURCE_REVIEW_MEDIA_TOOLS_MISSING")
        return action_frames.sample_window(source, times, start, end, frame_dir, ffmpeg=ffmpeg, ffprobe=ffprobe)

    if sha:
        protocol += ":content:" + sha
    sampled = dict(shot)
    frames = material_cache.cached_frames(sampled, directory, prepare_frames, protocol=protocol)
    expected_hashes = {shot[key] for key in ("source_sha256", "prepared_source_sha256", "sampled_source_sha256")
                       if shot.get(key)}
    if expected_hashes and expected_hashes != {sampled.get("sampled_source_sha256")}:
        raise ValueError("AI_EDITOR_SOURCE_CHANGED_DURING_REVIEW")
    tiles = [{**frame, "label": f"t={frame['timestamp']:.3f}s"} for frame in frames]
    sheet_parameters = {"columns": 4, "tile_width": 270, "tile_height": 514, "fit": True}

    def prepare_sheet(target):
        with media_slot(timeout=600) as handle:
            if not handle.acquired:
                raise ValueError("AI_EDITOR_MEDIA_SLOT_TIMEOUT")
            return vision._write_sheet(tiles, target, **sheet_parameters,
                                       ffmpeg=platform_env.find_ffmpeg()[0])
    sheet = material_cache.cached_sheet(tiles, directory, prefix=f"candidate{count}",
        parameters=sheet_parameters, prepare=prepare_sheet)
    if sheet is None:
        raise ValueError("AI_EDITOR_CONTACT_SHEET_FAILED")
    if before != contract.source_identity(source):
        raise ValueError("AI_EDITOR_SOURCE_CHANGED_DURING_REVIEW")
    return {"times": [frame["timestamp"] for frame in frames], "sheet": sheet, "frames": frames}
