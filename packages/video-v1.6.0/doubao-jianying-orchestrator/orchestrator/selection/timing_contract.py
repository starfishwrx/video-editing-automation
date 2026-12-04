from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
import math
import re
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional
from ..policy import playback, presentation

US = 1_000_000

AUDIO_PIPELINE_VERSION = "1"

FALLBACK_CHARS_PER_SECOND = 5.0

DEFAULT_FPS = 30.0
DEFAULT_TAIL_PAD_US = 120_000
DEFAULT_HEAD_GUARD_US = 300_000
DEFAULT_TAIL_GUARD_US = 200_000

SPEED_RANGE_BY_ROLE: dict[str, tuple[float, float]] = {
    "direct_evidence": (1.0, 1.0),
    "usage_demo": (0.92, 1.15),
    "product_display": (0.85, 1.20),
    "context": (0.85, 1.20),
    "CTA": (0.85, 1.20),
    "visual_metaphor": (0.92, 1.15),
}
DEFAULT_SPEED_RANGE: tuple[float, float] = (1.0, 1.0)

SPEED_GRID_STEP = 0.01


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


def speed_range_for_role(role: Any, *, time_sensitive: bool = False) -> tuple[float, float]:
    if time_sensitive:
        return (1.0, 1.0)
    return SPEED_RANGE_BY_ROLE.get(str(role or "").strip(), DEFAULT_SPEED_RANGE)


def us_of(seconds: Any, default_us: int) -> int:
    if seconds is None or seconds == "":
        return int(default_us)
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return int(default_us)
    if value < 0:
        return int(default_us)
    return int(round(value * US))


def frame_speed(speed: Any, lo: Any = None, hi: Any = None, *,
                fps: float = DEFAULT_FPS) -> float:
    try:
        value = float(speed)
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value) or value <= 0:
        value = 1.0
    step = 1.0 / frame_us(fps)
    snapped = round(max(1, int(round(value / step))) * step, 9)

    if lo is None or hi is None:
        return snapped
    try:
        low, high = float(lo), float(hi)
    except (TypeError, ValueError):
        return snapped
    if not (math.isfinite(low) and math.isfinite(high)):
        return snapped
    if high < low:
        low, high = high, low
    if snapped < low:
        n = math.ceil(low / step)
        return round(n * step, 9) if n * step <= high + 1e-12 else snapped
    if snapped > high:
        n = math.floor(high / step)
        return round(n * step, 9) if n * step >= low - 1e-12 else snapped
    return snapped


@dataclass(frozen=True)
class WindowRequest:
    source_in_us: int
    source_out_us: int
    audio_duration_us: int
    tail_pad_us: int = DEFAULT_TAIL_PAD_US
    head_guard_us: int = DEFAULT_HEAD_GUARD_US
    tail_guard_us: int = DEFAULT_TAIL_GUARD_US
    transition_in_handle_us: int = 0
    transition_out_handle_us: int = 0
    evidence_start_us: Optional[int] = None
    evidence_end_us: Optional[int] = None
    speed_min: float = 1.0
    speed_max: float = 1.0
    preferred_start_us: Optional[int] = None
    video_duration_us: Optional[int] = None
    fps: float = DEFAULT_FPS
    preferred_speed: float = 1.0
    exact_source_timing: bool = False
    allow_experiment_phase_speedup: bool = False

    @property
    def timeline_us(self) -> int:
        return max(0, int(self.audio_duration_us)) + max(0, int(self.tail_pad_us))

    @property
    def lo_bound_us(self) -> int:
        return (int(self.source_in_us) + max(0, int(self.head_guard_us))
                + max(0, int(self.transition_in_handle_us)))

    @property
    def hi_bound_us(self) -> int:
        source_out = int(self.source_out_us)
        if self.video_duration_us is not None and int(self.video_duration_us) > 0:
            source_out = min(source_out, int(self.video_duration_us))
        return (source_out - max(0, int(self.tail_guard_us))
                - max(0, int(self.transition_out_handle_us)))

    @property
    def usable_us(self) -> int:
        return self.hi_bound_us - self.lo_bound_us

    @property
    def evidence_span_us(self) -> Optional[int]:
        if self.evidence_start_us is None or self.evidence_end_us is None:
            return None
        start = int(self.evidence_start_us)
        end = int(self.evidence_end_us)
        return end - start if end > start else None


