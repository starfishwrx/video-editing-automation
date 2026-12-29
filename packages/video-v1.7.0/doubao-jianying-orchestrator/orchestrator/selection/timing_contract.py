from __future__ import annotations

import math
import re
import subprocess
import threading
from typing import Any, Callable, Optional

US = 1_000_000

AUDIO_PIPELINE_VERSION = "1"

FALLBACK_CHARS_PER_SECOND = 5.0

DEFAULT_FPS = 30.0

def frame_us(fps: float = DEFAULT_FPS) -> int:
    try:
        value = float(fps)
    except (TypeError, ValueError):
        value = DEFAULT_FPS
    if value <= 0:
        value = DEFAULT_FPS
    return int(round(US / value))


PROBE_CONFIDENCE_HIGH = "HIGH"
PROBE_CONFIDENCE_LOW = "LOW"


_MEDIAINFO_LOCK = threading.Lock()


def probe_material_duration_us(path: Any, *, ffprobe: str | None = None,
                               ffmpeg: str | None = None,
                               on_confirmed: Callable[[dict], None] | None = None) -> dict:
    target = str(path)

    def result(duration_us: int, source: str, confidence: str) -> dict:
        return {"duration_us": int(duration_us), "source": source,
                "confidence": confidence}

    mediainfo_us = 0
    try:
        import pymediainfo
        with _MEDIAINFO_LOCK:
            info = pymediainfo.MediaInfo.parse(
                target, mediainfo_options={"File_TestContinuousFileNames": "0"})
        if info and info.video_tracks:
            ms = info.video_tracks[0].duration
            if ms and isinstance(ms, (int, float)) and math.isfinite(float(ms)) and float(ms) > 0:
                mediainfo_us = int(float(ms) * 1e3)
    except Exception:
        pass

    if ffprobe:
        try:
            out = subprocess.run(
                [str(ffprobe), "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=duration", "-of",
                 "default=noprint_wrappers=1:nokey=1", target],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, check=True)
            seconds = float(out.stdout.strip() or 0.0)
            if math.isfinite(seconds) and seconds > 0:
                stream_us = int(seconds * US)
                if mediainfo_us and mediainfo_us < stream_us:
                    bound = result(mediainfo_us, "pymediainfo_video_track", PROBE_CONFIDENCE_HIGH)
                else:
                    bound = result(stream_us, "ffprobe_video_stream", PROBE_CONFIDENCE_HIGH)
                if mediainfo_us and on_confirmed is not None:
                    on_confirmed(bound)
                return bound
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            out = subprocess.run(
                [str(ffprobe), "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "packet=pts_time", "-of",
                 "csv=p=0", target],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60, check=True)
            pts_lines = [ln for ln in (out.stdout or "").splitlines()
                         if ln.strip() and ln.strip() != "N/A"]
            if pts_lines:
                last_pts = float(pts_lines[-1].strip())
                if math.isfinite(last_pts) and last_pts > 0:
                    pts_us = int(last_pts * US)
                    if mediainfo_us and mediainfo_us < pts_us:
                        return result(mediainfo_us, "pymediainfo_video_track", PROBE_CONFIDENCE_LOW)
                    return result(pts_us, "last_video_pts",
                                  PROBE_CONFIDENCE_LOW)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            out = subprocess.run(
                [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", target],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, check=True)
            seconds = float(out.stdout.strip() or 0.0)
            if math.isfinite(seconds) and seconds > 0:
                return result(max(0, int(seconds * US) - frame_us()),
                              "container_duration", PROBE_CONFIDENCE_LOW)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    if mediainfo_us:
        return result(mediainfo_us, "pymediainfo_video_track",
                      PROBE_CONFIDENCE_LOW if ffprobe else PROBE_CONFIDENCE_HIGH)

    command = str(ffmpeg or "ffmpeg")
    try:
        proc = subprocess.run([command, "-hide_banner", "-i", target],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
                          proc.stderr or "")
        if match:
            hours, minutes, seconds = match.groups()
            total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            if total > 0:
                return result(max(0, int(total * US) - frame_us()),
                              "ffmpeg_container", PROBE_CONFIDENCE_LOW)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return result(0, "probe_failed", PROBE_CONFIDENCE_LOW)


TIMING_CERTAINTY_AUDIO = "audio"
TIMING_CERTAINTY_ESTIMATED = "estimated"
TIMING_CERTAINTY_SEGMENT = "segment"

_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n\r]+")


def _spoken_clauses(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    stack: list[str] = []
    pairs = {"（": "）", "(": ")", "【": "】", "[": "]", "“": "”", "‘": "’", "《": "》"}
    for i, char in enumerate(text):
        if char in pairs:
            stack.append(pairs[char])
        elif stack and char == stack[-1]:
            stack.pop()
        elif char in "，,：:" and not stack:
            if char in ",:" and i and i + 1 < len(text) and text[i-1].isdigit() and text[i+1].isdigit():
                continue
            part = text[start:i + 1]
            if part.strip():
                parts.append(part)
            start = i + 1
    if text[start:].strip():
        parts.append(text[start:])
    if not parts:
        return [text] if text.strip() else []
    out: list[str] = []
    pending = ""
    for part in parts:
        pending += part
        body = re.sub(r"[\s，,：:]+$", "", pending)
        if len(re.sub(r"\s+", "", body)) <= 3 or body.endswith(("的", "着", "在", "如果", "因为", "虽然")):
            continue
        out.append(pending)
        pending = ""
    if pending.strip():
        if out:
            out[-1] += pending
        else:
            out.append(pending)
    return out


def _split_oversized_sentence(text: str) -> list[str]:
    from ..audio.subtitle_units import MAX_SUBTITLE_CHARS, text_units

    def units(value: str) -> int:
        return text_units(re.sub(r"\s+", "", value))

    if units(text) <= MAX_SUBTITLE_CHARS:
        return [text]
    parts, start = [], 0
    for match in re.finditer(r"[，,：:]\s*", text):
        i = match.start()
        if (text[i] in ",:" and i > 0 and i + 1 < len(text)
                and text[i - 1].isdigit() and text[i + 1].isdigit()):
            continue
        part = text[start:match.end()]
        if part.strip():
            parts.append(part)
        start = match.end()
    tail = text[start:]
    if tail.strip():
        parts.append(tail)
    if len(parts) < 2:
        return [text]
    out, current = [], ""
    for part in parts:
        combined = current + part
        if current and units(combined) > MAX_SUBTITLE_CHARS:
            out.append(current)
            current = part
        else:
            current = combined
    if current:
        out.append(current)
    return out


def sentence_groups(manifest: Any) -> tuple[list[dict[str, Any]], list[list[int]]]:
    m = manifest if isinstance(manifest, dict) else {}
    if m.get("segments"):
        segments = [dict(s) for s in m.get("segments", [])
                    if isinstance(s, dict)
                    and str(s.get("text", s.get("caption", ""))).strip()]
        return segments, [[i] for i in range(1, len(segments) + 1)]
    text = str(m.get("full_script") or m.get("script") or "")
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(text) if part.strip()]
    rows, groups = [], []
    for part in parts:
        pieces = [piece for clause in _spoken_clauses(part)
                   for piece in _split_oversized_sentence(clause)]
        indices = list(range(len(rows) + 1, len(rows) + len(pieces) + 1))
        rows.extend({"text": piece} for piece in pieces)
        groups.append(indices)
    return rows, groups


def split_sentences(manifest: Any) -> list[dict[str, Any]]:
    return sentence_groups(manifest)[0]


def sentence_key(item: Any, index: int) -> str:
    if isinstance(item, dict):
        declared = str(item.get("key") or "").strip()
        if declared:
            return declared
    return f"s{int(index)}"


def sentence_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text", item.get("caption", "")) or "").strip()
    return str(item or "").strip()


def estimated_duration_us(text: str,
                          chars_per_second: float = FALLBACK_CHARS_PER_SECOND) -> int:
    chars = len(re.sub(r"\s+", "", str(text or "")))
    if not chars:
        return 0
    cps = float(chars_per_second) or FALLBACK_CHARS_PER_SECOND
    return int(round(chars / cps * US))


def narration_timing(items: Any, *, ffprobe: Optional[Callable[[str], Any]] = None,
                     manifest: Any = None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for i, it in enumerate(items or [], 1):
        key = sentence_key(it, i)
        text = sentence_text(it)
        path = ""
        if isinstance(it, dict):
            path = str(it.get("tts_path") or it.get("audio") or "").strip()
        duration_us = 0
        certainty = TIMING_CERTAINTY_ESTIMATED
        error = ""
        if path and ffprobe is not None:
            try:
                result = ffprobe(path)
                raw = result.get("duration") if isinstance(result, dict) else result
                if raw is not None and float(raw) > 0:
                    duration_us = int(round(float(raw) * US))
                    certainty = TIMING_CERTAINTY_AUDIO
                else:
                    error = "ffprobe 未返回正时长"
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
        elif not path:
            error = "该句没有音频路径"
        if not duration_us:
            declared = it.get("audio_duration_us") if isinstance(it, dict) else None
            if declared is not None and int(declared) > 0:
                duration_us = int(declared)
                certainty = str(it.get("timing_certainty") or TIMING_CERTAINTY_SEGMENT)
            else:
                duration_us = estimated_duration_us(text)
                certainty = TIMING_CERTAINTY_ESTIMATED
        rows.append({
            "key": key, "index": i, "text": text, "tts_path": path,
            "audio_duration_us": int(duration_us),
            "timing_certainty": certainty,
            "estimated": certainty != TIMING_CERTAINTY_AUDIO,
            "probe_error": error,
        })
    by_key = {row["key"]: row for row in rows}
    return {
        "version": AUDIO_PIPELINE_VERSION,
        "fps": DEFAULT_FPS,
        "rows": rows,
        "by_key": by_key,
        "estimated_count": sum(1 for r in rows if r["estimated"]),
        "audio_count": sum(1 for r in rows if r["timing_certainty"] == TIMING_CERTAINTY_AUDIO),
        "chars_per_second_fallback": FALLBACK_CHARS_PER_SECOND,
        "note": ("时长真值来自最终音频 ffprobe；timing_certainty=estimated 的句子是"
                 "TTS 不可用时的显式降级，必须随段落带进成片报告。"),
    }
