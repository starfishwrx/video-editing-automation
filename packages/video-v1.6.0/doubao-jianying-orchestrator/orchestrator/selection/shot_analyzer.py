from __future__ import annotations

import json
import os
import re
import subprocess
from ..paths import SKILL_ROOT
from pathlib import Path
from typing import Any, Callable, Iterable

from ..policy import demo_actions
from ..policy import semantic_gate
from . import timing_contract
from . import usage_ledger
from ..media.video_decode import run_ffmpeg_decode
from ..media import frames


_SPLIT_RE = re.compile(r"[。！？!?；;\n\r]+")

_VERSION_FILE = SKILL_ROOT / "VERSION"


def _skill_version() -> str:
    try:
        value = _VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    return f"v{value}" if value else "unknown"


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


TTS_CHARS_PER_SECOND = 5.0
NARRATION_TAIL_PAD = 0.12
DEFAULT_HEAD_TRIM_S = 0.3
DEFAULT_TAIL_TRIM_S = 0.2
EVIDENCE_HALF_WINDOW = 0.6
EVIDENCE_FIT_SPEED_MAX = timing_contract.playback.PROCESS_MAX
SPAN_MAX_PARTS = 3


def estimated_narration_seconds(text: str) -> float:
    chars = len(re.sub(r"\s+", "", str(text or "")))
    return round(chars / TTS_CHARS_PER_SECOND, 3) if chars else 0.0


def shot_usable_seconds(shot: dict[str, Any], manifest: dict[str, Any] | None = None) -> float:
    source = manifest or {}
    duration = _number(shot.get("duration") or shot.get("source_end"), 0.0)
    head = max(0.0, _number(source.get("head_trim_s"), DEFAULT_HEAD_TRIM_S))
    tail = max(0.0, _number(source.get("tail_trim_s"), DEFAULT_TAIL_TRIM_S))
    return max(0.0, duration - head - tail)


def narration_fits(shot: dict[str, Any], text: str,
                   manifest: dict[str, Any] | None = None) -> bool:
    return shot_usable_seconds(shot, manifest) + 1e-3 >= estimated_narration_seconds(text) + NARRATION_TAIL_PAD


def candidate_evidence_interval(shot: dict[str, Any]) -> tuple[float, float, float]:
    spans: list[tuple[float, float]] = []
    frame_times: list[float] = []
    for interval in shot.get("evidence_intervals") or []:
        if not isinstance(interval, dict):
            continue
        left = max(0.0, _number(interval.get("start"), 0.0))
        right = _number(interval.get("end"), 0.0)
        if right > left:
            spans.append((left, right))
            frame_times.append(_number(interval.get("frame_time"), (left + right) / 2.0))
    if spans:
        frame_ts = _number(shot.get("frame_time"), frame_times[0])
        if not any(s - 1e-6 <= frame_ts <= e + 1e-6 for s, e in spans):
            frame_ts = frame_times[0]
        precision = 6 if shot.get("selection_mode") == "ai_editor" else 3
        return (round(min(s for s, _ in spans), precision),
                round(max(e for _, e in spans), precision),
                round(frame_ts, precision))

    span_start = _number(shot.get("source_start"))
    span_end = _number(shot.get("source_end"), span_start)
    frame_ts = _number(shot.get("frame_time"), (span_start + span_end) / 2.0)
    return (round(max(span_start, frame_ts - EVIDENCE_HALF_WINDOW), 3),
            round(min(span_end, frame_ts + EVIDENCE_HALF_WINDOW), 3),
            round(frame_ts, 3))


def _us(seconds: Any, default: float = 0.0) -> int:
    return int(round(_number(seconds, default) * timing_contract.US))


def _preview_delivery(manifest: dict[str, Any] | None) -> bool:
    return str((manifest or {}).get("delivery_mode") or "").lower() in (
        "preview", "preview_only", "预览")


def _fit_speed_range(shot: dict[str, Any], *, manifest: dict[str, Any] | None,
                     time_sensitive: bool) -> tuple[float, float]:
    bounds = timing_contract.effective_speed_range(demo_actions.visual_role(shot),
        time_sensitive=time_sensitive, override=shot.get("speed_range_override"),
        playback_observation=shot.get("playback_observation"))
    if shot.get("selection_mode") == "ai_editor":
        cap = timing_contract.playback.task_absorb_speed_cap(manifest)
        return timing_contract.playback.capped_range(bounds, cap)
    return bounds


def _absorb_text_role(manifest: dict[str, Any], text: str) -> str:
    from .. import rulepack
    rules = rulepack.for_manifest(manifest)
    scene = next((s for s in rules.get("scenes") or []
                  if isinstance(s, dict) and s.get("id") == "absorb_test"), None)
    if not scene:
        return ""
    if rulepack.text_hits_scene(scene, text):
        return "hit"
    follow = {"text_keywords": scene.get("follow_keywords") or []}
    return "follow" if rulepack.text_hits_scene(follow, text) else ""


def candidate_window(shot: dict[str, Any], *, audio_duration_us: int,
                     manifest: dict[str, Any] | None = None,
                     time_sensitive: bool = False,
                     cover_evidence: bool = True):
    source = manifest or {}
    evidence_start, evidence_end, _frame = candidate_evidence_interval(shot)
    speed_min, speed_max = _fit_speed_range(
        shot, manifest=manifest, time_sensitive=time_sensitive)
    frm = _number(source.get("fps"), 0) or 0
    material_us = _number(shot.get("material_duration_us"))
    if material_us <= 1000:
        material_us = _us(shot.get("source_end"), _number(shot.get("source_start")))
    if cover_evidence:
        evidence_start_us = _us(evidence_start)
        evidence_end_us = _us(evidence_end)
    else:
        evidence_start_us = None
        evidence_end_us = None
    phase = timing_contract.presentation.get(shot.get("presentation_observation")) if shot.get("selection_mode") == "ai_editor" else None
    preferred_start_us = (phase["start_us"] if phase else max(3_000_000, int(material_us) // 2)
                          if shot.get("selection_mode") == "ai_editor" else None)
    if phase:
        evidence_start_us = min(evidence_start_us, phase["start_us"]) if evidence_start_us is not None else phase["start_us"]
        evidence_end_us = max(evidence_end_us, phase["readable_end_us"]) if evidence_end_us is not None else phase["readable_end_us"]
    source_in = _us(shot.get("source_start"))
    source_out = min(_us(shot.get("source_end"), _number(shot.get("source_start"))), int(material_us))
    if phase:
        source_in, source_out = max(source_in, phase["start_us"]), min(source_out, phase["end_us"])
    head_waste, tail_waste = shot.get("head_waste"), shot.get("tail_waste")
    edges = shot.get("preferred_clean_edges_us")
    if phase:
        head_waste, tail_waste = 0, 0
    elif edges and source_out > source_in:
        span = source_out - source_in
        head_waste = max(0, edges[0] - source_in) / span
        tail_waste = max(0, source_out - edges[1]) / span
    return timing_contract.solve_window_waste_aware(timing_contract.WindowRequest(
        source_in_us=source_in, source_out_us=source_out,
        audio_duration_us=int(audio_duration_us or 0),
        tail_pad_us=_us(source.get("tail_pad_s"), NARRATION_TAIL_PAD),
        head_guard_us=0 if phase else _us(source.get("head_trim_s"), DEFAULT_HEAD_TRIM_S),
        tail_guard_us=0 if phase else _us(source.get("tail_trim_s"), DEFAULT_TAIL_TRIM_S),
        evidence_start_us=evidence_start_us, evidence_end_us=evidence_end_us,
        speed_min=speed_min, speed_max=speed_max,
        preferred_start_us=preferred_start_us,
        preferred_speed=shot.get("preferred_speed", 1.0),
        video_duration_us=int(round(material_us)),
        exact_source_timing=bool(phase),
        fps=(frm or timing_contract.DEFAULT_FPS)),
        head_waste, tail_waste)


def span_segment_for(shot: dict[str, Any], *, manifest: dict[str, Any] | None = None,
                     time_sensitive: bool = False, handles: tuple[int, int] = (0, 0),
                     video: str = "", shot_id: str = ""):
    source = manifest or {}
    phase = timing_contract.presentation.get(shot.get("presentation_observation")) if shot.get("selection_mode") == "ai_editor" else None
    evidence_start, evidence_end, _frame = candidate_evidence_interval(shot)
    speed_min, speed_max = _fit_speed_range(
        shot, manifest=manifest, time_sensitive=time_sensitive)
    frm = _number(source.get("fps"), 0) or 0
    source_out = _us(shot.get("source_end"), _number(shot.get("source_start")))
    material_us = _number(shot.get("material_duration_us"))
    if material_us > 1000:
        source_out = min(source_out, int(material_us))
    source_in = _us(shot.get("source_start"))
    if phase:
        source_in, source_out = max(source_in, phase["start_us"]), min(source_out, phase["end_us"])
        evidence_start, evidence_end = min(evidence_start, phase["start_us"] / 1e6), max(evidence_end, phase["readable_end_us"] / 1e6)
    return timing_contract.SpanSegment(
        source_in_us=source_in,
        source_out_us=source_out,
        head_guard_us=0 if phase else _us(source.get("head_trim_s"), DEFAULT_HEAD_TRIM_S),
        tail_guard_us=0 if phase else _us(source.get("tail_trim_s"), DEFAULT_TAIL_TRIM_S),
        transition_in_handle_us=int(handles[0]), transition_out_handle_us=int(handles[1]),
        evidence_start_us=_us(evidence_start), evidence_end_us=_us(evidence_end),
        speed_min=speed_min, speed_max=speed_max,
        preferred_speed=shot.get("preferred_speed", 1.0),
        exact_source_timing=bool(phase),
        video=str(video), shot_id=str(shot_id))


def plan_span(shots: list[dict[str, Any]], *, audio_duration_us: int,
              manifest: dict[str, Any] | None = None,
              time_sensitive: bool = False) -> dict[str, Any]:
    source = manifest or {}
    tail_pad_us = _us(source.get("tail_pad_s"), NARRATION_TAIL_PAD)
    frm = _number(source.get("fps"), 0) or 0
    fps = frm or timing_contract.DEFAULT_FPS

    pool: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for shot in shots:
        shot_id = str(shot.get("shot_id") or "")
        if shot_id and shot_id in seen_ids:
            continue
        seen_ids.add(shot_id)
        seg = span_segment_for(shot, manifest=manifest, time_sensitive=time_sensitive,
                               video=str(shot.get("video") or ""), shot_id=shot_id)
        if seg.usable_us <= 0:
            continue
        probe = timing_contract.solve_window(seg.request(
            audio_duration_us=max(1, int(audio_duration_us)),
            tail_pad_us=int(tail_pad_us), fps=fps))
        speed_min = min(float(seg.speed_min), float(seg.speed_max))
        capacity_us = int(seg.usable_us / speed_min) if speed_min > 0 else 0
        pool.append({"shot": shot, "segment": seg, "window": probe,
                     "capacity_us": capacity_us})
    if not pool:
        return {"ok": False, "reason": timing_contract.REASON_SOURCE_TOO_SHORT,
                "detail": {"scope": "span", "message": "没有任何候选镜头有可用素材"},
                "segments": [], "picked": []}
    candidates = sorted(pool, key=lambda i: (-i["capacity_us"], i["shot"].get("shot_id", "")))

    for item in candidates:
        if item["window"].ok:
            return {"ok": True, "segments": [item["segment"]],
                    "parts": [{"part": item["window"].to_dict(), "solution": item["window"],
                               "shot": item["shot"], "segment": item["segment"]}],
                    "picked": [item], "solution": item["window"],
                    "detail": {"parts": 1, "scope": "single",
                               "message": "有单镜能独立承担，不需要拼多镜"}}

    max_parts = max(2, int(source.get("span_max_parts", SPAN_MAX_PARTS)))
    chosen: list[dict[str, Any]] = []
    last = None
    for item in candidates[:max_parts]:
        chosen.append(item)
        req = timing_contract.SpanRequest(
            segments=tuple(i["segment"] for i in chosen),
            audio_duration_us=int(audio_duration_us), tail_pad_us=int(tail_pad_us),
            fps=fps)
        last = timing_contract.solve_span(req)
        if last.ok:
            items = list(zip(chosen, last.parts))
            return {"ok": True, "segments": [i["segment"] for i in chosen],
                    "parts": [dict(part=p.to_dict(), solution=p, shot=item["shot"],
                                   segment=item["segment"])
                              for item, p in items],
                    "solution": last,
                    "detail": {"parts": len(chosen), "scope": "span",
                               "allocation_us": list(last.detail.get("allocated_us", [])),
                               "message": f"单镜无解，已拼 {len(chosen)} 镜"}}
    detail = dict(last.detail) if last is not None else {"scope": "span"}
    detail["tried_parts"] = len(chosen)
    detail["candidate_count"] = len(pool)
    return {"ok": False,
            "reason": (last.reason if last is not None
                       else timing_contract.REASON_SOURCE_TOO_SHORT),
            "detail": detail, "segments": [], "parts": [], "picked": []}


def _commit_span(span: dict[str, Any],
                 rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    parts = span.get("parts") or []
    segments = span.get("segments") or []
    if not parts or len(parts) != len(segments):
        return None
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        shot_id = str(row.get("shot_id") or "")
        if shot_id and shot_id not in index:
            index[shot_id] = row
    picked: list[dict[str, Any]] = []
    for item in parts:
        segment = item.get("segment")
        shot_id = str(getattr(segment, "shot_id", "") or "")
        row = index.get(shot_id)
        if row is None:
            return None
        shot = row.get("shot") or {}
        if shot.get("status") != "ready_for_matching" or shot.get("action_complete") is not True:
            return None
        picked.append({**row, "window": item.get("solution"),
                       "window_ok": True, "window_reason": "",
                       "span_segment": segment})
    return picked


def _span_evidence_intervals(shot: dict[str, Any], claim: str,
                             segment: Any) -> list[dict[str, Any]]:
    spans = [dict(item) for item in (shot.get("evidence_intervals") or [])
             if isinstance(item, dict)]
    if spans:
        return [{**item, "claim": claim} for item in spans]
    start_us = getattr(segment, "evidence_start_us", None)
    end_us = getattr(segment, "evidence_end_us", None)
    if start_us is None or end_us is None:
        ev_start, ev_end, frame_ts = candidate_evidence_interval(shot)
    else:
        ev_start = round(int(start_us) / timing_contract.US, 3)
        ev_end = round(int(end_us) / timing_contract.US, 3)
        frame_ts = round(_number(shot.get("frame_time"), (ev_start + ev_end) / 2.0), 3)
    return [{
        "start": ev_start, "end": ev_end,
        "frame_path": shot.get("frame_path"), "claim": claim,
        "evidence_source": "audited_frame_neighborhood",
        "frame_time": frame_ts,
    }]


def _unique_paths(values: Iterable[Any], base_dir: Path) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        path = Path(str(value)).expanduser()
        path = (path if path.is_absolute() else base_dir / path).resolve()
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def manifest_sources(manifest: dict[str, Any], base_dir: Path) -> list[Path]:
    if manifest.get("material_sources"):
        values = manifest.get("material_sources", [])
    elif manifest.get("videos"):
        values = manifest.get("videos", [])
    elif manifest.get("segments"):
        values = [item.get("video") for item in manifest.get("segments", [])
                  if isinstance(item, dict)]
    else:
        values = []
    return _unique_paths(values, base_dir)


def probe_duration(path: Path, *, ffprobe: str | None = None,
                   ffmpeg: str | None = None) -> float:
    return frames.probe_duration(path, ffprobe=ffprobe, ffmpeg=ffmpeg,
                                 runner=subprocess.run)


def detect_scene_boundaries(path: Path, *, ffmpeg: str | None = None,
                            threshold: float = 0.30) -> list[float]:
    return frames.detect_scene_boundaries(path, ffmpeg=ffmpeg, threshold=threshold,
                                          decoder=run_ffmpeg_decode)


def extract_frame(path: Path, timestamp: float, output: Path, *,
                  ffmpeg: str | None = None) -> bool:
    return frames.extract_frame(path, timestamp, output, ffmpeg=ffmpeg,
                                decoder=run_ffmpeg_decode)


batch_extract_enabled = frames.batch_extract_enabled


def extract_frames_batch(
    path: Path,
    requests: Iterable[tuple[float, Path]],
    *,
    ffmpeg: str | None = None,
    timeout: float | None = None,
    match_tol_s: float = 0.20,
) -> list[bool]:
    return frames.extract_frames_batch(
        path, requests, ffmpeg=ffmpeg, timeout=timeout, match_tol_s=match_tol_s,
        decoder=run_ffmpeg_decode, single_frame=extract_frame,
        batch_enabled=batch_extract_enabled())


def _boundaries_us(duration_us: int, scene_times: Iterable[float], *,
                   min_shot_s: float) -> list[tuple[int, int]]:
    min_us = max(1, int(float(min_shot_s) * timing_contract.US))
    points = [0]
    for t in scene_times:
        point_us = int(float(t) * timing_contract.US)
        if min_us <= point_us < duration_us - min_us:
            points.append(point_us)
    points.append(duration_us)
    points = sorted(set(points))
    windows: list[tuple[int, int]] = []
    for start_us, end_us in zip(points, points[1:]):
        if end_us - start_us >= min_us:
            windows.append((start_us, end_us))
    if not windows and duration_us > 0:
        windows = [(0, duration_us)]
    return windows


def _boundaries(duration: float, scene_times: Iterable[float], *, min_shot_s: float) -> list[tuple[float, float]]:
    points = [0.0] + [t for t in scene_times if min_shot_s <= t < duration - min_shot_s] + [duration]
    points = sorted(set(round(max(0.0, min(duration, p)), 3) for p in points))
    windows: list[tuple[float, float]] = []
    for start, end in zip(points, points[1:]):
        if end - start >= min_shot_s:
            windows.append((start, end))
    if not windows and duration > 0:
        windows = [(0.0, duration)]
    return windows


_STILL_IMAGE_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp", "tiff", "jpeg2000",
                                 "jpegls", "targa", "ppm", "pgm", "pbm", "qoi", "jpegxl"})


