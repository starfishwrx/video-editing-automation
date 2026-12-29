"""Prepare chronological preview frames and check narration/picture timing."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile
import unicodedata

from PIL import Image, ImageDraw, ImageFont

_US = 1_000_000
_TOLERANCE = .25
_MAX_FRAMES = 240
_FPS = 30
_PER_SHEET = 20


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("INVALID_" + label)
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("INVALID_" + label)
    return result


def _interval(row, label):
    start = _number(row.get("start_us"), label + "_START") / _US
    duration = _number(row.get("duration_us"), label + "_DURATION") / _US
    if duration <= 0:
        raise ValueError("INVALID_" + label + "_DURATION")
    return start, start + duration


def _probe(path, ffprobe):
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=45,
    )
    data = json.loads(proc.stdout)
    video = next((r for r in data.get("streams", []) if r.get("codec_type") == "video"), None)
    audio = next((r for r in data.get("streams", []) if r.get("codec_type") == "audio"), None)
    if not video:
        raise ValueError("PREVIEW_VIDEO_MISSING")

    def duration(stream):
        raw = stream.get("duration") if stream else None
        if not raw or raw == "N/A":
            raw = (data.get("format") or {}).get("duration")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError("PREVIEW_DURATION_UNKNOWN") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("PREVIEW_DURATION_UNKNOWN")
        return value

    audio_s = None
    if audio:
        raw_audio = audio.get("duration")
        if raw_audio and raw_audio != "N/A":
            audio_s = float(raw_audio)
            if not math.isfinite(audio_s) or audio_s <= 0:
                audio_s = None
    return {"video_s": duration(video), "audio_s": audio_s, "audio_present": bool(audio)}


def _issue(code, message, *, kind="repair", start_s=None, end_s=None):
    return {"code": code, "kind": kind, "message": message,
            "start_s": round(start_s, 3) if start_s is not None else None,
            "end_s": round(end_s, 3) if end_s is not None else None}


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _same_file(a, b):
    if not a or not b:
        return False
    left, right = Path(str(a)), Path(str(b))
    if str(left.resolve()).casefold() == str(right.resolve()).casefold():
        return True
    if not left.is_file() or not right.is_file() or left.stat().st_size != right.stat().st_size:
        return False
    return _hash_file(left) == _hash_file(right)


def _binding(plan):
    raw = (plan.get("provenance") or {}).get("narration_timing")
    if not raw:
        return None
    path = Path(str(raw))
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _text_key(text):
    return "".join(ch.casefold() for ch in str(text or "")
                   if not ch.isspace() and unicodedata.category(ch)[0] not in {"P", "Z"})


def _covered(start, end, cuts):
    clipped = []
    for cut in cuts:
        a, b = max(start, cut["start_s"]), min(end, cut["end_s"])
        if b > a:
            clipped.append((a, b, cut["index"]))
    clipped.sort()
    cursor, covered, worst = start, 0.0, 0.0
    for a, b, _ in clipped:
        if a > cursor:
            worst = max(worst, a - cursor)
        if b > cursor:
            covered += b - max(a, cursor)
            cursor = b
    worst = max(worst, end - cursor)
    return covered, sorted({r[2] for r in clipped}), worst


def check_timing(plan, probe, render_receipt=None):
    """Check an EDL against the preview and available narration binding."""
    issues, cuts, cues = [], [], []
    for index, shot in enumerate(plan.get("shots") or [], 1):
        a, b = _interval(shot, "SHOT")
        cuts.append({"index": index, "start_s": a, "end_s": b})
    cuts.sort(key=lambda r: (r["start_s"], r["index"]))
    if not cuts:
        issues.append(_issue("SHOT_TIMING_MISSING", "缺少镜头时间线", kind="uncertain"))
    for index, row in enumerate(plan.get("subtitles") or [], 1):
        a, b = _interval(row, "CUE")
        cues.append({"index": index, "text": str(row.get("text") or ""), "start_s": a, "end_s": b})
    if not cues:
        issues.append(_issue("NARRATION_CUES_MISSING", "缺少逐句口播时间", kind="uncertain"))

    video_s = _number(probe.get("video_s"), "VIDEO_DURATION")
    audio_s = (_number(probe["audio_s"], "AUDIO_DURATION")
               if probe.get("audio_s") is not None else None)
    if audio_s is None:
        if probe.get("audio_present"):
            issues.append(_issue("PREVIEW_AUDIO_DURATION_UNKNOWN", "预览音频时长无法确认", kind="uncertain"))
        else:
            issues.append(_issue("PREVIEW_AUDIO_MISSING", "预览没有音频轨道"))
    elif abs(video_s - audio_s) > _TOLERANCE + 1e-6:
        issues.append(_issue("PREVIEW_STREAM_LENGTH_MISMATCH", "预览音视频长度差异超过 0.25 秒",
                             start_s=min(video_s, audio_s), end_s=max(video_s, audio_s)))

    binding = _binding(plan)
    rows = binding.get("rows") if binding else None
    voice = plan.get("voice") or {}
    voice_start = _number(voice.get("start_us", 0), "VOICE_START") / _US
    voice_verified = False
    if not isinstance(rows, list) or len(rows) != len(cues) or not cues:
        issues.append(_issue("NARRATION_BINDING_MISSING", "缺少可核对的逐句配音时间", kind="uncertain"))
        rows = []
    else:
        for cue, row in zip(cues, rows):
            if not isinstance(row, dict):
                issues.append(_issue("NARRATION_BINDING_INVALID", "逐句配音时间不可用", kind="uncertain"))
                rows = []
                break
            if _text_key(row.get("text")) != _text_key(cue["text"]):
                issues.append(_issue("NARRATION_TEXT_MISMATCH", "口播时间记录与该句文案不一致",
                                     kind="uncertain", start_s=cue["start_s"], end_s=cue["end_s"]))
            a = voice_start + _number(row.get("start_us"), "NARRATION_START") / _US
            b = voice_start + _number(row.get("end_us"), "NARRATION_END") / _US
            if b <= a:
                issues.append(_issue("NARRATION_BINDING_INVALID", "逐句配音时间不可用", kind="uncertain"))
                rows = []
                break
            if abs(a - cue["start_s"]) > _TOLERANCE or abs(b - cue["end_s"]) > _TOLERANCE:
                issues.append(_issue("VOICE_CUE_MISMATCH", "口播与对应字幕时间偏差超过 0.25 秒",
                                     start_s=a, end_s=b))
            cue["start_s"], cue["end_s"] = a, b

    if not isinstance(render_receipt, dict):
        issues.append(_issue("VOICE_RENDER_UNVERIFIED", "缺少预览的音轨放置记录", kind="uncertain"))
    else:
        matches = [r for r in render_receipt.get("audio_segments") or []
                   if isinstance(r, dict) and _same_file(voice.get("file"), r.get("source"))]
        if len(matches) != 1:
            issues.append(_issue("VOICE_RENDER_UNVERIFIED", "不能确认预览使用的配音轨道", kind="uncertain"))
        else:
            actual = matches[0]
            a = _number(actual.get("target_start_us"), "RENDER_VOICE_START") / _US
            length = _number(actual.get("target_duration_us"), "RENDER_VOICE_DURATION") / _US
            expected = _number(voice.get("duration_us"), "VOICE_DURATION") / _US
            source_start = _number(actual.get("source_start_us", 0), "RENDER_SOURCE_START") / _US
            source_length = _number(actual.get("source_duration_us", 0), "RENDER_SOURCE_DURATION") / _US
            if (abs(a - voice_start) > _TOLERANCE + 1e-6
                    or abs(length - expected) > _TOLERANCE + 1e-6
                    or source_start > _TOLERANCE + 1e-6
                    or abs(source_length - expected) > _TOLERANCE + 1e-6):
                issues.append(_issue("VOICE_PLACEMENT_MISMATCH", "预览配音与计划时间偏差超过 0.25 秒",
                                     start_s=a, end_s=a + length))
            else:
                voice_verified = bool(rows) and not any(
                    issue["code"] in {"NARRATION_TEXT_MISMATCH", "NARRATION_BINDING_INVALID",
                                      "VOICE_CUE_MISMATCH"} for issue in issues)

    for cue in cues:
        covered, shot_indices, gap = _covered(cue["start_s"], cue["end_s"], cuts)
        cue["covered_s"] = round(covered, 3)
        cue["shot_indices"] = shot_indices
        if cuts and gap > _TOLERANCE + 1e-6:
            issues.append(_issue("NARRATION_PICTURE_GAP", f"第 {cue['index']} 句对应画面有明显空档",
                                 start_s=cue["start_s"], end_s=cue["end_s"]))
        if cue["end_s"] > video_s + _TOLERANCE:
            issues.append(_issue("NARRATION_OUTLASTS_VIDEO", f"第 {cue['index']} 句口播超过画面结尾",
                                 start_s=video_s, end_s=cue["end_s"]))
        cue["start_s"], cue["end_s"] = round(cue["start_s"], 3), round(cue["end_s"], 3)

    for cut in cuts:
        cut["start_s"], cut["end_s"] = round(cut["start_s"], 3), round(cut["end_s"], 3)
    status = ("FAIL" if any(r["kind"] == "repair" for r in issues)
              else "UNCERTIFIED" if issues else "PASS")
    return {"status": status, "issues": issues, "video_s": video_s, "audio_s": audio_s,
            "voice_verified": voice_verified, "sentences": cues, "cuts": cuts,
            "tolerance_s": _TOLERANCE}


def _select_evenly(values, count):
    if count <= 0:
        return []
    if count >= len(values):
        return values
    if count == 1:
        return [values[len(values) // 2]]
    return [values[round(i * (len(values) - 1) / (count - 1))] for i in range(count)]


def _sample_plan(duration, cuts, focus=None):
    if focus is None:
        start, end, step = 0.0, duration, .5
    else:
        if len(focus) != 2:
            raise ValueError("FOCUS_INVALID")
        start, end = _number(focus[0], "FOCUS_START"), _number(focus[1], "FOCUS_END")
        if not start < end <= duration + .05:
            raise ValueError("FOCUS_INVALID")
        end, step = min(end, duration), 1 / 6
    # Stay one frame inside the probed duration so a fractional end timestamp
    # cannot request a frame beyond what the fps filter actually emits.
    last = max(0, math.floor((duration - 1 / _FPS) * _FPS + 1e-6))

    def frame(seconds):
        return max(0, min(last, round(seconds * _FPS)))

    required = {frame(start), frame(max(start, end - 1 / _FPS))}
    for cut in cuts:
        a, b = cut["start_s"], cut["end_s"]
        if start < a < end:
            required.update((frame(a - 1 / _FPS), frame(a + 1 / _FPS)))
        lo, hi = max(start, a), min(end, b)
        if lo < hi:
            required.add(frame((lo + hi) / 2))
    regular = set()
    position = start
    while position < end:
        regular.add(frame(position))
        position += step
    must = sorted(required)
    optional = sorted(regular - required)
    limited = len(must) > _MAX_FRAMES
    density_limited = len(must) + len(optional) > _MAX_FRAMES
    if limited:
        return _select_evenly(must, _MAX_FRAMES), True, True
    selected = must + _select_evenly(optional, _MAX_FRAMES - len(must))
    return sorted(selected), False, density_limited


def _sample_indices(duration, cuts, focus=None):
    indices, limited, _ = _sample_plan(duration, cuts, focus)
    return indices, limited


def _sheets(video, output, indices, ffmpeg):
    output.mkdir(parents=True, exist_ok=False)
    filters = "+".join(f"eq(n\\,{index})" for index in indices)
    with tempfile.TemporaryDirectory(prefix="frames_", dir=output) as directory:
        frames = Path(directory)
        command = [ffmpeg, "-hide_banner", "-v", "error", "-i", str(video),
                   "-vf", f"fps={_FPS},select={filters},scale=240:-2", "-fps_mode", "vfr",
                   "-q:v", "3", str(frames / "%04d.jpg")]
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        files = sorted(frames.glob("*.jpg"))
        if len(files) != len(indices):
            raise ValueError(f"PREVIEW_FRAME_COUNT_MISMATCH:{len(files)}/{len(indices)}")
        font_path = Path("C:/Windows/Fonts/arial.ttf")
        font = ImageFont.truetype(str(font_path), 16) if font_path.is_file() else ImageFont.load_default()
        sheets = []
        for offset in range(0, len(files), _PER_SHEET):
            group = files[offset:offset + _PER_SHEET]
            with Image.open(group[0]) as first:
                width, height = first.size
            sheet = Image.new("RGB", (4 * width, math.ceil(len(group) / 4) * (height + 24)), "#202020")
            draw = ImageDraw.Draw(sheet)
            for i, frame_path in enumerate(group):
                x, y = (i % 4) * width, (i // 4) * (height + 24)
                with Image.open(frame_path) as image:
                    sheet.paste(image, (x, y + 24))
                draw.text((x + 5, y + 3), f"{indices[offset + i] / _FPS:.2f}s", fill="white", font=font)
            target = output / f"review_{offset // _PER_SHEET + 1:02d}.jpg"
            sheet.save(target, quality=88, optimize=True)
            sheets.append(str(target.resolve()))
        return sheets


def prepare_review(preview, plan, output_dir, *, render_receipt=None, focus=None,
                   ffmpeg="ffmpeg", ffprobe="ffprobe"):
    """Accept a catalog EDL dict or JSON path and return image paths and seconds."""
    preview = Path(preview).resolve(strict=True)
    if not preview.is_file():
        raise ValueError("PREVIEW_FILE_REQUIRED")
    if not isinstance(plan, dict):
        plan = json.loads(Path(plan).read_text(encoding="utf-8-sig"))
    if not isinstance(plan, dict):
        raise ValueError("REVIEW_PLAN_OBJECT_REQUIRED")
    probe = _probe(preview, ffprobe)
    timing = check_timing(plan, probe, render_receipt)
    indices, limited, density_limited = _sample_plan(probe["video_s"], timing["cuts"], focus)
    sheets = _sheets(preview, Path(output_dir).resolve(), indices, ffmpeg)
    return {"sheets": sheets, "sentences": timing.pop("sentences"), "cuts": timing.pop("cuts"),
            "timing": timing,
            "sampling": {"times_s": [round(i / _FPS, 3) for i in indices],
                         "focus": list(focus) if focus is not None else None, "limited": limited,
                         "density_limited": density_limited,
                         "note": "实际预览的采样帧。动作完整性需要结合连续帧，必要时局部复看。"}}