@dataclass(frozen=True)
class WindowSolution:
    ok: bool
    speed: float = 1.0
    source_start_us: int = 0
    source_end_us: int = 0
    segment_us: int = 0
    material_us: int = 0
    handle_room_us: int = 0
    reason: str = ""
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "speed": self.speed if self.detail.get('exact_source_timing') else round(self.speed, 6),
            "source_start": round(self.source_start_us / US, 6),
            "source_end": round(self.source_end_us / US, 6),
            "segment_s": round(self.segment_us / US, 6),
            "material_s": round(self.material_us / US, 6),
            "handle_room_s": round(self.handle_room_us / US, 6),
            "reason": self.reason, "detail": self.detail,
        }


REASON_SOURCE_TOO_SHORT = "SOURCE_TOO_SHORT"
REASON_EVIDENCE_OUT_OF_RANGE = "EVIDENCE_OUT_OF_RANGE"
REASON_EVIDENCE_SPAN_TOO_LONG = "EVIDENCE_SPAN_TOO_LONG"
REASON_EVIDENCE_SPEED_CONFLICT = "EVIDENCE_SPEED_CONFLICT"
REASON_SPEED_OUT_OF_RANGE = "SPEED_OUT_OF_RANGE"
REASON_NO_AUDIO = "NO_AUDIO"

FAIL_REASONS = (
    REASON_NO_AUDIO, REASON_SOURCE_TOO_SHORT, REASON_EVIDENCE_OUT_OF_RANGE,
    REASON_EVIDENCE_SPAN_TOO_LONG, REASON_EVIDENCE_SPEED_CONFLICT,
    REASON_SPEED_OUT_OF_RANGE,
)


def _fail(reason: str, **detail) -> WindowSolution:
    return WindowSolution(ok=False, reason=reason, detail=detail)


def _candidate_speeds(req: WindowRequest, usable_us: int, timeline_us: int,
                      evidence_span_us: Optional[int]) -> list[float]:
    lo = float(req.speed_min)
    hi = float(req.speed_max)
    if hi < lo:
        lo, hi = hi, lo
    frame = frame_us(req.fps)
    try:
        preference = float(req.preferred_speed)
    except (TypeError, ValueError):
        preference = 1.0
    values: set[float] = {preference, lo, hi}

    if timeline_us > 0:
        values.add(usable_us / timeline_us)
        if evidence_span_us:
            if req.exact_source_timing:
                values.add(evidence_span_us / timeline_us)
            values.add((evidence_span_us + 2 * frame) / timeline_us)

    steps = int(round((hi - lo) / SPEED_GRID_STEP))
    for i in range(steps + 1):
        values.add(round(lo + i * SPEED_GRID_STEP, 6))

    return sorted(v for v in values if lo - 1e-9 <= v <= hi + 1e-9)


