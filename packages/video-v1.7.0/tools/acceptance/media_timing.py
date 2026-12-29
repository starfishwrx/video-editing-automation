"""Probe the source presentation clock required to place editable video cuts."""
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import json
import math
import os
import shutil
import subprocess


@dataclass(frozen=True)
class SourceClock:
    rate: float
    duration: float
    offset: float = 0
    frames: tuple[int, ...] = ()


@lru_cache(maxsize=256)
def source_timing(path: str, sha256: str, ffprobe: str | None = None) -> SourceClock:
    # The source digest is part of the cache key even when the path is unchanged.
    ffprobe = ffprobe or os.environ.get("JY_FFPROBE") or os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("FFPROBE_MISSING")
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries"]
    fields = ("stream=duration,r_frame_rate,time_base,codec_name,nb_frames,start_time:"
              "format=start_time,format_name:packet=pts,duration,flags")
    proc = subprocess.run([*cmd, fields, path], capture_output=True, timeout=120, check=True)
    try:
        data = json.loads(proc.stdout)
        stream = data["streams"][0]
        nominal = float(Fraction(stream["r_frame_rate"]))
        unit = Fraction(stream["time_base"])
        fmt = data.get("format") or {}
        packets = data.get("packets") or []
        indexed = ("mov" in fmt.get("format_name", "").split(",") and stream.get("codec_name") in {"h264", "hevc"}
                   and len(packets) == int(stream.get("nb_frames") or 0) and packets
                   and all("pts" in row and "D" not in row.get("flags", "") for row in packets))
        if indexed:
            ordered = sorted(packets, key=lambda row: int(row["pts"]))
            points = [int(row["pts"]) for row in ordered]
            last_duration = ordered[-1].get("duration")
        else:
            decoded = subprocess.run([*cmd, "frame=best_effort_timestamp,duration,pkt_duration", path],
                                     capture_output=True, timeout=180, check=True)
            frames = json.loads(decoded.stdout)["frames"]
            points = [int(row["best_effort_timestamp"]) for row in frames]
            last_duration = frames[-1].get("duration") or frames[-1].get("pkt_duration")
        origin = points[0] * unit
        offset = float(origin) - float(fmt.get("start_time") or 0)
        frames_us = tuple(round((pts - points[0]) * unit * 1_000_000) for pts in points)
        duration = (float(stream["duration"]) if stream.get("duration")
                    else float((points[-1] - points[0] + int(last_duration)) * unit))
        if (unit <= 0 or nominal <= 0 or not math.isfinite(duration) or frames_us[-1] >= duration * 1e6
                or any(a >= b for a, b in zip(frames_us, frames_us[1:])) or offset < -.001):
            raise ValueError
        if (abs(origin) <= .000001 and abs(offset) <= .000001 and
                all(abs(pts - i * 1e6 / nominal) <= 1 for i, pts in enumerate(frames_us))):
            return SourceClock(nominal, duration)
        return SourceClock(nominal, duration, max(0., offset), frames_us)
    except (ValueError, KeyError, TypeError, ZeroDivisionError, IndexError):
        raise ValueError("SOURCE_FRAME_CLOCK_UNSUPPORTED") from None