def _known_duration(value: Any) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _decodable_single_image(path: Path) -> bool:
    from PIL import Image
    try:
        with Image.open(path) as image:
            if getattr(image, "n_frames", 1) != 1:
                return False
            image.load()
            return image.width > 0 and image.height > 0
    except (OSError, ValueError, SyntaxError):
        return False


def classify_non_video_source(path: Path, *, ffprobe: str | None = None) -> dict[str, Any] | None:
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,nb_frames,duration,width,height:format=format_name,duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    streams = [s for s in (data.get("streams") or []) if isinstance(s, dict)]
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    format_name = str(fmt.get("format_name") or "")
    if not streams:
        return None
    video = [s for s in streams if s.get("codec_type") == "video"]
    detail = {"format_name": format_name,
              "streams": [{k: s.get(k) for k in ("codec_type", "codec_name", "width", "height")}
                          for s in streams]}
    if not video:
        return {"reason": "no_video_stream", **detail}
    still_codec = all(str(s.get("codec_name") or "").lower() in _STILL_IMAGE_CODECS for s in video)
    no_duration = (not _known_duration(fmt.get("duration"))
                   and not any(_known_duration(s.get("duration")) for s in video))
    single_frame = all(str(s.get("nb_frames") or "N/A") in {"N/A", "0", "1"} for s in video)
    image_demuxer = format_name.endswith("_pipe") or format_name.startswith("image2")
    if still_codec and no_duration and single_frame and image_demuxer and _decodable_single_image(path):
        return {"reason": "still_image", **detail}
    return None


def _existing_shot_map(payload: Any) -> dict[tuple[str, int], dict[str, Any]]:
    rows = payload.get("shots", []) if isinstance(payload, dict) else payload
    result: dict[tuple[str, int], dict[str, Any]] = {}
    for idx, row in enumerate(rows or []):
        if isinstance(row, dict):
            result[(str(row.get("video", "")), idx)] = row
    return result


