from __future__ import annotations

import json
import re
import subprocess
from ..paths import SKILL_ROOT
from pathlib import Path
from typing import Any, Callable, Iterable

from . import timing_contract
from ..media.video_decode import run_ffmpeg_decode
from ..media import frames


_VERSION_FILE = SKILL_ROOT / "VERSION"


def _flatten(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,，、;；|\n\r]+", value) if part.strip()]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray, dict)):
        out: list[str] = []
        for item in value:
            out.extend(_flatten(item))
        return out
    return [str(value).strip()] if str(value).strip() else []


def normalize_tags(value: Any) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in _flatten(value):
        tag = re.sub(r"\s+", "", raw).strip()
        if tag and tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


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
            tags = normalize_tags(prior.get("visual_tags") or prior.get("frame_tags"))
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