def solve_window(req: WindowRequest) -> WindowSolution:
    try:
        preferred_speed = float(req.preferred_speed)
    except (TypeError, ValueError):
        preferred_speed = math.nan
    if not math.isfinite(preferred_speed) or not 0.05 <= preferred_speed <= 20.0:
        return _fail(REASON_SPEED_OUT_OF_RANGE, preferred_speed=req.preferred_speed,
                     allowed_preference=[0.05, 20.0])

    timeline_us = req.timeline_us
    if timeline_us <= 0:
        return _fail(REASON_NO_AUDIO, audio_duration_us=req.audio_duration_us)

    lo_bound = req.lo_bound_us
    hi_bound = req.hi_bound_us
    usable_us = hi_bound - lo_bound

    ev_start = req.evidence_start_us
    ev_end = req.evidence_end_us
    span = req.evidence_span_us
    if span is not None:
        ev_start, ev_end = int(ev_start), int(ev_end)
        if ev_start < lo_bound or ev_end > hi_bound:
            return _fail(REASON_EVIDENCE_OUT_OF_RANGE, lo_bound_us=lo_bound,
                         hi_bound_us=hi_bound, evidence_start_us=ev_start,
                         evidence_end_us=ev_end)

    speed_min = float(req.speed_min)
    speed_max = float(req.speed_max)
    if speed_max < speed_min:
        speed_min, speed_max = speed_max, speed_min
    if not req.allow_experiment_phase_speedup:
        speed_max = min(speed_max, playback.PROCESS_MAX)
    if not (math.isfinite(speed_min) and math.isfinite(speed_max) and 0 < speed_min <= speed_max):
        return _fail(REASON_SPEED_OUT_OF_RANGE, policy_version=playback.VERSION)

    if usable_us < int(round(speed_min * timeline_us)):
        return _fail(REASON_SOURCE_TOO_SHORT, usable_us=usable_us,
                     required_us=int(round(speed_min * timeline_us)),
                     speed_min=speed_min, timeline_us=timeline_us)

    feasible: list[tuple[float, int, float, int]] = []

    def _snapped_speed_that_fits(speed: float) -> Optional[float]:
        if req.exact_source_timing:
            return speed if int(round(speed * timeline_us)) <= usable_us else None
        snapped = frame_speed(speed, speed_min, speed_max, fps=req.fps)
        if int(round(snapped * timeline_us)) <= usable_us:
            return snapped

        step = 1.0 / frame_us(req.fps)
        cap_n = int(math.floor((usable_us / timeline_us) / step + 1e-12))
        low_n = int(math.ceil(speed_min / step - 1e-12))
        for n in range(cap_n, low_n - 1, -1):
            candidate = round(n * step, 9)
            if candidate < speed_min - 1e-9 or candidate > speed_max + 1e-9:
                continue
            if int(round(candidate * timeline_us)) <= usable_us:
                return candidate
        return None

    req = dataclasses.replace(req, speed_min=speed_min, speed_max=speed_max)
    for raw_speed in _candidate_speeds(req, usable_us, timeline_us, span):
        speed = _snapped_speed_that_fits(raw_speed)
        if speed is None:
            continue
        window_us = int(round(speed * timeline_us))
        place_lo = lo_bound
        place_hi = hi_bound - window_us
        if span is not None:
            place_lo = max(place_lo, ev_end - window_us)
            place_hi = min(place_hi, ev_start)
        if place_lo > place_hi:
            continue
        if req.preferred_start_us is not None:
            start = max(place_lo, min(int(req.preferred_start_us), place_hi))
        elif span is not None:
            center = int(round((ev_start + ev_end) / 2 - window_us / 2))
            start = max(place_lo, min(center, place_hi))
        else:
            preferred = req.preferred_start_us
            preferred = place_lo if preferred is None else int(preferred)
            start = max(place_lo, min(preferred, place_hi))
        feasible.append((abs(speed - preferred_speed), window_us, speed, start))

    if not feasible:
        if span is not None and span > int(round(speed_max * timeline_us)):
            return _fail(REASON_EVIDENCE_SPAN_TOO_LONG, evidence_span_us=span,
                         max_window_us=int(round(speed_max * timeline_us)),
                         speed_max=speed_max, timeline_us=timeline_us)
        if span is not None:
            return _fail(REASON_EVIDENCE_SPEED_CONFLICT, evidence_span_us=span,
                         usable_us=usable_us, timeline_us=timeline_us,
                         speed_min=speed_min, speed_max=speed_max)
        return _fail(REASON_SPEED_OUT_OF_RANGE, usable_us=usable_us,
                     timeline_us=timeline_us, speed_min=speed_min, speed_max=speed_max)

    feasible.sort(key=lambda item: (item[0], item[1], item[3]))
    _dist, window_us, speed, start = feasible[0]
    return WindowSolution(
        ok=True, speed=round(speed, 9), source_start_us=int(start),
        source_end_us=int(start) + int(window_us), segment_us=int(timeline_us),
        material_us=int(window_us), handle_room_us=int(usable_us - window_us),
        detail={"candidate_count": len(feasible), "usable_us": int(usable_us),
                "timeline_us": int(timeline_us), **({'exact_source_timing': True} if req.exact_source_timing else {})},
    )


WASTE_MAX_TOTAL_RATIO = 0.8
WASTE_TRIM_APPLIED = "WASTE_TRIM_APPLIED"
WASTE_TRIM_RELAXED = "WASTE_TRIM_RELAXED"