def analyze_manifest(manifest: dict[str, Any], base_dir: Path, report_dir: Path, *,
                     ffmpeg: str | None = None, ffprobe: str | None = None,
                     threshold: float = 0.30, min_shot_s: float = 0.45,
                     on_confirmed_duration: Callable[[dict], None] | None = None) -> dict[str, Any]:
    report_dir.mkdir(parents=True, exist_ok=True)
    frame_dir = report_dir / "temporary_shot_frames"
    existing = manifest.get("shot_analysis") if isinstance(manifest.get("shot_analysis"), (dict, list)) else None
    old = _existing_shot_map(existing)
    shots: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    sources = manifest_sources(manifest, base_dir)
    if len(sources) != 1:
        raise ValueError("SINGLE_VIDEO_FILE_REQUIRED")
    for source_index, video in enumerate(sources, 1):
        if not video.is_file():
            issues.append({"type": "source_missing", "video": str(video)})
            continue
        options = {} if on_confirmed_duration is None else {"on_confirmed": on_confirmed_duration}
        probe = timing_contract.probe_material_duration_us(video, ffprobe=ffprobe, ffmpeg=ffmpeg, **options)
        duration_us = int(probe.get("duration_us") or 0)
        if duration_us <= 0:
            not_video = classify_non_video_source(video, ffprobe=ffprobe)
            if not_video is not None:
                warnings.append({"type": "source_skipped_not_video", "video": str(video),
                                 "blocking": False, **not_video})
                continue
            issues.append({"type": "source_probe_failed", "video": str(video)})
            continue
        duration_source = str(probe.get("source") or "probe_failed")
        duration_confidence = str(probe.get("confidence") or "LOW")
        windows = _boundaries_us(duration_us,
                                 detect_scene_boundaries(video, ffmpeg=ffmpeg, threshold=threshold),
                                 min_shot_s=min_shot_s)
        for shot_index, (start_us, end_us) in enumerate(windows, 1):
            start = start_us / timing_contract.US
            end = end_us / timing_contract.US
            frame = frame_dir / f"source_{source_index:03d}_shot_{shot_index:03d}.jpg"
            frame_mid_ok = extract_frame(video, (start + end) / 2.0, frame, ffmpeg=ffmpeg)
            frame_end = frame_dir / f"source_{source_index:03d}_shot_{shot_index:03d}_end.jpg"
            frame_end_ok = extract_frame(video, max(start, end - 0.15), frame_end, ffmpeg=ffmpeg)
            frame_ok = frame_mid_ok
            prior = old.get((str(video), shot_index), {})
            tags = semantic_gate.normalize_tags(prior.get("visual_tags") or prior.get("frame_tags"))
            description = str(prior.get("description") or prior.get("visual_description") or "").strip()
            row = {
                "shot_id": f"source_{source_index:03d}_shot_{shot_index:03d}",
                "video": str(video), "source_start": start, "source_end": end,
                "material_duration_us": duration_us,
                "material_duration_source": duration_source,
                "material_duration_confidence": duration_confidence,
                "duration": round((end_us - start_us) / timing_contract.US, 6),
                "frame_path": str(frame),
                "frame_time": round((start + end) / 2.0, 6),
                "frame_exists": frame_ok, "frame_paths": [str(p) for p, ok in ((frame, frame_mid_ok), (frame_end, frame_end_ok)) if ok],
                "description": description,
                "visual_tags": tags, "evidence_tags": tags,
                "action_complete": prior.get("action_complete"),
                "head_waste": _number(prior.get("head_waste")),
                "tail_waste": _number(prior.get("tail_waste")),
                "reuse_scope": "本商品", "status": "ready_for_matching" if description and tags and frame_ok else "pending_analysis",
                "persist_to_library": False,
            }
            for key in ("action", "object", "result", "role", "evidence_strength",
                        "action_phase", "setup_id", "has_subject"):
                if key in prior:
                    row[key] = prior[key]
            shots.append(row)
            if not frame_ok:
                issues.append({"type": "frame_extract_failed", "shot_id": row["shot_id"], "video": str(video)})
    prompt = build_analysis_prompt(manifest, shots)
    result = {
        "version": _skill_version(), "scope": "task_local", "sources": [str(p) for p in sources],
        "shots": shots, "issues": issues, "pending_items": issues, "warnings": warnings,
        "analysis_prompt": prompt, "library_write": [],
        "ok": bool(shots) and not issues and all(s["frame_exists"] for s in shots),
    }
    (report_dir / "shot_candidates.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / "shot_analysis_prompt.md").write_text(prompt, encoding="utf-8")
    return result


def build_analysis_prompt(manifest: dict[str, Any], shots: list[dict[str, Any]]) -> str:
    rows = "\n".join(f"- {s['shot_id']}: {s['frame_path']} ({s['video']} {s['source_start']}-{s['source_end']}s)" for s in shots)
    from ..vision import material_catalog
    if material_catalog.enabled(manifest):
        return material_catalog.INSTRUCTIONS + "\n" + rows
    return ("请只分析本次商品任务的临时镜头候选，不读取历史素材库。\n"
            "对每个抽帧文件输出一句客观画面描述、visual_tags、可证明的卖点 evidence_tags、"
            "action_complete、head_waste、tail_waste。没有看到的卖点不要填写。\n"
            "若指尖附近有一块可读卖点文案，额外输出 readable_claims（逐字记录可读文字）、"
            "pointing_to_text=true，并在 pointing_action/gesture 里写下这块文案的原文。"
            "指着包装其他位置、卖点在另一块，或看不清附近文案时，pointing_to_text 必须为 false。"
            "包装文字只能支持同一条包装卖点，不能证明产品真实性或吸收/柔软等功能。\n"
            "对于 CTA/促销/划算/囤货/数量话术，记录 multi_pack、row_display、carton、"
            "stack、visible_quantity 等真实量感证据；单包静态特写不得填写量感证据。\n"
            "这一阶段不要读取或猜测脚本文案，先独立完成素材理解。\n\n"
            f"候选抽帧：\n{rows}\n\n"
            "把结果回填到 shot_candidates.json 的 shots 数组；不能编造视频、时间码或 speaker。")


def _sentences(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return timing_contract.split_sentences(manifest)


def annotate_sentence_fit(seg: dict[str, Any], contract: dict[str, Any],
                          shot: dict[str, Any] | None) -> None:
    contradicted = ""
    if seg.get("visual_missing") or not shot:
        fit = "missing"
    elif contract.get("kind") != "functional":
        fit = "display"
    else:
        contradicted = demo_actions.contradiction(shot, contract)
        level = demo_actions.shot_fit(shot, contract)
        accepted = not contradicted and (bool(level) or (
            str(seg.get("selection_mode") or "").startswith("auto_top1_with_reuse_guard")
            and not seg.get("degraded_no_match")))
        fit = "related" if accepted else "off_topic"
    seg["sentence_fit"] = {"kind": contract.get("kind"), "fit": fit,
                           "topics": [t.get("id") for t in contract.get("topics") or []]}
    if contradicted:
        seg["sentence_fit"]["contradiction"] = contradicted


def focus_on_topic(shot: dict[str, Any], contract: dict[str, Any] | None) -> dict[str, Any]:
    from ..vision.vision_analyzer import EVIDENCE_MAX_S, segment_completed
    if (contract or {}).get("kind") != "functional":
        return shot
    topics = (contract or {}).get("topics") or []
    priority = max((int(topic.get("focus_priority") or 0) for topic in topics), default=0)
    focus_contract = ({**contract, "topics": [topic for topic in topics
                       if int(topic.get("focus_priority") or 0) == priority]}
                      if priority else contract)
    rows = demo_actions.topic_segments(shot, focus_contract)
    if not rows:
        return shot
    rows = sorted(rows, key=lambda r: not segment_completed(r))
    spans = [(_number(r.get("start")), _number(r.get("end"))) for r in rows]
    for interval in shot.get("evidence_intervals") or []:
        if not isinstance(interval, dict):
            continue
        left, right = _number(interval.get("start")), _number(interval.get("end"))
        anchor = _number(interval.get("frame_time"), (left + right) / 2.0)
        width = max(right - left, 1e-6)
        if any(start <= anchor <= end and (min(right, end) - max(left, start)) * 2 >= width
               for start, end in spans):
            return shot
    start, end = spans[0]
    end = min(end, start + EVIDENCE_MAX_S)
    if end <= start:
        return shot
    return {**shot, "evidence_intervals": [{
        "start": round(start, 3), "end": round(end, 3),
        "frame_time": round((start + end) / 2.0, 3), "evidence_source": "topic_segment"}]}


def narrow_evidence(shot: dict[str, Any], max_window_us: Any) -> dict[str, Any] | None:
    width = _number(max_window_us) / timing_contract.US * 0.95
    start, end, frame_ts = candidate_evidence_interval(shot)
    if width <= 0.1 or end - start <= width:
        return None
    center = min(max(frame_ts, start + width / 2.0), end - width / 2.0)
    left, right = center - width / 2.0, center + width / 2.0
    return {**shot, "evidence_intervals": [{
        "start": round(left, 3), "end": round(right, 3),
        "frame_time": round(frame_ts if left <= frame_ts <= right else center, 3),
        "evidence_source": "narrowed_to_sentence"}]}


def _candidate_score(claim: str, shot: dict[str, Any], requirements: Any = None) -> tuple[int, list[str]]:
    required = semantic_gate.inferred_claim_tags(claim)
    for tag in semantic_gate.normalize_tags(requirements):
        if tag not in required:
            required.append(tag)
    blob = " ".join([str(shot.get("description", "")),
                      *semantic_gate.normalize_tags(shot.get("visual_tags")),
                      *semantic_gate.normalize_tags(shot.get("evidence_tags"))])
    matched = [tag for tag in required if semantic_gate._matches(tag, blob)]
    score = len(matched) * 100
    if shot.get("description"):
        score += 10
    if shot.get("frame_exists"):
        score += 5
    if shot.get("action_complete") is True:
        score += 5
    if _number(shot.get("head_waste")) > 0.8 or _number(shot.get("tail_waste")) > 0.8:
        score -= 50
    return score, matched


def _variant_tiebreak(rows: list[dict[str, Any]], priority: Callable[[dict[str, Any]], tuple],
                      *, variant_index: int, score_tolerance: int,
                      quality_components: int | None = None) -> dict[str, Any] | None:
    if not rows:
        return None
    if quality_components is not None:
        ordered = _ordered_candidates(rows, priority, score_tolerance=score_tolerance,
                                      quality_components=quality_components)
        first = ordered[0]
        band = priority(first)[:quality_components]
        best_score = max(priority(row)[-1] for row in ordered if priority(row)[:quality_components] == band)
        pool = [row for row in ordered if priority(row)[:quality_components] == band
                and best_score - priority(row)[-1] <= max(0, int(score_tolerance))]
        return pool[int(variant_index) % len(pool)]
    ordered = sorted(rows, key=priority, reverse=True)
    best = ordered[0]
    best_priority = priority(best)
    if len(best_priority) < 2:
        return best
    quality_key = best_priority[:-1]
    best_score = _number(best_priority[-1])
    tolerance = max(0, int(score_tolerance))
    pool = [row for row in ordered
            if priority(row)[:-1] == quality_key
            and best_score - _number(priority(row)[-1]) <= tolerance]
    if len(pool) < 2:
        return best
    pool.sort(key=lambda row: (
        str(row.get("source_video") or ""),
        str((row.get("shot") or {}).get("setup_id") or ""),
        str((row.get("shot") or {}).get("action_phase") or ""),
        _number((row.get("shot") or {}).get("source_start")),
        str((row.get("shot") or {}).get("role") or ""),
        str(row.get("shot_id") or ""),
    ))
    return pool[int(variant_index) % len(pool)]


def _ordered_candidates(rows, priority, *, score_tolerance, quality_components):
    pending = sorted(rows, key=lambda row: (bool(row.get("eligible", True)),
        priority(row)[:quality_components], priority(row)[-1]), reverse=True)
    ordered = []
    while pending:
        head = pending[0]
        base = priority(head)[:quality_components]
        eligible = bool(head.get("eligible", True))
        top = priority(head)[-1]
        band = [row for row in pending if priority(row)[:quality_components] == base
                and bool(row.get("eligible", True)) == eligible
                and top - priority(row)[-1] <= max(0, int(score_tolerance))]
        band.sort(key=lambda row: (priority(row)[quality_components:-1], priority(row)[-1],
                                   str(row.get("shot_id", ""))), reverse=True)
        ordered.extend(band)
        consumed = {id(row) for row in band}
        pending = [row for row in pending if id(row) not in consumed]
    return ordered


def _look_key(shot: dict[str, Any] | None) -> str:
    shot = shot if isinstance(shot, dict) else {}
    setup = str(shot.get("setup_id") or "").strip()
    if not setup:
        return ""
    return f"{setup}|{str(shot.get('action') or '').strip()}"


def match_manifest(manifest: dict[str, Any], analysis: dict[str, Any], *, topk: int = 3,
                   auto_accept_top1: bool = True,
                   narration_timing: dict[str, Any] | None = None) -> dict[str, Any]:
    mode = manifest.get("selection_mode") or os.environ.get("JY_SELECTION_MODE")
    if mode == "ai_editor" or (not mode and "ai_editor_plan" in analysis):
        from . import ai_editor
        return ai_editor.match_manifest(manifest, analysis, narration_timing=narration_timing)
    shots = [s for s in analysis.get("shots", []) if isinstance(s, dict) and not s.get("excluded_from_pool")]
    recommendations: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    used_shot_ids: set[str] = set()
    source_use_counts: dict[str, int] = {}
    max_final_materials = max(1, int(manifest.get("max_final_materials", 24) or 24))
    selected_material_count = 0
    reuse_events: list[dict[str, Any]] = []
    degraded_matches: list[dict[str, Any]] = []
    material_gaps: list[dict[str, Any]] = []
    contract_issues: list[dict[str, Any]] = []
    preview_unresolved_matches: list[dict[str, Any]] = []
    visual_missing_matches: list[dict[str, Any]] = []
    ai_matches: dict[int, dict[str, dict[str, Any]]] = {}
    for item in analysis.get("semantic_matches", []) or []:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        rows = item.get("top3") or item.get("candidates") or []
        if isinstance(rows, list):
            ai_matches[index] = {
                str(row.get("shot_id")): row for row in rows
                if isinstance(row, dict) and str(row.get("shot_id", "")).strip()
            }
    max_source_reuse = max(1, int(manifest.get("max_source_reuse", 2) or 2))
    avoid_adjacent_source_repeat = bool(manifest.get("avoid_adjacent_source_repeat", True))
    sentence_rows = _sentences(manifest)
    category = str(manifest.get("category") or "")
    product = str(manifest.get("product") or "")

    def _contract(text: str, claim: str) -> dict[str, Any]:
        return demo_actions.sentence_contract(text, claim, category=category, product=product)
    direct_reservations: dict[int, set[str]] = {}
    variant_index = max(0, int(manifest.get("variant_index", 0) or 0))
    variant_tolerance = max(0, int(manifest.get("variant_score_tolerance", 8) or 0))
    ledger_usage = usage_ledger.load_usage(manifest)
    ledger_others = usage_ledger.other_task_counts(manifest)
    for reserve_index, reserve_segment in enumerate(sentence_rows, 1):
        reserve_text = str(reserve_segment.get("text", reserve_segment.get("caption", "")) or "").strip()
        reserve_claim = str(reserve_segment.get("claim_text") or reserve_text).strip()
        reserve_claims = demo_actions.requirements_for(reserve_text, reserve_claim, category)
        reserve_contract = _contract(reserve_text, reserve_claim)
        reserve_rows: set[str] = set()
        if reserve_contract.get("kind") != "functional" and not reserve_claims:
            direct_reservations[reserve_index] = reserve_rows
            continue
        reserve_minimum = 70 if reserve_index in ai_matches else 100
        for reserve_shot in shots:
            reserve_score, reserve_matched = _candidate_score(
                reserve_claim, reserve_shot,
                reserve_segment.get("visual_requirements", reserve_segment.get("required_visuals")))
            reserve_id = str(reserve_shot.get("shot_id") or "")
            ai_row = ai_matches.get(reserve_index, {}).get(reserve_id)
            if ai_row is not None and ai_row.get("contradictions"):
                continue
            if ai_row is not None:
                ai_claims = semantic_gate.normalize_tags(ai_row.get("matched_claims"))
                reserve_score = (max(0, min(100, int(_number(ai_row.get("score"), 0))))
                                 if ai_claims else 0)
                reserve_matched = ai_claims
            packaging = demo_actions.packaging_claim_direct(reserve_shot, reserve_claim)
            if packaging.get("ok"):
                reserve_score = max(reserve_score, 100)
                if "PACKAGING_CLAIM_DIRECT" not in reserve_matched:
                    reserve_matched = [*reserve_matched, "PACKAGING_CLAIM_DIRECT"]
            gate = demo_actions.judge(reserve_shot, reserve_claims)
            reserve_cta_ok, _reserve_cta_reason = demo_actions.cta_quantity_eligible(
                reserve_shot, reserve_text, category)
            if packaging.get("ok"):
                gate = {"status": "ok", "ok": True, "reason": "PACKAGING_CLAIM_DIRECT",
                        "packaging_claim": packaging}
            if (gate.get("ok") and reserve_cta_ok and reserve_score >= reserve_minimum
                    and demo_actions.shot_fit(reserve_shot, reserve_contract) > 0):
                reserve_rows.add(reserve_id)
        direct_reservations[reserve_index] = reserve_rows
    previous_source = ""
    from .. import rulepack
    from ..policy import scene_rules
    context_rows = []
    for context_index, context_seg in enumerate(sentence_rows, 1):
        context_audio, _ = timing_contract.duration_for(
            narration_timing, context_index,
            key=timing_contract.sentence_key(context_seg, context_index), segment=context_seg)
        context_rows.append({**context_seg, "video": "context_pending",
                             "audio_duration_us": context_audio})
    context_groups = scene_rules._split_groups(
        context_rows, rulepack.for_manifest(manifest), {}, category=category)
    context_by_index: dict[int, dict[str, Any]] = {}
    for context_group in context_groups:
        if len(context_group["positions"]) < 2 or context_group["scene"].get("id") == "absorb_test":
            continue
        if any(p + 1 in context_by_index for p in context_group["positions"]):
            continue
        context_group["key"] = f"{context_group['scene']['id']}:{context_group['positions'][0]}"
        for context_position in context_group["positions"]:
            context_by_index[context_position + 1] = context_group
    context_holds: dict[str, str] = {}
    previous_shot: dict[str, Any] | None = None
    avoid_similar = bool(manifest.get("avoid_similar_shots"))
    used_looks: set[str] = set()
    absorb_hold_id = ""
    absorb_hold_source = ""

    def _audit_ready_row(row: dict[str, Any]) -> bool:
        shot = row.get("shot") if isinstance(row.get("shot"), dict) else {}
        return (shot.get("status") == "ready_for_matching"
                and shot.get("action_complete") is True)
    for index, source_segment in enumerate(sentence_rows, 1):
        text = str(source_segment.get("text", source_segment.get("caption", "")) or "").strip()
        claim = str(source_segment.get("claim_text") or text).strip()
        intents = demo_actions.infer_intents(text, claim, category)
        primary_intent = intents[0] if intents else "unknown"
        contract = _contract(text, claim)
        functional = contract["kind"] == "functional"
        demo_sentence = demo_actions.is_demo_contract(contract)
        required_claim_objs = demo_actions.requirements_for(text, claim, category)
        audio_duration_us, timing_certainty = timing_contract.duration_for(
            narration_timing, index,
            key=timing_contract.sentence_key(source_segment, index),
            segment=source_segment)
        time_sensitive = any(c.evidence_required for c in required_claim_objs)
        absorb_role = _absorb_text_role(manifest, text)
        absorb_scene = None
        if absorb_role == "hit":
            from .. import rulepack
            absorb_scene = next(
                (s for s in rulepack.for_manifest(manifest).get("scenes") or []
                 if isinstance(s, dict) and s.get("id") == "absorb_test"), None)
        in_absorb_run = absorb_role == "hit" or (absorb_role == "follow" and bool(absorb_hold_id))
        if not in_absorb_run:
            absorb_hold_id = ""
            absorb_hold_source = ""
        share_absorb = bool(absorb_hold_id) and in_absorb_run
        context_group = context_by_index.get(index)
        context_hold = context_holds.get(context_group["key"], "") if context_group else ""
        display_contract = (
            not _preview_delivery(manifest) and not functional and not required_claim_objs
            and not semantic_gate.inferred_claim_tags(claim)
            and not ({"cta", "quantity"} & set(intents))
            and not any(k in text for k in demo_actions._FUNCTIONAL_ACTION_GUARD))
        ranked = []
        for shot in shots:
            shot = focus_on_topic(shot, contract)
            score, matched = _candidate_score(
                claim, shot,
                source_segment.get("visual_requirements", source_segment.get("required_visuals")))
            shot_id = str(shot.get("shot_id", ""))
            ai_row = ai_matches.get(index, {}).get(shot_id)
            if ai_row is not None:
                ai_claims = semantic_gate.normalize_tags(ai_row.get("matched_claims"))
                score = (max(0, min(100, int(_number(ai_row.get("score"), 0))))
                         if ai_claims else 0)
                matched = ai_claims
                if ai_row.get("contradictions"):
                    score, matched = 0, []
            raw_score = score
            score = max(0, min(100, score))
            packaging_claim = demo_actions.packaging_claim_direct(shot, claim)
            if packaging_claim.get("ok"):
                score = max(score, 100)
                if "PACKAGING_CLAIM_DIRECT" not in matched:
                    matched = [*matched, "PACKAGING_CLAIM_DIRECT"]
            source_video = str(shot.get("video", ""))
            scene_continuation = bool(
                context_hold and shot_id == context_hold and context_group
                and rulepack.shot_has_visual(context_group["scene"], shot))
            reuse_count = source_use_counts.get(source_video, 0)
            reuse_reasons: list[str] = []
            if ai_row is not None and ai_row.get("contradictions"):
                reuse_reasons.append("MODEL_CONTRADICTED")
            if shot_id in used_shot_ids and not (scene_continuation or (share_absorb and shot_id == absorb_hold_id)):
                reuse_reasons.append("exact_shot_already_used")
            if (reuse_count >= max_source_reuse
                    and not (scene_continuation or (share_absorb and source_video == absorb_hold_source))):
                reuse_reasons.append("source_video_reuse_limit")
            fit = demo_actions.shot_fit(shot, contract)
            contradicted = demo_actions.contradiction(shot, contract)
            if (functional and not fit and not contradicted
                    and not demo_actions.topic_hard_excluded(shot, contract)
                    and not any(t.get("id") in demo_actions.KEYWORD_LOCKED_TOPICS
                                for t in contract.get("topics") or []) and matched
                    and ai_row is not None and score >= 70):
                raw = ai_row.get("matched_claims")
                raw = raw if isinstance(raw, list) else [raw]
                if not demo_actions.printed_only_match([str(c) for c in raw if c], contract):
                    fit = 1
            if contradicted:
                reuse_reasons.append("CONTRADICTED")
            if not fit:
                reuse_reasons.append("OFF_TOPIC")
            eligible = not reuse_reasons
            window = candidate_window(shot, audio_duration_us=audio_duration_us,
                                      manifest=manifest, time_sensitive=time_sensitive)
            if (not window.ok and not time_sensitive
                    and window.reason == timing_contract.REASON_EVIDENCE_SPAN_TOO_LONG):
                narrowed = narrow_evidence(shot, (window.detail or {}).get("max_window_us"))
                if narrowed is not None:
                    retry = candidate_window(narrowed, audio_duration_us=audio_duration_us,
                                             manifest=manifest, time_sensitive=time_sensitive)
                    if retry.ok:
                        shot, window = narrowed, retry
            claim_gate = demo_actions.judge(shot, required_claim_objs)
            if packaging_claim.get("ok"):
                claim_gate = {"status": "ok", "ok": True,
                              "reason": "PACKAGING_CLAIM_DIRECT",
                              "packaging_claim": packaging_claim}
            cta_ok, cta_reason = demo_actions.cta_quantity_eligible(shot, text, category)
            if (absorb_role == "hit" and not cta_ok
                    and demo_actions.absorb_quantity_context(text, category)):
                cta_ok, cta_reason = True, "ABSORB_GROUP_NOT_PACK_QUANTITY"
            absorb_visual = bool(
                absorb_scene is not None and rulepack.shot_has_visual(absorb_scene, shot))
            ranked.append({
                "score": score, "raw_score": raw_score, "score_source": "model" if ai_row is not None else "rule",
                "shot_id": shot_id, "shot": shot, "matched": matched, "fit": fit,
                "source_video": source_video, "reuse_count_before": reuse_count,
                "eligible": eligible, "reuse_block_reason": reuse_reasons,
                "display_carry_ok": (display_contract and _audit_ready_row({"shot": shot})
                                     and str(shot.get("role") or "") == "product_display"
                                     and not demo_actions.is_empty_shot(shot)),
                "scene_continuation": scene_continuation,
                "scene_context_ok": bool(display_contract and scene_continuation),
                "claim_gate": claim_gate,
                "packaging_claim": packaging_claim,
                "cta_visual_ok": cta_ok,
                "cta_visual_reason": cta_reason,
                "absorb_visual": absorb_visual,
                "window": window,
                "window_ok": bool(window.ok),
                "window_reason": str(window.reason or ""),
                "fits_narration": narration_fits(shot, text, manifest),
            })

        minimum_match_score = 70 if index in ai_matches else 100
        required_claims = list(dict.fromkeys(
            semantic_gate.inferred_claim_tags(text)
            + semantic_gate.inferred_claim_tags(claim)))

        def _tier(row: dict[str, Any]) -> tuple[int, str]:
            if row.get("packaging_claim", {}).get("ok"):
                return 2, "PACKAGING_CLAIM_DIRECT"
            if not required_claims:
                return 0, ""
            blob = semantic_gate.shot_evidence_text(row["shot"])
            bases = []
            for tag in required_claims:
                if semantic_gate._matches(tag, blob):
                    bases.append((2, tag))
                    continue
                hit = semantic_gate._associative_hit(tag, blob)
                if not hit:
                    return 0, ""
                bases.append((1, f"{tag}←{hit}"))
            return min(rank for rank, _ in bases), "; ".join(basis for _, basis in bases)

        def _evidence_qualified(row: dict[str, Any]) -> bool:
            gate = row["claim_gate"]
            absorb_ok = bool(row.get("absorb_visual")) and all(
                not c.evidence_required or c.claim_id in {"C-ABSORB-SPEED", "C-ABSORB-CAPACITY"}
                or demo_actions.judge_claim(row["shot"], c)[0] for c in required_claim_objs)
            claim_ok = bool(gate.get("ok")) or absorb_ok
            if any(c.evidence_required and not c.contract_defined for c in required_claim_objs):
                claim_ok = bool(row.get("packaging_claim", {}).get("ok"))
            perception_ok = (demo_actions.perception_reliability(row["shot"])["ok"]
                             or bool(row.get("packaging_claim", {}).get("ok")))
            evidence_ok = True
            if required_claims:
                blob = semantic_gate.shot_evidence_text(row["shot"])
                supported = [semantic_gate.claim_supported(tag, blob) for tag in required_claims]
                evidence_ok = (all(supported)
                               or (absorb_ok and set(required_claims) <= {"吸水"})
                               or bool(row.get("packaging_claim", {}).get("ok")))
            return (_audit_ready_row(row) and perception_ok and claim_ok and row.get("cta_visual_ok", True)
                    and evidence_ok)

        def _priority(row: dict[str, Any]) -> tuple:
            tier, _basis = _tier(row)
            semantic_ok = row["score"] >= minimum_match_score
            window_ok = bool(row["window_ok"])
            usable = (_evidence_qualified(row) and window_ok
                      and (semantic_ok or tier > 0 or row.get("display_carry_ok", False)
                                           or row.get("scene_context_ok", False)))
            role_fit = demo_actions.intent_role_score(row["shot"], intents)
            if (demo_actions.paper_unspecified_pack_line(text, category)
                    and row.get("cta_visual_reason") in {
                        "VISIBLE_MULTI_PACK_OR_QUANTITY", "VISIBLE_PURCHASE_UNIT_COUNT",
                        "PAPER_UNSPECIFIED_PACK_MIX"}):
                role_fit = max(role_fit, 6)
            if row.get("display_carry_ok"):
                role_fit = 6 + sum(demo_actions.opening_display_rank(row["shot"]))
            diversity_fit = 0
            if previous_source and row["source_video"] != previous_source:
                diversity_fit += 2
            if previous_shot is not None:
                prev_setup = str(previous_shot.get("setup_id") or "")
                cur_setup = str(row["shot"].get("setup_id") or "")
                prev_phase = str(previous_shot.get("action_phase") or "")
                cur_phase = str(row["shot"].get("action_phase") or "")
                if prev_setup and cur_setup and prev_setup != cur_setup:
                    diversity_fit += 1
                if prev_phase and cur_phase and prev_phase != cur_phase:
                    diversity_fit += 1
            phase_fit = 0
            if {"effect", "usage"} & set(intents):
                phase_fit = {"perform": 2, "result": 1}.get(
                    str(row["shot"].get("action_phase") or "").strip().lower(), 0)
            ledger_key = usage_ledger.shot_key(
                row["shot"].get("video"), row["shot"].get("source_start"))
            used = ledger_usage.get(ledger_key)
            fresh = 0 if used == usage_ledger.SAME_TASK else 1
            spread = 0 if demo_sentence else -ledger_others.get(ledger_key, 0)
            novel = int(not (avoid_similar and _look_key(row["shot"]) in used_looks))
            located = int(bool(functional and demo_actions.topic_segments(row["shot"], contract)))
            topic_ids = {t.get("id") for t in contract.get("topics") or []}
            pack_direct = int(bool((row.get("packaging_claim") or {}).get("ok")))
            surface_rank = (demo_actions.surface_action_rank(row["shot"])
                            if topic_ids & {"surface", "soft", "chafe"} else 0)
            lint_rank = (demo_actions.lint_action_rank(row["shot"])
                         if "lint_free" in topic_ids else 0)
            count_rank = (demo_actions.count_readable_rank(row["shot"], contract)
                          if topic_ids & {"count", "layers", "sheet_count"} else 0)
            return (int(usable), int(row.get("scene_continuation", False)), tier,
                    int(semantic_ok and window_ok), int(window_ok and tier > 0),
                    int(semantic_ok), int(row.get("fit", 1)), pack_direct, count_rank, lint_rank, surface_rank, located, int(role_fit),
                    int(phase_fit), novel, fresh, spread, int(diversity_fit), row["score"])


        def _valid_alternative(other: dict[str, Any], current: dict[str, Any]) -> bool:
            if not other["eligible"] or not _priority(other)[0]:
                return False
            other_quality, current_quality = _priority(other)[:14], _priority(current)[:14]
            return (other_quality > current_quality
                    or (other_quality == current_quality
                        and current["score"] - other["score"] <= variant_tolerance))

        future_reserved = set().union(*(direct_reservations.get(i, set())
                                        for i in range(index + 1, len(sentence_rows) + 1)))
        if display_contract and any(r["eligible"] and _priority(r)[0]
                                    and r["shot_id"] not in future_reserved for r in ranked):
            for row in ranked:
                if row["eligible"] and row["shot_id"] in future_reserved:
                    row["eligible"] = False
                    row["reuse_block_reason"].append("reserved_for_later_functional_sentence")

        adjacent_blocked = 0
        if avoid_adjacent_source_repeat and previous_source and not (share_absorb or context_hold):
            for r in ranked:
                if (r["eligible"] and r["source_video"] == previous_source
                        and any(other["source_video"] != previous_source
                                and _valid_alternative(other, r) for other in ranked)):
                    r["eligible"] = False
                    r["reuse_block_reason"] = [*r["reuse_block_reason"], "adjacent_source_repeat"]
                    adjacent_blocked += 1
        setup_blocked = 0
        if previous_shot is not None and not (share_absorb or context_hold):
            def _conflict(row: dict[str, Any]) -> bool:
                return demo_actions.repeat_conflict(previous_shot, row["shot"])
            for r in ranked:
                if (r["eligible"] and _conflict(r)
                        and any(not _conflict(other) and _valid_alternative(other, r)
                                for other in ranked)):
                    r["eligible"] = False
                    r["reuse_block_reason"] = [*r["reuse_block_reason"], "same_setup_same_phase"]
                    setup_blocked += 1
        ranked = _ordered_candidates(ranked, _priority, score_tolerance=variant_tolerance, quality_components=14)
        for undefined in (c for c in required_claim_objs if c.evidence_required and not c.contract_defined):
            contract_issues.append(demo_actions.material_gap(index, text, claim, [undefined], shots))
        for gap_claim in demo_actions.unmet_claims(shots, required_claim_objs):
            if not gap_claim.contract_defined:
                continue
            material_gaps.append(
                demo_actions.material_gap(index, text, claim, [gap_claim], shots))
        top = []
        for row in ranked[:max(1, int(topk))]:
            shot = row["shot"]
            top.append({"shot_id": row["shot_id"], "score": row["score"], "matched_claims": row["matched"],
                        "video": shot.get("video"), "source_start": shot.get("source_start"),
                        "duration": shot.get("duration"), "description": shot.get("description"),
                        "frame_path": shot.get("frame_path"), "status": shot.get("status"),
                        "eligible": row["eligible"], "usable": bool(_priority(row)[0]),
                        "priority": list(_priority(row)), "score_source": row["score_source"],
                         "raw_score": row["raw_score"], "window_reason": row["window_reason"],
                         "match_tier": {2: "exact", 1: "fuzzy"}.get(_tier(row)[0], "semantic_only"),
                         "match_basis": _tier(row)[1],
                        "claim_gate": row["claim_gate"], "cta_visual_ok": row["cta_visual_ok"],
                        "reuse_count_before": row["reuse_count_before"],
                        "reuse_block_reason": row["reuse_block_reason"]})
        recommendations.append({"index": index, "text": text, "claim_text": claim,
                                "intent": primary_intent, "intents": intents,
                                "top3": top, "adjacent_source_blocked": bool(adjacent_blocked),
                                "same_setup_same_phase_blocked": int(setup_blocked),
                                "required_claims": [c.as_dict() for c in required_claim_objs]})
        eligible_good = _variant_tiebreak(
            [row for row in ranked if row["eligible"]], _priority,
            variant_index=variant_index, score_tolerance=variant_tolerance, quality_components=14)
        duration_degraded = False
        if eligible_good is not None:
            if not _priority(eligible_good)[0]:
                eligible_good = None
            elif not (eligible_good["window_ok"]
                      and (eligible_good["score"] >= minimum_match_score
                           or _tier(eligible_good)[0] > 0)):
                duration_degraded = True
        if eligible_good is not None and not _audit_ready_row(eligible_good):
            ready_usable = [row for row in ranked
                            if row["eligible"] and _audit_ready_row(row) and _priority(row)[0]]
            replacement = _variant_tiebreak(
                ready_usable, _priority,
                variant_index=variant_index, score_tolerance=variant_tolerance, quality_components=14)
            if replacement is not None:
                eligible_good = replacement
        span_parts: list[dict[str, Any]] | None = None
        span_solution = None
        span_rows: list[dict[str, Any]] | None = None
        multi_shot = False
        degraded_fallback: dict[str, Any] | None = None
        unmatched_fallback = False
        preview_unresolved = False
        preview_reason = ""
        preview_mode = str(manifest.get("delivery_mode") or "").lower() in (
            "preview", "preview_only", "预览")

        def _append_visual_missing(reason: str, reason_code: str = "VISUAL_MISSING") -> None:
            estimated_s = max(
                1.0,
                _number(audio_duration_us) / timing_contract.US + NARRATION_TAIL_PAD,
                estimated_narration_seconds(text) + NARRATION_TAIL_PAD,
            )
            operator_note = (
                "该句没有满足严格画面匹配、证据或复用约束的可审计素材；"
                "已留黑画面，保留完整旁白/配音、字幕和文案。补充相似素材后重跑该句。"
            )
            segment = {
                **{k: v for k, v in source_segment.items()
                   if k not in {"video", "source_start", "source_end", "duration", "in"}},
                "video": None,
                "source_start": 0.0,
                "source_end": 0.0,
                "duration": round(estimated_s, 6),
                "text": text,
                "claim_text": claim,
                "visual_requirements": semantic_gate.inferred_claim_tags(claim),
                "evidence_intervals": [],
                "action_complete": False,
                "temporary_shot_id": None,
                "selection_mode": "visual_missing",
                "visual_missing": True,
                "visual_missing_reason": str(reason),
                "visual_missing_reason_code": str(reason_code),
                "operator_note": operator_note,
                "degraded_no_match": False,
                "audio_duration_us": int(audio_duration_us),
                "timing_certainty": timing_certainty,
                "video_speed": 1.0,
                "window_solution": None,
                "window_reason": "VISUAL_MISSING",
                "preview_unresolved": True,
                "preview_reason": str(reason),
                "multi_shot": False,
                "span_parts": None,
                "span_solution": None,
            }
            segments.append(segment)
            visual_missing_matches.append({
                "index": index,
                "text": text,
                "claim_text": claim,
                "reason": str(reason),
                "reason_code": str(reason_code),
                "operator_note": operator_note,
                "audio_duration_us": int(audio_duration_us),
                "timing_certainty": timing_certainty,
            })
        if not eligible_good:
            evidence_reqs = [c for c in required_claim_objs if c.evidence_required]
            had_good = next((row for row in ranked if row["score"] >= minimum_match_score), None)
            reuse_reason_codes = {"exact_shot_already_used", "source_video_reuse_limit",
                                  "adjacent_source_repeat", "same_setup_same_phase"}
            if had_good and all(
                    not row["eligible"] and reuse_reason_codes.intersection(row["reuse_block_reason"])
                    for row in ranked if row["score"] >= minimum_match_score):
                block_reasons = sorted({reason for row in ranked if row["score"] >= minimum_match_score
                                        for reason in row["reuse_block_reason"]})
                if preview_mode:
                    _append_visual_missing(
                        "语义相关镜头均已被精确镜头/来源复用/相邻同源/同机位同阶段约束排除："
                        + ("、".join(block_reasons) or "reuse_guard"),
                        "SHOT_REUSE_LIMIT",
                    )
                    continue
                pending.append({"index": index, "type": "SHOT_REUSE_LIMIT",
                                "message": "可证明该句口播的镜头已达到重复使用上限，禁止继续重复展示",
                                "claim_text": claim, "max_source_reuse": max_source_reuse,
                                "block_reasons": block_reasons, "candidates": top})
                continue
            semantic_ok_rows = [row for row in ranked
                                if row["eligible"] and row["score"] >= minimum_match_score
                                and _evidence_qualified(row)]
            if semantic_ok_rows and not any(r["window_ok"] for r in semantic_ok_rows):
                span = plan_span([r["shot"] for r in semantic_ok_rows],
                                 audio_duration_us=audio_duration_us, manifest=manifest,
                                 time_sensitive=time_sensitive)
                picked_rows = _commit_span(span, semantic_ok_rows) if span["ok"] else None
                if picked_rows:
                    eligible_good = picked_rows[0]
                    span_rows = picked_rows
                    span_parts = [dict(item["part"], **{
                        "shot_id": str(item["shot"].get("shot_id") or ""),
                        "video": item["shot"].get("video"),
                        "scene_source_start": item["shot"].get("source_start"),
                        "scene_source_end": item["shot"].get("source_end"),
                        "evidence_intervals": _span_evidence_intervals(
                            item["shot"], claim, item["segment"]),
                    }) for item in span["parts"]]
                    multi_shot = len(span_parts) > 1
                    span_solution = span["solution"]
                else:
                    if preview_mode:
                        eligible_good = max(semantic_ok_rows, key=_priority)
                        preview_unresolved = True
                        preview_reason = str(span.get("reason") or "")
                    else:
                        detail = dict(span.get("detail") or {})
                        rows = sorted(semantic_ok_rows,
                                      key=lambda r: (_number((r["window"].detail or {}).get("required_us"), 0)
                                                     - _number((r["window"].detail or {}).get("usable_us"), 0),
                                                     -r["score"]))
                        best = rows[0]
                        first_reason = str(detail.get("first_reason")
                                           or (best["window"].detail or {}).get("first_reason")
                                           or span.get("reason") or best["window_reason"])
                        pending.append({
                            "index": index, "type": "SHOT_TIMING_INFEASIBLE",
                            "reason": first_reason,
                            "message": "该句口播的**真实音频时长**在单镜窗口与多镜组合内均无解；"
                                       "需规划层换镜或如实上报素材缺口，禁止静默改用语义更弱的镜头",
                            "claim_text": claim,
                            "text": text,
                            "audio_duration_us": int(audio_duration_us),
                            "timing_certainty": timing_certainty,
                            "time_sensitive": bool(time_sensitive),
                            "span_attempt": {"reason": str(span.get("reason") or ""),
                                             "ok": bool(span.get("ok")),
                                             "tried_parts": int(detail.get("tried_parts") or 0),
                                             "candidate_count": int(detail.get("candidate_count") or 0),
                                             "capacity_us": detail.get("capacity_us"),
                                             "shortfall_us": detail.get("shortfall_us"),
                                             "detail": detail},
                            "infeasible": [{"shot_id": r["shot_id"], "video": r["source_video"],
                                            "score": r["score"], "reason": r["window_reason"],
                                            "detail": r["window"].detail} for r in rows[:5]],
                            "candidates": top})
                        continue
            if eligible_good is None:
                fallback_pool = [row for row in ranked if row["eligible"]]
                if required_claims:
                    fallback_pool = [
                        row for row in fallback_pool
                        if all(semantic_gate.claim_supported(
                            tag, semantic_gate.shot_evidence_text(row["shot"]))
                               for tag in required_claims)
                    ]
                if "cta" in intents or "quantity" in intents:
                    fallback_pool = [row for row in fallback_pool
                                     if row.get("cta_visual_ok", True)]
                    if not fallback_pool:
                        material_gaps.append({
                            "index": index,
                            "type": "MATERIAL_GAP",
                            "reason": "CTA_REQUIRES_MULTI_PACK_QUANTITY_SHOT",
                            "text": text,
                            "claim_text": claim,
                            "message": "CTA/数量话术没有多包、成排、整箱或可见数量关系；保留旁白字幕，不硬插单包特写",
                        })
                if preview_mode:
                    fallback_pool = [row for row in fallback_pool
                                     if _tier(row)[0] > 0
                                     or row["score"] >= minimum_match_score]
                restrict_fallback = bool(evidence_reqs) and not preview_mode and all(
                    c.evidence_required for c in required_claim_objs)
                if restrict_fallback:
                    def _fallback_ok(row: dict[str, Any]) -> bool:
                        related_reason = demo_actions.fallback_reason(
                            row["shot"], required_claim_objs)
                        if related_reason:
                            row["fallback_reason"] = related_reason
                            return True
                        return (demo_actions.fallback_allowed(row["shot"])
                                and row["claim_gate"].get("status") != "blocked")

                    fallback_pool = [row for row in fallback_pool if _fallback_ok(row)]
                future_reserved = set().union(
                    *(direct_reservations.get(future_index, set())
                      for future_index in range(index + 1, len(sentence_rows) + 1))
                )
                if future_reserved:
                    fallback_pool = [row for row in fallback_pool
                                     if row["shot_id"] not in future_reserved]
                eligible_good = max(fallback_pool, key=_priority, default=None)
                if eligible_good is not None and not eligible_good["window_ok"]:
                    detail = eligible_good["window"].detail or {}
                    if preview_mode:
                        preview_unresolved = True
                        preview_reason = str(eligible_good["window_reason"])
                    else:
                        pending.append({
                            "index": index, "type": "SHOT_TIMING_INFEASIBLE",
                            "reason": str(eligible_good["window_reason"]),
                            "message": "该句口播的真实音频时长在**全部可选镜头**的允许窗口内都无解；"
                                       "需规划层换镜或如实上报素材缺口",
                            "claim_text": claim, "text": text,
                            "audio_duration_us": int(audio_duration_us),
                            "timing_certainty": timing_certainty,
                            "time_sensitive": bool(time_sensitive),
                            "detail": detail,
                            "candidates": top})
                        continue
                if eligible_good is None and not preview_mode:
                    physical = bool(evidence_reqs) or bool(required_claims)
                    quantity_line = ("quantity" in intents) or any(
                        token in text for token in ("囤", "一箱", "一提", "多包", "成箱"))
                    if not physical and not quantity_line and not functional:
                        display_rows = []
                        for row in ranked:
                            if not row["eligible"] or not row["window_ok"] or not _audit_ready_row(row):
                                continue
                            role = str((row.get("shot") or {}).get("role") or "")
                            if role not in {"product_display", "context"}:
                                continue
                            if demo_actions.is_empty_shot(row["shot"]):
                                continue
                            display_rows.append(row)
                        picked = _variant_tiebreak(
                            display_rows, _priority,
                            variant_index=variant_index, score_tolerance=variant_tolerance, quality_components=14)
                        if picked is not None:
                            eligible_good = picked
                            degraded_fallback = {
                                "reason": "DISPLAY_CARRY",
                                "score": picked["score"],
                                "minimum_match_score": minimum_match_score,
                                "unmatched_fallback": True,
                                "match_tier": "display",
                                "match_basis": "展示承接",
                                "fallback_reason": "DISPLAY_CARRY",
                                "audio_duration_us": int(audio_duration_us),
                                "timing_certainty": timing_certainty,
                                "window_reason": str(picked["window_reason"]),
                                "duration_degraded": False,
                                "message": "该句无物理卖点，使用同商品已就绪的展示或场景镜头承接",
                            }
                if eligible_good is None:
                    if preview_mode:
                        _append_visual_missing(
                            "素材库中没有同时满足画面相关性、证据完整性和复用约束的可用镜头",
                            "SHOT_NO_MATCH",
                        )
                        continue
                    else:
                        pending.append({
                            "index": index, "type": "SHOT_NO_MATCH",
                            "message": "当前商品素材没有任何可用的镜头（可选的都已被重复使用上限占用）"
                                       if not evidence_reqs else
                                       "该句要求直接证据，但素材库里没有可承担证明的镜头，"
                                       "且包装展示/空镜已被禁止兜底",
                            "claim_text": claim, "candidates": top,
                            "material_gap": bool(evidence_reqs)})
                        continue
                unmatched_fallback = True
        if (preview_mode and not multi_shot and not eligible_good["window_ok"]
                and eligible_good["window_reason"] == timing_contract.REASON_EVIDENCE_SPAN_TOO_LONG):
            narrowed = narrow_evidence(eligible_good["shot"],
                                       (eligible_good["window"].detail or {}).get("max_window_us"))
            retry = (candidate_window(narrowed, audio_duration_us=audio_duration_us,
                                      manifest=manifest, time_sensitive=time_sensitive)
                     if narrowed is not None else None)
            if retry is not None and retry.ok:
                eligible_good = {**eligible_good, "shot": narrowed, "window": retry}
                preview_unresolved = True
                preview_reason = (f"{timing_contract.REASON_EVIDENCE_SPAN_TOO_LONG}"
                                  ":NARROWED_FOR_PREVIEW")
        window_solution = eligible_good["window"]
        display_carry = bool((eligible_good.get("display_carry_ok") or eligible_good.get("scene_context_ok"))
                             and not unmatched_fallback)
        if degraded_fallback is None and not preview_unresolved and not display_carry:
            tier_rank, tier_basis = _tier(eligible_good)
            if (unmatched_fallback or tier_rank == 1
                    or not (eligible_good["score"] >= minimum_match_score
                            and eligible_good["window_ok"])):
                reasons: list[str] = []
                if eligible_good["score"] < minimum_match_score:
                    reasons.append(f"语义分 {eligible_good['score']} 未达 {minimum_match_score}")
                if not eligible_good["window_ok"]:
                    reasons.append(
                        f"该素材装不下这句配音（求解失败：{eligible_good['window_reason']}；"
                        f"真实音频 {audio_duration_us / timing_contract.US:.2f}s，"
                        f"窗口求解口径的可用 {_number((window_solution.detail or {}).get('usable_us'), 0) / timing_contract.US:.2f}s）")
                if unmatched_fallback:
                    fallback_reason = str(eligible_good.get("fallback_reason") or "")
                    if fallback_reason == "PRODUCT_SELLING_POINT_CLOSEUP_DEGRADED":
                        reasons.append("没有直接动作/结果证据，使用与卖点相关的产品特写降级承接")
                    else:
                        reasons.append("素材库里没有能证明该句口播的镜头（AI 候选为空或全部低于阈值），"
                                       "本段为兜底采用，成片画面已打「素材待补」标注")
                if tier_rank == 1:
                    reasons.append(f"相关画面降级承接，未升级为直接证据（{tier_basis}）")
                elif tier_rank == 0:
                    reasons.append("句中没有可识别的卖点关键词（CLAIM_SYNONYMS 未覆盖），"
                                   "画面相关性无法用标签核验"
                                   if not required_claims else "画面与该句卖点无直接关系")
                degraded_fallback = {
                    "reason": "SHOT_NO_MATCH_DEGRADED",
                    "score": eligible_good["score"],
                    "minimum_match_score": minimum_match_score,
                    "unmatched_fallback": unmatched_fallback,
                    "match_tier": "fallback" if unmatched_fallback
                    else {2: "exact", 1: "fuzzy"}.get(tier_rank, "semantic_only"),
                    "match_basis": tier_basis,
                    "fallback_reason": str(eligible_good.get("fallback_reason") or ""),
                    "audio_duration_us": int(audio_duration_us),
                    "timing_certainty": timing_certainty,
                    "window_reason": str(eligible_good["window_reason"]),
                    "duration_degraded": duration_degraded,
                    "message": "该句为降级采用：" + "；".join(reasons)}
        selected = eligible_good["shot"]
        formal_rejected = bool(str(manifest.get("delivery_mode") or "").lower() == "formal"
                               and (degraded_fallback or preview_unresolved))
        if formal_rejected:
            pending.append({
                "index": index, "type": "FORMAL_EVIDENCE_REQUIRED", "text": text,
                "claim_text": claim, "shot_id": eligible_good["shot_id"],
                "reason": (degraded_fallback or {}).get("reason") or preview_reason,
                "claim_gate": eligible_good.get("claim_gate"),
                "message": "保留候选供诊断；该句证据或时间窗未满足正式要求，不能交给写稿当成通过。",
            })
        material_cost = len(span_parts) if multi_shot and span_parts else 1
        if selected_material_count + material_cost > max_final_materials:
            material_gaps.append({
                "index": index,
                "type": "MATERIAL_GAP",
                "reason": "MAX_FINAL_MATERIALS_REACHED",
                "text": text,
                "claim_text": claim,
                "max_final_materials": max_final_materials,
                "selected_material_count": selected_material_count,
                "requested_material_count": material_cost,
                "message": "已达到24条素材上限；保留本段口播与字幕，不为满足素材数强行插镜头",
            })
            _append_visual_missing(
                "达到单条成片素材上限；本段保留口播字幕并留空",
                "MAX_FINAL_MATERIALS_REACHED",
            )
            continue
        selected_top = next((item for item in top if item["shot_id"] == eligible_good["shot_id"]), None)
        if selected_top is None:
            selected_top = {"shot_id": eligible_good["shot_id"], "score": eligible_good["score"],
                            "matched_claims": eligible_good["matched"],
                            "video": selected.get("video"),
                            "source_start": selected.get("source_start"),
                            "duration": selected.get("duration"),
                            "description": selected.get("description"),
                            "frame_path": selected.get("frame_path"),
                            "status": selected.get("status"),
                            "eligible": True,
                            "reuse_count_before": eligible_good["reuse_count_before"],
                            "reuse_block_reason": []}
        if not auto_accept_top1:
            pending.append({"index": index, "type": "SHOT_MATCH_MANUAL_DISABLED",
                            "message": "当前策略要求自动采用 Top1；未启用人工选镜头", "claim_text": claim,
                            "selected": top[0]})
            continue
        top[:] = [selected_top, *(item for item in top
                                  if item["shot_id"] != selected_top["shot_id"])][:max(1, int(topk))]
        recommendations[-1]["selected_shot_id"] = selected_top["shot_id"]
        if not selected or selected.get("status") != "ready_for_matching" or selected.get("action_complete") is not True:
            if preview_mode:
                _append_visual_missing(
                    "候选镜头尚未完成画面描述/证据标签/动作确认，不能作为可审计画面使用",
                    "SHOT_ANALYSIS_PENDING",
                )
                continue
            pending.append({"index": index, "type": "SHOT_ANALYSIS_PENDING",
                            "message": "Top1 镜头缺少完整画面描述、证据标签或动作完成确认", "claim_text": claim,
                            "selected": selected_top})
            continue
        selected_id = str(selected.get("shot_id", ""))
        selected_source = str(selected.get("video", ""))
        absorb_shared = bool(share_absorb and selected_id == absorb_hold_id)
        context_shared = bool(eligible_good.get("scene_continuation"))
        if not absorb_shared and not context_shared:
            source_use_counts[selected_source] = source_use_counts.get(selected_source, 0) + 1
        used_shot_ids.add(selected_id)
        if context_group and rulepack.shot_has_visual(context_group["scene"], selected):
            context_holds[context_group["key"]] = selected_id
        if in_absorb_run:
            absorb_hold_id = selected_id
            absorb_hold_source = selected_source
        if source_use_counts[selected_source] > 1:
            reuse_events.append({"index": index, "shot_id": selected_id,
                                 "video": selected_source,
                                 "source_reuse_count": source_use_counts[selected_source],
                                 "reason": "distinct_evidence_required"})
        if multi_shot and span_rows:
            for part_index, extra in enumerate(span_rows[1:], start=2):
                extra_shot = extra.get("shot") or {}
                extra_id = str(extra_shot.get("shot_id") or "")
                extra_source = str(extra_shot.get("video") or "")
                if extra_id:
                    used_shot_ids.add(extra_id)
                if extra_source:
                    source_use_counts[extra_source] = source_use_counts.get(extra_source, 0) + 1
                    reuse_events.append({"index": index, "shot_id": extra_id,
                                         "video": extra_source,
                                         "source_reuse_count": source_use_counts[extra_source],
                                         "reason": "span_multi_shot",
                                         "span_part": part_index})
        evidence = []
        if multi_shot and span_parts:
            evidence = [dict(item) for item in (span_parts[0].get("evidence_intervals") or [])]
        else:
            for interval in selected.get("evidence_intervals") or []:
                if isinstance(interval, dict):
                    evidence.append({**interval, "claim": claim})
        if not evidence:
            ev_start, ev_end, frame_ts = candidate_evidence_interval(selected)
            evidence = [{
                "start": ev_start, "end": ev_end,
                "frame_path": selected.get("frame_path"), "claim": claim,
                "evidence_source": "audited_frame_neighborhood",
                "frame_time": frame_ts,
            }]
        next_best_score = max((row["score"] for row in ranked
                               if row["shot_id"] != selected_id and row["eligible"] and _priority(row)[0]
                               and _priority(row)[:14] == _priority(eligible_good)[:14]), default=0)
        margin = selected_top["score"] - next_best_score
        segments.append({
            **{k: v for k, v in source_segment.items() if k not in {"video", "source_start", "duration", "in"}},
            "video": selected["video"], "source_start": selected["source_start"],
            "material_duration_us": selected.get("material_duration_us"),
            "duration": selected["duration"], "text": text, "claim_text": claim,
            "intent": primary_intent, "intents": intents,
            "visual_requirements": semantic_gate.inferred_claim_tags(claim),
            "evidence_tags": selected.get("evidence_tags") or selected.get("visual_tags"),
            "visual_tags": selected.get("visual_tags"),
            "visual_description": selected.get("visual_description") or selected.get("description"),
            "description": selected.get("description"),
            "action": selected.get("action"),
            "result": selected.get("result"),
            "object": selected.get("object"),
            "role": selected.get("role"), "evidence_strength": selected.get("evidence_strength"),
            "analysis_confidence": selected.get("analysis_confidence"),
            "has_subject": selected.get("has_subject"),
            "evidence_category": category,
            "readable_claims": selected.get("readable_claims") or [],
            "pointing_to_text": selected.get("pointing_to_text", selected.get("explicit_pointing", False)),
            "pointing_action": selected.get("pointing_action") or selected.get("gesture"),
            "text_pass": selected.get("text_pass"),
            "text_agreed": selected.get("text_agreed") or [],
            "pointed_agreed": selected.get("pointed_agreed") or [],
            "evidence_intervals": evidence, "action_complete": True,
            "scene_source_start": selected.get("source_start"),
            "scene_source_end": selected.get("source_end"),
            "head_waste": selected.get("head_waste", 0.0), "tail_waste": selected.get("tail_waste", 0.0),
            "temporary_shot_id": selected_id, "persist_to_library": False,
            "selection_mode": (f"auto_top1_degraded_{(degraded_fallback or {}).get('match_tier', 'none')}"
                               if degraded_fallback else "auto_top1_display_carry" if display_carry else "auto_top1_with_reuse_guard"),
            "display_carry": display_carry,
            "formal_rejected": formal_rejected,
            **({"scene_group_plan": {"scene": context_group["scene"]["id"],
                                      "indices": [p + 1 for p in context_group["positions"]],
                                      "continuation": context_shared}}
               if context_group else {}),
            "degraded_no_match": bool(degraded_fallback), "selection_score": selected_top["score"],
            "selection_margin": margin, "selection_margin_basis": "same_usable_quality_band",
            "selection_priority": list(_priority(eligible_good)),
            "selection_score_source": eligible_good.get("score_source"),
            "source_reuse_count": source_use_counts[selected_source],
            "claim_gate": eligible_good.get("claim_gate"),
            "packaging_claim": eligible_good.get("packaging_claim"),
            "cta_visual_evidence": {
                "ok": eligible_good.get("cta_visual_ok", True),
                "reason": eligible_good.get("cta_visual_reason", "NOT_CTA_OR_QUANTITY"),
            },
            "required_claims": [c.as_dict() for c in required_claim_objs],
            "source_end": round(_number(selected.get("source_end"),
                                        _number(selected.get("source_start"))
                                        + _number(selected.get("duration"))), 6),
            "audio_duration_us": int(audio_duration_us),
            "timing_certainty": timing_certainty,
            "video_speed": float(window_solution.speed),
            "window_solution": window_solution.to_dict(),
            "window_reason": str(eligible_good["window_reason"]),
            "visual_role": demo_actions.visual_role(selected),
            "time_sensitive": bool(time_sensitive),
            **({"speed_range_override": [1.0, EVIDENCE_FIT_SPEED_MAX],
                "evidence_fit_speedup": True}
               if (time_sensitive and not preview_mode
                   and float(window_solution.speed) > 1.0 + 1e-6) else {}),
            **({"absorb_group_share": True} if absorb_shared else {}),
            "multi_shot": bool(multi_shot),
            "span_parts": span_parts,
            "span_solution": (span_solution.to_dict() if span_solution is not None else None),
            "preview_unresolved": bool(preview_unresolved),
            "preview_reason": str(preview_reason),
        })
        selected_material_count += material_cost
        if degraded_fallback:
            degraded_matches.append({"index": index, "text": text, "claim_text": claim,
                                     "shot_id": selected_id, **degraded_fallback})
        if preview_unresolved:
            preview_unresolved_matches.append({
                "index": index, "text": text, "claim_text": claim,
                "shot_id": selected_id, "reason": str(preview_reason),
                "audio_duration_us": int(audio_duration_us),
                "timing_certainty": timing_certainty,
                "message": "预览稿：该句真实音频时长在单镜与多镜组合内均无解，已按语义最合适的"
                           "镜头出占位画面，未认证、不得用于正式交付。"})
        previous_source = selected_source
        previous_shot = selected
        if isinstance(selected, dict) and _look_key(selected):
            used_looks.add(_look_key(selected))
    preview_delivery = str(manifest.get("delivery_mode") or "").lower() in (
        "preview", "preview_only", "预览")
    if preview_delivery:
        gap_target = 3
        assigned_extra: dict[str, int] = {}

        def _keep_rank(seg: dict[str, Any]) -> int:
            text = str(seg.get("text") or "")
            claim = str(seg.get("claim_text") or text)
            claims = demo_actions.requirements_for(text, claim, category)
            intents = set(demo_actions.infer_intents(text, claim, category))
            direct = any(
                getattr(c, "evidence_required", False)
                and str(getattr(c, "evidence_status", "") or "") == "direct"
                for c in claims)
            physical = (any(getattr(c, "evidence_required", False) for c in claims)
                        or _contract(text, claim)["kind"] == "functional")
            cta = "cta" in intents or "quantity" in intents
            if direct:
                return 3
            if cta:
                return 2
            if physical:
                return 1
            return 0

        def _ready_shot(shot: dict[str, Any]) -> bool:
            if shot.get("status") != "ready_for_matching" or shot.get("action_complete") is not True:
                return False
            if demo_actions.is_empty_shot(shot):
                return False
            return bool(str(shot.get("shot_id") or "") and str(shot.get("video") or ""))

        def _fresh(shot: dict[str, Any], seg_contract: dict[str, Any]) -> tuple[int, int]:
            key = usage_ledger.shot_key(shot.get("video"), shot.get("source_start"))
            fresh = {usage_ledger.SAME_TASK: 0, usage_ledger.OTHER_TASK: 1}.get(ledger_usage.get(key), 2)
            spread = 0 if demo_actions.is_demo_contract(seg_contract) else -ledger_others.get(key, 0)
            return fresh, spread

        def _fit_window(shot: dict[str, Any], audio_us: int):
            _start, _end, frame_ts = candidate_evidence_interval(shot)
            end = _number(shot.get("source_end"), frame_ts)
            focused = {**shot, "evidence_intervals": [{
                "start": max(_number(shot.get("source_start")), frame_ts - 0.034),
                "end": min(end, frame_ts + 0.034), "frame_time": frame_ts}]}
            for probe, cover in ((focused, True), (shot, False)):
                window = candidate_window(
                    probe, audio_duration_us=audio_us, manifest=manifest,
                    time_sensitive=False, cover_evidence=cover)
                if window.ok:
                    window.detail["fill_evidence"] = (
                        dict(focused["evidence_intervals"][0]) if cover else None)
                    return window
            return None

        def _apply_fill(seg: dict[str, Any], shot: dict[str, Any], window: Any,
                        reason: str, message: str) -> None:
            nonlocal selected_material_count
            text = str(seg.get("text") or "")
            match_item = next((item for item in visual_missing_matches
                                if item.get("text") == text and item not in consumed_matches), None)
            if match_item is not None:
                consumed_matches.append(match_item)
            ev_start, ev_end, frame_ts = candidate_evidence_interval(shot)
            focused = (window.detail or {}).get("fill_evidence")
            if focused:
                ev_start, ev_end = round(focused["start"], 3), round(focused["end"], 3)
            selected_id = str(shot.get("shot_id") or "")
            selected_source = str(shot.get("video") or "")
            source_use_counts[selected_source] = source_use_counts.get(selected_source, 0) + 1
            used_shot_ids.add(selected_id)
            assigned_extra[selected_id] = assigned_extra.get(selected_id, 0) + 1
            if _look_key(shot):
                used_looks.add(_look_key(shot))
            seg.update({
                "video": shot.get("video"),
                "source_start": shot.get("source_start"),
                "source_end": shot.get("source_end"),
                "duration": shot.get("duration"),
                "material_duration_us": shot.get("material_duration_us"),
                "visual_missing": False,
                "selection_mode": "auto_top1_degraded_substitute",
                "degraded_no_match": True,
                "action_complete": True,
                "temporary_shot_id": selected_id,
                "evidence_tags": shot.get("evidence_tags") or shot.get("visual_tags"),
                "visual_tags": shot.get("visual_tags"),
                "visual_description": shot.get("visual_description") or shot.get("description"),
                "description": shot.get("description"),
                "evidence_intervals": [{
                    "start": ev_start, "end": ev_end,
                    "frame_path": shot.get("frame_path"),
                    "claim": seg.get("claim_text") or seg.get("text"),
                    "evidence_source": "audited_frame_neighborhood",
                    "frame_time": frame_ts,
                }],
                "scene_source_start": shot.get("source_start"),
                "scene_source_end": shot.get("source_end"),
                "video_speed": float(window.speed),
                "window_solution": window.to_dict(),
                "window_reason": str(window.reason or ""),
                "visual_role": demo_actions.visual_role(shot),
                "time_sensitive": False,
                "preview_unresolved": False,
                "substitute_reason": reason,
            })
            degraded_matches.append({
                "index": None if match_item is None else match_item.get("index"),
                "text": text,
                "claim_text": seg.get("claim_text"),
                "shot_id": selected_id,
                "reason": reason,
                "unmatched_fallback": True,
                "match_tier": "substitute",
                "fallback_reason": reason,
                "message": message,
            })
            selected_material_count += 1

        consumed_matches: list[dict[str, Any]] = []
        missing_positions = [pos for pos, seg in enumerate(segments) if seg.get("visual_missing")]
        overflow = max(0, len(missing_positions) - gap_target)
        if overflow:
            ranked = sorted(missing_positions, key=lambda pos: (_keep_rank(segments[pos]), -pos))
            for pos in ranked[:overflow]:
                seg = segments[pos]
                if not seg.get("visual_missing"):
                    continue
                audio_us = int(seg.get("audio_duration_us") or 0)
                seg_contract = _contract(str(seg.get("text") or ""),
                                         str(seg.get("claim_text") or seg.get("text") or ""))
                chosen: tuple[dict[str, Any], Any] | None = None
                seg_intents = list(seg_contract.get("intents") or [])
                carry_order = sorted(shots, reverse=True, key=lambda s: (
                    demo_actions.shot_fit(s, seg_contract),
                    int(bool(demo_actions.topic_segments(s, seg_contract))),
                    demo_actions.intent_role_score(s, seg_intents),
                    int(not (avoid_similar and _look_key(s) in used_looks)), _fresh(s, seg_contract)))
                for shot in carry_order:
                    if not _ready_shot(shot) or not demo_actions.shot_fit(shot, seg_contract):
                        continue
                    shot_id = str(shot.get("shot_id") or "")
                    source_video = str(shot.get("video") or "")
                    if shot_id in used_shot_ids or source_use_counts.get(source_video, 0) >= 1:
                        continue
                    shot = focus_on_topic(shot, seg_contract)
                    window = _fit_window(shot, audio_us)
                    if window is None:
                        continue
                    chosen = (shot, window)
                    break
                if chosen is None:
                    continue
                _apply_fill(
                    seg, chosen[0], chosen[1], "UNUSED_READY_CARRY",
                    "超过留空上限的低优先留空，用尚未进成片的就绪镜承接，不当成卖点直证")

        for seg in segments:
            if not seg.get("visual_missing"):
                continue
            text = str(seg.get("text") or "")
            audio_us = int(seg.get("audio_duration_us") or 0)
            seg_contract = _contract(text, str(seg.get("claim_text") or text))
            seg_functional = seg_contract["kind"] == "functional"
            best_related: tuple[tuple, dict[str, Any], Any] | None = None
            best_display: tuple[tuple, dict[str, Any], Any] | None = None
            best_related_reuse: tuple[tuple, dict[str, Any], Any] | None = None
            best_display_reuse: tuple[tuple, dict[str, Any], Any] | None = None
            for shot in shots:
                if not _ready_shot(shot):
                    continue
                window = _fit_window(shot, audio_us)
                if window is None:
                    continue
                shot_id = str(shot.get("shot_id") or "")
                source_video = str(shot.get("video") or "")
                score, matched = _candidate_score(text, shot)
                fit = demo_actions.shot_fit(shot, seg_contract)
                if seg_functional:
                    matched = (matched or ["topic"]) if fit else []
                used_exact = shot_id in used_shot_ids
                source_free = source_use_counts.get(source_video, 0) < 1
                extra = assigned_extra.get(shot_id, 0)
                fresh = _fresh(shot, seg_contract)
                novel = int(not (avoid_similar and _look_key(shot) in used_looks))
                if matched:
                    related_reuse_key = (fit, fresh, score, -extra, shot_id)
                    if best_related_reuse is None or related_reuse_key > best_related_reuse[0]:
                        best_related_reuse = (related_reuse_key, shot, window)
                elif demo_actions.visual_role(shot) == "product_display" and not seg_functional:
                    display_reuse_key = (fresh, -extra, score, shot_id)
                    if best_display_reuse is None or display_reuse_key > best_display_reuse[0]:
                        best_display_reuse = (display_reuse_key, shot, window)
                if used_exact:
                    continue
                if matched:
                    related_key = (fit, novel, fresh, score, 1 if source_free else 0, shot_id)
                    if best_related is None or related_key > best_related[0]:
                        best_related = (related_key, shot, window)
                if (demo_actions.visual_role(shot) == "product_display" and source_free
                        and not seg_functional):
                    display_key = (novel, fresh, score, shot_id)
                    if best_display is None or display_key > best_display[0]:
                        best_display = (display_key, shot, window)
            if best_related is not None:
                _apply_fill(
                    seg, best_related[1], best_related[2], "BLACK_FILL_RELATED",
                    "黑屏改用和这句文案图文最贴的就绪镜，不当成卖点直证")
            elif best_display is not None:
                _apply_fill(
                    seg, best_display[1], best_display[2], "BLACK_FILL_DISPLAY",
                    "黑屏没有相似关联，改用尚未用过的产品展示镜头，不当成卖点直证")
            elif best_related_reuse is not None:
                _apply_fill(
                    seg, best_related_reuse[1], best_related_reuse[2], "BLACK_FILL_REUSE",
                    "就绪源已经用完，用最贴这句的镜头再切一次，不当成卖点直证")
            elif best_display_reuse is not None:
                _apply_fill(
                    seg, best_display_reuse[1], best_display_reuse[2], "BLACK_FILL_DISPLAY_REUSE",
                    "没有相似关联且就绪源已用完，用产品展示镜头再切一次，不当成卖点直证")

        visual_missing_matches = [
            item for item in visual_missing_matches if item not in consumed_matches
        ]
    gate_coverage = demo_actions.gate_coverage(shots)
    shots_by_id = {str(s.get("shot_id") or ""): s for s in shots if isinstance(s, dict)}
    for seg in segments:
        seg_text = str(seg.get("text") or "")
        annotate_sentence_fit(seg, _contract(seg_text, str(seg.get("claim_text") or seg_text)),
                              shots_by_id.get(str(seg.get("temporary_shot_id") or "")))
    output_manifest = dict(manifest)
    output_manifest["segments"] = segments
    output_manifest["temporary_material_analysis"] = True
    output_manifest["temporary_shot_ids"] = [s.get("temporary_shot_id") for s in segments]
    output_manifest["max_source_reuse"] = max_source_reuse
    output_manifest["avoid_adjacent_source_repeat"] = avoid_adjacent_source_repeat
    output_manifest["claim_gate_coverage"] = gate_coverage
    output_manifest["visual_matching_governance"] = {
        "intent_classifier": "demo_actions.intent_v1",
        "intent_role_tiebreak_only": True,
        "related_product_closeup_degraded": True,
        "material_understanding_cache": "engine.probe_cache_v1",
        "direct_candidate_reservations": {
            str(key): sorted(value) for key, value in direct_reservations.items()
        },
        "degraded_never_steals_direct": True,
        "cta_quantity_gate": "multi_pack_or_visible_quantity_required",
        "max_final_materials": max_final_materials,
        "selected_material_count": selected_material_count,
        "intentional_gap_count": sum(1 for item in segments if item.get("visual_missing")),
        "intentional_gap_target": 3,
        "gap_count_over_target_requires_audit": sum(
            1 for item in segments if item.get("visual_missing")
        ) > 3,
    }
    output_manifest["preview_unresolved"] = preview_unresolved_matches
    output_manifest["visual_missing_matches"] = visual_missing_matches
    output_manifest["contract_issues"] = contract_issues
    result = {"version": _skill_version(), "ok": not pending and bool(segments),
              "selection_policy": "auto_top1_no_human_gate_with_reuse_guard",
              "duplicate_policy": {"exact_shot_max_reuse": 1,
                                    "source_video_max_reuse": max_source_reuse,
                                    "avoid_adjacent_source_repeat": avoid_adjacent_source_repeat},
              "recommendations": recommendations, "segments": segments,
              "pending_items": pending, "accepted_shots": [s.get("temporary_shot_id") for s in segments],
              "reuse_counts": source_use_counts, "reuse_events": reuse_events,
              "degraded_matches": degraded_matches,
              "degraded_count": len(degraded_matches),
              "degraded_fallback_count": sum(
                  1 for item in degraded_matches if item.get("unmatched_fallback")),
              "material_gaps": material_gaps,
              "material_gap_count": len(material_gaps),
              "material_gap_claims": sorted({g["claim_id"] for g in material_gaps if g.get("claim_id")}),
              "contract_issues": contract_issues,
              "contract_issue_count": len(contract_issues),
              "preview_unresolved": preview_unresolved_matches,
              "preview_unresolved_count": len(preview_unresolved_matches),
              "visual_missing_matches": visual_missing_matches,
              "visual_missing_count": len(visual_missing_matches),
              "claim_gate_coverage": gate_coverage,
              "claim_gate_policy": {
                  "gate": "DEMO_ACTIONS_V0.2",
                  "direct_evidence_requires_strength": "A",
                  "forbid_fallback_roles": ["context", "CTA", "visual_metaphor"],
                  "forbid_generic_product_display_fallback": True,
                  "related_product_closeup_degraded": True,
                  "related_product_closeup_reason": "PRODUCT_SELLING_POINT_CLOSEUP_DEGRADED",
                  "related_product_closeup_requires_claim_overlap": True,
                  "forbid_empty_shot": True,
                  "repeat_rule": "same_setup_id AND same_action_phase",
              },
              "library_write": [], "manifest": output_manifest}
    return result