def _ratio(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return min(1.0, max(0.0, number))


def waste_guards_us(source_in_us: int, source_out_us: int, head_waste: Any, tail_waste: Any,
                    head_guard_us: int, tail_guard_us: int) -> tuple[int, int]:
    span = max(0, int(source_out_us) - int(source_in_us))
    base_head, base_tail = max(0, int(head_guard_us)), max(0, int(tail_guard_us))
    head = max(base_head, int(round(_ratio(head_waste) * span)))
    tail = max(base_tail, int(round(_ratio(tail_waste) * span)))
    budget = int(span * WASTE_MAX_TOTAL_RATIO)
    extra_head, extra_tail = head - base_head, tail - base_tail
    room = budget - base_head - base_tail
    if extra_head + extra_tail > max(0, room):
        if room <= 0:
            return base_head, base_tail
        scale = room / float(extra_head + extra_tail)
        head = base_head + int(extra_head * scale)
        tail = base_tail + int(extra_tail * scale)
    return head, tail


def solve_window_waste_aware(req: WindowRequest, head_waste: Any = 0.0,
                             tail_waste: Any = 0.0) -> WindowSolution:
    head, tail = waste_guards_us(req.source_in_us, req.source_out_us, head_waste, tail_waste,
                                 req.head_guard_us, req.tail_guard_us)
    if head == int(req.head_guard_us) and tail == int(req.tail_guard_us):
        return solve_window(req)
    trimmed = solve_window(dataclasses.replace(req, head_guard_us=head, tail_guard_us=tail))
    if trimmed.ok:
        trimmed.detail["waste_trim"] = {"status": WASTE_TRIM_APPLIED,
                                        "head_guard_us": head, "tail_guard_us": tail}
        return trimmed
    base = solve_window(req)
    base.detail["waste_trim"] = {"status": WASTE_TRIM_RELAXED, "head_guard_us": head,
                                 "tail_guard_us": tail, "trimmed_reason": trimmed.reason}
    return base


def effective_speed_range(role: Any, *, time_sensitive: bool = False,
                          override: Any = None, playback_observation=None) -> tuple[float, float]:
    return playback.speed_range(time_sensitive=time_sensitive,
                                observation=playback_observation, override=override)


MIN_SPAN_PART_US = 300_000


@dataclass(frozen=True)
class SpanSegment:
    source_in_us: int
    source_out_us: int
    head_guard_us: int = DEFAULT_HEAD_GUARD_US
    tail_guard_us: int = DEFAULT_TAIL_GUARD_US
    transition_in_handle_us: int = 0
    transition_out_handle_us: int = 0
    evidence_start_us: Optional[int] = None
    evidence_end_us: Optional[int] = None
    speed_min: float = 1.0
    speed_max: float = 1.0
    video: str = ""
    shot_id: str = ""
    preferred_speed: float = 1.0
    exact_source_timing: bool = False

    @property
    def lo_bound_us(self) -> int:
        return (int(self.source_in_us) + max(0, int(self.head_guard_us))
                + max(0, int(self.transition_in_handle_us)))

    @property
    def hi_bound_us(self) -> int:
        return (int(self.source_out_us) - max(0, int(self.tail_guard_us))
                - max(0, int(self.transition_out_handle_us)))

    @property
    def usable_us(self) -> int:
        return self.hi_bound_us - self.lo_bound_us

    @property
    def evidence_span_us(self) -> Optional[int]:
        if self.evidence_start_us is None or self.evidence_end_us is None:
            return None
        start, end = int(self.evidence_start_us), int(self.evidence_end_us)
        return end - start if end > start else None

    def request(self, *, audio_duration_us: int, tail_pad_us: int,
                fps: float = DEFAULT_FPS) -> WindowRequest:
        return WindowRequest(
            source_in_us=int(self.source_in_us), source_out_us=int(self.source_out_us),
            audio_duration_us=int(audio_duration_us), tail_pad_us=int(tail_pad_us),
            head_guard_us=int(self.head_guard_us), tail_guard_us=int(self.tail_guard_us),
            transition_in_handle_us=int(self.transition_in_handle_us),
            transition_out_handle_us=int(self.transition_out_handle_us),
            evidence_start_us=self.evidence_start_us, evidence_end_us=self.evidence_end_us,
            speed_min=float(self.speed_min), speed_max=float(self.speed_max),
            preferred_speed=self.preferred_speed, fps=fps, exact_source_timing=self.exact_source_timing)


@dataclass(frozen=True)
class SpanRequest:
    segments: tuple = ()
    audio_duration_us: int = 0
    tail_pad_us: int = DEFAULT_TAIL_PAD_US
    fps: float = DEFAULT_FPS

    @property
    def timeline_us(self) -> int:
        return max(0, int(self.audio_duration_us)) + max(0, int(self.tail_pad_us))


@dataclass(frozen=True)
class SpanSolution:
    ok: bool
    parts: tuple = ()
    reason: str = ""
    detail: dict = field(default_factory=dict)

    @property
    def segment_us(self) -> int:
        return sum(int(p.segment_us) for p in self.parts)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "reason": self.reason, "detail": self.detail,
            "segment_s": round(self.segment_us / US, 6),
            "parts": [p.to_dict() for p in self.parts],
        }


def solve_span(req: SpanRequest) -> SpanSolution:
    timeline_us = req.timeline_us
    if timeline_us <= 0:
        return SpanSolution(ok=False, reason=REASON_NO_AUDIO,
                            detail={"audio_duration_us": int(req.audio_duration_us)})
    segs = list(req.segments)
    if not segs:
        return SpanSolution(ok=False, reason=REASON_SOURCE_TOO_SHORT,
                            detail={"scope": "span", "segments": 0,
                                    "message": "组合里没有任何镜头"})
    if len(segs) == 1:
        only = segs[0]
        part = solve_window(only.request(
            audio_duration_us=int(req.audio_duration_us),
            tail_pad_us=int(req.tail_pad_us), fps=req.fps))
        if not part.ok:
            return SpanSolution(ok=False, reason=part.reason, detail=part.detail)
        return SpanSolution(ok=True, parts=(part,),
                            detail={"parts": 1, "timeline_us": timeline_us})

    frame = frame_us(req.fps)
    caps: list[int] = []
    mins: list[int] = []
    for index, seg in enumerate(segs):
        lo, hi = seg.lo_bound_us, seg.hi_bound_us
        if hi <= lo:
            return SpanSolution(ok=False, reason=REASON_SOURCE_TOO_SHORT, detail={
                "scope": "segment", "segment_index": index, "shot_id": seg.shot_id,
                "lo_bound_us": lo, "hi_bound_us": hi,
                "message": "该镜头扣除保护区/转场把手后没有可用素材"})
        span = seg.evidence_span_us
        if span is not None and (int(seg.evidence_start_us) < lo
                                or int(seg.evidence_end_us) > hi):
            return SpanSolution(ok=False, reason=REASON_EVIDENCE_OUT_OF_RANGE, detail={
                "scope": "segment", "segment_index": index, "shot_id": seg.shot_id,
                "lo_bound_us": lo, "hi_bound_us": hi,
                "evidence_start_us": int(seg.evidence_start_us),
                "evidence_end_us": int(seg.evidence_end_us)})
        speed_min = min(float(seg.speed_min), float(seg.speed_max))
        speed_max = min(playback.PROCESS_MAX, max(float(seg.speed_min), float(seg.speed_max)))
        if not (math.isfinite(speed_min) and math.isfinite(speed_max) and 0 < speed_min <= speed_max):
            return SpanSolution(ok=False, reason=REASON_SPEED_OUT_OF_RANGE,
                                detail={"segment_index": index, "policy_version": playback.VERSION})
        caps.append(int(math.floor(seg.usable_us / speed_min)) if speed_min > 0 else 0)
        need = int(MIN_SPAN_PART_US)
        if span is not None:
            need = max(need, int(math.ceil(span / speed_max)) + frame if speed_max > 0 else need)
        mins.append(max(0, min(need, caps[-1])))

    cap_total = sum(caps)
    if cap_total < timeline_us:
        return SpanSolution(ok=False, reason=REASON_SOURCE_TOO_SHORT, detail={
            "scope": "span", "segments": len(segs),
            "timeline_us": timeline_us, "capacity_us": cap_total, "shortfall_us": timeline_us - cap_total,
            "per_segment": [{"shot_id": s.shot_id, "usable_us": c, "speed_min": s.speed_min}
                            for s, c in zip(segs, caps)],
            "message": "全部候选镜头在各自允许的最慢速度下加起来也铺不满这句配音"})
    if sum(mins) > timeline_us:
        return SpanSolution(ok=False, reason=REASON_SOURCE_TOO_SHORT, detail={
            "scope": "span", "segments": len(segs), "timeline_us": timeline_us,
            "minimum_us": sum(mins), "min_part_us": int(MIN_SPAN_PART_US),
            "message": "每段至少要有 0.3s（带证据的段还要罩住证据），这句话太短，"
                       "拆给这么多镜头会变成闪帧"})

    alloc = list(mins)
    rooms = [max(0, c - m) for c, m in zip(caps, mins)]
    total_room = sum(rooms)
    remaining = timeline_us - sum(mins)
    if remaining > 0 and total_room > 0:
        for i, room in enumerate(rooms):
            alloc[i] += int(remaining * room / total_room)
    residual = timeline_us - sum(alloc)
    order = sorted(range(len(alloc)), key=lambda i: -rooms[i])
    guard = 0
    while residual > 0 and guard < len(alloc) * 8:
        moved = False
        for i in order:
            if residual <= 0:
                break
            if alloc[i] < caps[i]:
                alloc[i] += 1
                residual -= 1
                moved = True
        if not moved:
            break
        guard += 1
    if sum(alloc) != timeline_us:
        return SpanSolution(ok=False, reason=REASON_SPEED_OUT_OF_RANGE, detail={
            "scope": "span", "timeline_us": timeline_us, "allocated_us": sum(alloc),
            "message": "分配取整后无法精确铺满时间线（边界退化），如实报出而不是硬塞一个解"})

    parts: list = []
    pad = max(0, int(req.tail_pad_us))
    for index, (seg, span_us) in enumerate(zip(segs, alloc)):
        last = index == len(segs) - 1
        part_pad = pad if last else 0
        part_audio = int(span_us) - part_pad
        if part_audio <= 0:
            return SpanSolution(ok=False, reason=REASON_SOURCE_TOO_SHORT, detail={
                "scope": "segment", "segment_index": index, "shot_id": seg.shot_id,
                "assigned_us": int(span_us), "tail_pad_us": part_pad,
                "message": "分给该段的时长还不够放尾留白"})
        part = solve_window(seg.request(audio_duration_us=part_audio,
                                        tail_pad_us=part_pad, fps=req.fps))
        if not part.ok:
            return SpanSolution(ok=False, reason=part.reason, detail={
                **part.detail, "scope": "segment", "segment_index": index,
                "shot_id": seg.shot_id, "assigned_us": int(span_us)})
        if int(part.segment_us) != int(span_us):
            return SpanSolution(ok=False, reason=REASON_SPEED_OUT_OF_RANGE, detail={
                "scope": "segment", "segment_index": index, "shot_id": seg.shot_id,
                "assigned_us": int(span_us), "solved_us": int(part.segment_us)})
        parts.append(part)
    return SpanSolution(ok=True, parts=tuple(parts), detail={
        "parts": len(parts), "timeline_us": timeline_us,
        "allocated_us": [int(a) for a in alloc],
        "capacity_us": [int(c) for c in caps]})


INV_WINDOW_OUT_OF_BOUNDS = "WINDOW_OUT_OF_BOUNDS"
INV_DURATION_MISMATCH = "DURATION_MISMATCH"
INV_EVIDENCE_NOT_COVERED = "EVIDENCE_NOT_COVERED"
INV_SPEED_OUT_OF_RANGE = "SPEED_OUT_OF_RANGE"
INV_APERTURE_MISMATCH = "APERTURE_MISMATCH"

INVARIANT_CODES = (INV_WINDOW_OUT_OF_BOUNDS, INV_DURATION_MISMATCH,
                   INV_EVIDENCE_NOT_COVERED, INV_SPEED_OUT_OF_RANGE,
                   INV_APERTURE_MISMATCH)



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
    from ..ai_editor_contract import selection_mode
    split_clauses = selection_mode(m) in ("ai_editor", "rule_then_ai")
    rows, groups = [], []
    for part in parts:
        pieces = ([piece for clause in _spoken_clauses(part)
                   for piece in _split_oversized_sentence(clause)] if split_clauses else [part])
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


def load_narration_timing(path: Any) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    rows = data.get("rows")
    if not isinstance(rows, list):
        return {}
    data["by_key"] = {str(r.get("key")): r for r in rows if isinstance(r, dict)}
    return data


def duration_for(timing: Any, index: int, key: str = "",
                 segment: Any = None) -> tuple[int, str]:
    tbl = timing if isinstance(timing, dict) else {}
    row = (tbl.get("by_key") or {}).get(str(key)) if key else None
    if row is None:
        rows = tbl.get("rows") if isinstance(tbl.get("rows"), list) else []
        row = rows[index - 1] if 0 <= index - 1 < len(rows) else None
    if isinstance(row, dict) and int(row.get("audio_duration_us") or 0) > 0:
        return int(row["audio_duration_us"]), str(row.get("timing_certainty")
                                                  or TIMING_CERTAINTY_AUDIO)
    seg = segment if isinstance(segment, dict) else {}
    declared = seg.get("audio_duration_us")
    if declared is not None and int(declared or 0) > 0:
        return int(declared), str(seg.get("timing_certainty") or TIMING_CERTAINTY_SEGMENT)
    if seg.get("duration") is not None and float(seg.get("duration") or 0) > 0:
        return int(round(float(seg["duration"]) * US)), TIMING_CERTAINTY_SEGMENT
    return estimated_duration_us(sentence_text(seg)), TIMING_CERTAINTY_ESTIMATED


def check_invariants(items: Iterable[dict], *, fps: float = DEFAULT_FPS,
                     tol_frames: int = 1) -> list[dict]:
    tol_us = max(0, int(tol_frames)) * frame_us(fps)
    issues: list[dict] = []

    def add(code: str, item: dict, message: str, expected=None, actual=None):
        delta = None
        if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
            delta = int(actual) - int(expected)
        issues.append({
            "code": code, "index": item.get("index"), "video": item.get("video"),
            "audio_mode": item.get("audio_mode"),
            "expected_us": expected, "actual_us": actual, "delta_us": delta,
            "delta_frames": (round(delta / frame_us(fps), 2) if delta is not None else None),
            "message": message,
        })

    for item in items:
        index = item.get("index")
        video = item.get("video")
        mode = str(item.get("audio_mode") or "tts")
        start = int(item.get("source_start_us") or 0)
        end = int(item.get("source_end_us") or 0)
        segment = int(item.get("segment_us") or 0)
        speed = float(item.get("video_speed") or 1.0)

        if start < 0:
            add(INV_WINDOW_OUT_OF_BOUNDS, item,
                f"{video}：入点 {start/US:.3f}s 为负（须 0 <= source_start_us）",
                expected=0, actual=start)
        if end <= start:
            add(INV_WINDOW_OUT_OF_BOUNDS, item,
                f"{video}：源窗口为空或倒挂（start={start}µs, end={end}µs）",
                expected="0 <= source_start_us < source_end_us",
                actual=f"start={start}, end={end}")
        material_duration = item.get("material_duration_us")
        if material_duration is not None:
            material_us = int(material_duration)
            if end > material_us:
                add(INV_WINDOW_OUT_OF_BOUNDS, item,
                    f"{video}：出点 {end/US:.3f}s 超出素材总长 "
                    f"{material_us/US:.3f}s（material_duration_us，与写入层同一把尺，"
                    f"零容差）",
                    expected=material_us, actual=end)
        else:
            video_duration = item.get("video_duration_us")
            if video_duration is not None and end > int(video_duration) + tol_us:
                add(INV_WINDOW_OUT_OF_BOUNDS, item,
                    f"{video}：出点 {end/US:.3f}s 超出素材时长 "
                    f"{int(video_duration)/US:.3f}s",
                    expected=int(video_duration), actual=end)
        window_us = end - start
        if window_us > 0:
            if window_us < frame_us(fps):
                add(INV_WINDOW_OUT_OF_BOUNDS, item,
                    f"{video}：源窗口 {window_us}µs 不足一帧（{frame_us(fps)}µs），"
                    f"无法成为可用切片", expected=frame_us(fps), actual=window_us)
            elif segment > 0 and speed > 0:
                timeline_us = window_us / speed
                if abs(timeline_us - segment) > tol_us:
                    add(INV_DURATION_MISMATCH, item,
                        f"{video}：源窗口 {window_us/US:.3f}s ÷ 变速 {speed:.3f} ≈ "
                        f"{timeline_us/US:.3f}s，与段时长 {segment/US:.3f}s 相差 "
                        f"{abs(timeline_us-segment)/US:.3f}s（容差 {tol_frames} 帧）",
                        expected=segment, actual=int(round(timeline_us)))

        if mode != "native":
            expected_segment = (int(item.get("audio_duration_us") or 0)
                                + int(item.get("tail_pad_us") or 0))
            if abs(segment - expected_segment) > tol_us:
                add(INV_DURATION_MISMATCH, item,
                    f"{video}：段时长 {segment/US:.3f}s 与「音频+尾部留白」"
                    f"{expected_segment/US:.3f}s 相差 "
                    f"{abs(segment-expected_segment)/US:.3f}s（容差 {tol_frames} 帧）",
                    expected=expected_segment, actual=segment)

        ev_start = item.get("evidence_start_us")
        ev_end = item.get("evidence_end_us")
        if ev_start is not None and ev_end is not None and int(ev_end) > int(ev_start):
            if start > int(ev_start) + tol_us or end < int(ev_end) - tol_us:
                add(INV_EVIDENCE_NOT_COVERED, item,
                    f"{video}：切片 [{start/US:.3f},{end/US:.3f}]s 未覆盖证据区间 "
                    f"[{int(ev_start)/US:.3f},{int(ev_end)/US:.3f}]s",
                    expected=int(ev_end) - int(ev_start), actual=end - start)

        allowed = item.get("speed_range") or [0.05, playback.PROCESS_MAX]
        if allowed:
            lo, hi = float(allowed[0]), float(allowed[1])
            if not item.get("allow_experiment_phase_speedup"):
                hi = min(hi, playback.PROCESS_MAX)
            grid = 1.0 / frame_us(fps)
            if speed < lo - grid or speed > hi + grid:
                issues.append({
                    "code": INV_SPEED_OUT_OF_RANGE, "index": index, "video": video,
                    "audio_mode": mode, "expected_us": None, "actual_us": None,
                    "delta_us": None, "delta_frames": None,
                    "message": f"{video}：变速 {speed:.3f} 超出该画面角色允许范围 "
                               f"[{lo:.3f},{hi:.3f}]",
                })

        actual_video = item.get("actual_video_us")
        if actual_video is not None and abs(int(actual_video) - segment) > tol_us:
            add(INV_APERTURE_MISMATCH, item,
                f"{video}：草稿回读时长 {int(actual_video)/US:.3f}s 与请求片段 "
                f"{segment/US:.3f}s 相差 {abs(int(actual_video)-segment)/US:.3f}s",
                expected=segment, actual=int(actual_video))

    return issues


def selection_review_input(logical: dict, timing: dict, directory: Path) -> dict:
    from ..runtime.file_safety import content_identity

    try:
        frozen = json.loads((directory / "selection_resume.json").read_text(encoding="utf-8-sig"))
        original = frozen["manifest"]
        original_path = Path(original["narration_timing_file"])
        recovered_path = Path(logical["narration_timing_file"])
        if (recovered_path.resolve() != (directory / "recovery_narration_timing.json").resolve()
                or not timing or frozen["timing"] != timing
                or any(json.loads(p.read_text(encoding="utf-8-sig")) != timing
                       for p in (original_path, recovered_path))):
            return logical
        files = {item["path"]: item for item in frozen["audio_files"]}
        rows = {row["tts_path"]: row for row in timing["rows"]}
        if not rows or rows.keys() != files.keys() or any(content_identity(p) != files[p] for p in rows):
            return logical
        fixed = logical["_paper_fixed_narrations"]
        for path, record in fixed.items():
            if (path not in rows or record["path"] != path
                    or record["duration_us"] != rows[path]["audio_duration_us"]
                    or record["output"]["sha256"] != files[path]["sha256"]
                    or record != json.loads(Path(path + ".json").read_text(encoding="utf-8-sig"))):
                return logical
        if any(fixed.get(k) != v for k, v in original.get("_paper_fixed_narrations", {}).items()):
            return logical
        result = dict(logical, narration_timing_file=original["narration_timing_file"])
        if "_paper_fixed_narrations" in original:
            result["_paper_fixed_narrations"] = original["_paper_fixed_narrations"]
        else:
            result.pop("_paper_fixed_narrations")
        return result
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return logical
