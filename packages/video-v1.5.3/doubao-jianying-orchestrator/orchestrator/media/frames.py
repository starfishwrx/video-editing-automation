"""Media probing, scene detection and accurately timed frame extraction.

This adapter owns only FFmpeg work. Selection and visual services may inject
execution functions without making the media layer depend on their modules.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Iterable

from .video_decode import run_ffmpeg_decode

_PTS_TIME_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def _number(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def probe_duration(path: Path, *, ffprobe: str | None = None,
                   ffmpeg: str | None = None, runner: Callable | None = None) -> float:
    """Read duration using ffprobe, falling back to ffmpeg stderr parsing."""
    runner = runner or subprocess.run
    if ffprobe:
        try:
            proc = runner(
                [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, check=True)
            duration = _number(proc.stdout.strip())
            if duration > 0:
                return duration
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    command = str(ffmpeg or "ffmpeg")
    try:
        proc = runner([command, "-hide_banner", "-i", str(path)],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if match:
            h, m, s = match.groups()
            return int(h) * 3600 + int(m) * 60 + float(s)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0.0


def detect_scene_boundaries(path: Path, *, ffmpeg: str | None = None,
                            threshold: float = 0.30, decoder: Callable | None = None) -> list[float]:
    """Return scene-change timestamps from ffmpeg's showinfo output."""
    decoder = decoder or run_ffmpeg_decode
    command = str(ffmpeg or "ffmpeg")
    filter_expr = f"select='gt(scene,{float(threshold):.3f})',showinfo"
    try:
        proc = decoder(
            [command, "-hide_banner", "-nostdin", "-i", str(path), "-vf", filter_expr,
             "-an", "-f", "null", "-"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({round(float(value), 3) for value in _PTS_TIME_RE.findall(proc.stderr or "")
                   if float(value) > 0})


def extract_frame(path: Path, timestamp: float, output: Path, *,
                  ffmpeg: str | None = None, decoder: Callable | None = None) -> bool:
    decoder = decoder or run_ffmpeg_decode
    command = str(ffmpeg or "ffmpeg")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        decoder([command, "-y", "-hide_banner", "-loglevel", "error",
                           "-ss", f"{max(0.0, timestamp):.3f}", "-i", str(path),
                           "-frames:v", "1", "-q:v", "2", str(output)],
                          capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return output.is_file() and output.stat().st_size > 0


def batch_extract_enabled() -> bool:
    return str(os.environ.get("JY_FRAME_BATCH", "1")).strip() != "0"


def _companion_probe(ffmpeg: str) -> Path:
    ffmpeg_path = Path(shutil.which(ffmpeg) or ffmpeg)
    return ffmpeg_path.with_name("ffprobe" + ffmpeg_path.suffix)


def _exact_seek_clock(source: Path, ffmpeg: str) -> Fraction | None:
    ffprobe = _companion_probe(ffmpeg)
    if not ffprobe.is_file():
        return None
    result = subprocess.run([str(ffprobe), "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,time_base,start_time:stream_disposition=attached_pic:format=format_name,start_time",
        "-of", "json", str(source)], capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30, check=True)
    data = json.loads(result.stdout)
    video = [stream for stream in data["streams"] if stream.get("codec_type") == "video"]
    container = data["format"]
    if (len(video) != 1 or video[0].get("codec_name") not in {"h264", "hevc"}
            or video[0].get("disposition", {}).get("attached_pic") != 0
            or "mov" not in container["format_name"].split(",")
            or Fraction(container["start_time"]) != 0 or Fraction(video[0]["start_time"]) != 0):
        return None
    base = Fraction(video[0]["time_base"])
    return base if base > 0 else None


def _decode_seek_selection(source, ffmpeg, seek, span, filters, directory, *, limit=None):
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-xerror", "-y",
        "-copyts", "-start_at_zero", "-ss", f"{seek:.6f}", "-t", f"{span:.6f}",
        "-i", str(source), "-map", "0:v:0", "-an", "-vf", filters, "-fps_mode", "passthrough"]
    if limit is not None:
        command.extend(["-frames:v", str(limit)])
    command.extend(["-q:v", "2", str(directory / "%05d.jpg")])
    return run_ffmpeg_decode(command, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=60)


def extract_accurate_seek_frames(source: Path, requests: list[tuple[float, Path]], *, ffmpeg: str) -> set[Path]:
    """Share one decode for seeks on a verified zero-origin MOV/MP4 video clock.

    Match the individual input seek's millisecond rounding followed by
    FFmpeg's nearest rescale into stream ticks. The caller handles misses
    with its existing individual-seek and end-of-file fallback rules.
    """
    from .action_frames import showinfo_timestamps
    from .gpu_runtime import single_frame_gpu

    if len(requests) < 2 or not batch_extract_enabled() or not single_frame_gpu():
        return set()
    try:
        before = source.stat()
        clock = _exact_seek_clock(source, ffmpeg)
        if clock is None or any(not math.isfinite(seconds) for seconds, _ in requests):
            return set()
        targets = {}
        for seconds, output in requests:
            position = Fraction(f"{max(0., seconds):.3f}") / clock
            tick = int(position + Fraction(1, 2))
            targets.setdefault(tick, []).append(output)
        ticks = sorted(targets)
        if ticks[-1] >= 2**53:
            return set()
        seek = max(Fraction(0), ticks[0] * clock - Fraction(1, 2))
        span = ticks[-1] * clock - seek + Fraction(9, 10)
        expression = "+".join(f"(isnan(prev_pts)+lt(prev_pts\\,{tick}))*gte(pts\\,{tick})" for tick in ticks)
        parent = requests[0][1].parent
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".accurate_seek_", dir=parent) as scratch:
            directory = Path(scratch)
            result = _decode_seek_selection(source, ffmpeg, float(seek), float(span),
                f"select='{expression}',showinfo", directory, limit=len(ticks))
            pts = showinfo_timestamps(result.stderr or "", time_base=clock)
            files = sorted(directory.glob("*.jpg"))
            after = source.stat()
            if (result.returncode or len(files) != len(pts) or pts != sorted(set(pts))
                    or any(not p.stat().st_size for p in files)
                    or _file_version(before) != _file_version(after)):
                return set()
            completed = set()
            for tick, outputs in targets.items():
                index = bisect_left(pts, tick * clock)
                if index == len(pts):
                    continue
                for output in outputs:
                    shutil.copyfile(files[index], output)
                    completed.add(output)
            return completed
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return set()


def _file_version(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def extract_verified_preceding_frames(source: Path, source_start: float,
                                      requests: list[tuple[float, Path]], *, ffmpeg: str) -> dict[Path, Fraction]:
    """Encode the predicted preceding images and prove them with decoder PTS.

    Packet times only pick which frames to encode. The decoded sequence must
    actually straddle each requested instant and confirm the nearest image.
    The caller keeps its ordinary output-tick recovery for every missing image.
    """
    from .action_frames import showinfo_timestamps
    from .gpu_runtime import single_frame_gpu

    if len(requests) < 2 or not batch_extract_enabled() or not single_frame_gpu():
        return {}
    if not math.isfinite(source_start) or any(not math.isfinite(seconds) for seconds, _ in requests):
        return {}
    seek = max(0., min(seconds for seconds, _ in requests) - 1.25)
    end = max(seconds for seconds, _ in requests) + .4
    if end - seek > 30:
        return {}
    try:
        source_version = _file_version(source.stat())
        clock = _exact_seek_clock(source, ffmpeg)
        if clock is None:
            return {}
        probe = subprocess.run([str(_companion_probe(ffmpeg)), "-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"{seek:.6f}%{end:.6f}", "-show_entries", "packet=pts", "-of", "csv=p=0",
            str(source)], capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True, timeout=30)
        packet_ticks = sorted({int(line) for line in probe.stdout.splitlines() if line.strip()})
        lower = Fraction(f"{source_start - 1e-7:.9f}")
        predicted = {}
        for seconds, output in requests:
            upper = Fraction(f"{seconds + 1e-7:.9f}")
            index = bisect_right(packet_ticks, upper / clock) - 1
            if index >= 0:
                tick = packet_ticks[index]
                point = tick * clock
                # Stay past the individual seek's boundary where rounding can
                # change which input packets FFmpeg would have read.
                if 0 <= tick < 2**53 and point >= lower and (seconds <= 1 or point >= seconds - 1 + clock):
                    predicted.setdefault(tick, []).append((upper, output))
        if not predicted:
            return {}
        parent = requests[0][1].parent
        parent.mkdir(parents=True, exist_ok=True)
        expression = "+".join(f"eq(pts\\,{tick})" for tick in sorted(predicted))
        with tempfile.TemporaryDirectory(prefix=".preceding_", dir=parent) as scratch:
            directory = Path(scratch)
            result = _decode_seek_selection(source, ffmpeg, seek, end - seek,
                f"showinfo=checksum=0,select='{expression}'", directory)
            pts = showinfo_timestamps(result.stderr or "", time_base=clock)
            jpeg_times = [point for point in pts if point / clock in predicted]
            files = sorted(directory.glob("*.jpg"))
            if (result.returncode or len(jpeg_times) != len(files) or pts != sorted(set(pts))
                    or not pts or any(not p.stat().st_size for p in files)
                    or _file_version(source.stat()) != source_version):
                return {}
            verified = {}
            for point, file in zip(jpeg_times, files):
                for upper, output in predicted[int(point / clock)]:
                    index = bisect_right(pts, upper)
                    if 0 < index < len(pts) and pts[index - 1] == point:
                        shutil.copyfile(file, output)
                        verified[output] = point
            return verified
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return {}


def extract_frames_batch(
    path: Path,
    requests: Iterable[tuple[float, Path]],
    *,
    ffmpeg: str | None = None,
    timeout: float | None = None,
    match_tol_s: float = 0.20,
    decoder: Callable | None = None,
    single_frame: Callable | None = None,
    batch_enabled: bool | None = None,
) -> list[bool]:
    """一次解码抽出多个时刻的 jpeg。

    ``requests`` 是 ``(timestamp_sec, output_path)`` 列表，返回与之等长的成功标志。
    用 select 在每个目标时刻取第一帧（包括零时刻和可变帧率），
    输入 seek 到首个目标之前，只解码覆盖目标的范围；showinfo 的相对时间
    加回 seek 偏移后对齐源时间。对不上的时刻回退单点 ``extract_frame``。

    关闭：``JY_FRAME_BATCH=0``。单帧请求直接走 ``extract_frame``。
    ``-fps_mode vfr`` 失败且工作目录没有输出时，改试旧版 ``-vsync vfr``，
    仍失败再逐帧回退。
    """
    decoder = decoder or run_ffmpeg_decode
    if single_frame is None:
        def single_frame(source, timestamp, output, *, ffmpeg=None):
            return extract_frame(source, timestamp, output, ffmpeg=ffmpeg, decoder=decoder)
    if batch_enabled is None:
        batch_enabled = batch_extract_enabled()
    items = [(round(max(0.0, float(ts)), 3), Path(out)) for ts, out in requests]
    if not items:
        return []
    if len(items) == 1 or not batch_enabled:
        return [single_frame(path, ts, out, ffmpeg=ffmpeg) for ts, out in items]

    # De-dupe identical timestamps while keeping first output as canonical.
    unique: list[tuple[float, Path]] = []
    seen: set[float] = set()
    for ts, out in items:
        out.parent.mkdir(parents=True, exist_ok=True)
        if ts in seen:
            continue
        seen.add(ts)
        unique.append((ts, out))
    unique.sort(key=lambda row: row[0])

    command = str(ffmpeg or "ffmpeg")
    # Accurate input seeking discards preceding keyframe preroll. FFmpeg then
    # reports timestamps relative to this seek; retain the source-time offset.
    seek = max(0.0, unique[0][0] - 0.25)
    span = unique[-1][0] - seek + max(0.25, match_tol_s)
    select = "+".join(
        f"(isnan(prev_pts)+lt(prev_pts*TB\\,{ts - seek:.6f}))*gte(pts*TB\\,{ts - seek:.6f})"
        for ts, _ in unique
    )
    # Separate simultaneous requests even when their first output stem agrees.
    with tempfile.TemporaryDirectory(prefix=".batch_", dir=unique[0][1].parent) as work_name:
        work = Path(work_name)
        try:
            pattern = work / "f_%04d.jpg"
            wait = float(timeout) if timeout is not None else max(60.0, 12.0 * len(unique))
            # FFmpeg 9 dropped ``-vsync``; ``-fps_mode vfr`` is the replacement.
            # Older builds still accept ``-vsync`` — try modern flag first.
            base_cmd = [command, "-y", "-hide_banner", "-nostdin",
                        "-ss", f"{seek:.6f}", "-t", f"{span:.6f}",
                        "-i", str(path), "-an", "-frames:v", str(len(unique)),
                        "-vf", f"select='{select}',showinfo"]
            proc = None
            last_exc: Exception | None = None
            for vfr_flag in (["-fps_mode", "vfr"], ["-vsync", "vfr"]):
                # 上一次失败留下的半成品不能算「已经抽出」，否则会跳过下一条旗标。
                for stale in list(work.glob("f_*.jpg")):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
                try:
                    proc = decoder(
                        base_cmd + vfr_flag + ["-q:v", "2", str(pattern)],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=wait)
                    # Path.glob 返回生成器，布尔值恒为真。空目录必须用 any()
                    # 才会改试下一条 vfr 旗标（新 ffmpeg 的 -fps_mode，旧版的 -vsync）。
                    if proc.returncode == 0 or any(work.glob("f_*.jpg")):
                        break
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    last_exc = exc
                    proc = None
                    continue
            if proc is None:
                if last_exc is not None:
                    raise last_exc
                return [single_frame(path, ts, out, ffmpeg=ffmpeg) for ts, out in items]
        except (OSError, subprocess.SubprocessError, ValueError):
            return [single_frame(path, ts, out, ffmpeg=ffmpeg) for ts, out in items]

        written = sorted(work.glob("f_*.jpg"))
        pts = [float(v) + seek for v in _PTS_TIME_RE.findall(proc.stderr or "")]
        # A missing encoded file makes positional PTS pairing ambiguous.
        # Re-seek instead of attaching another frame to the wrong evidence time.
        produced = list(zip(pts, written)) if len(pts) == len(written) else []
        assigned: dict[float, Path] = {}
        for ts, _canonical in unique:
            best = None
            best_delta = None
            for pts_t, file_path in produced:
                # A nearby *earlier* frame is not evidence for this request.
                # Several targets may legitimately select the same VFR frame.
                delta = pts_t - ts
                if delta < -1e-6 or delta > match_tol_s:
                    continue
                if best_delta is None or delta < best_delta:
                    best = file_path
                    best_delta = delta
            if best is None:
                continue
            assigned[ts] = best

        # Map unique timestamps back onto every request (including duplicates).
        ok_flags: list[bool] = []
        for ts, out in items:
            src = assigned.get(ts)
            if src is None:
                ok_flags.append(single_frame(path, ts, out, ffmpeg=ffmpeg))
                continue
            try:
                if out.exists() and out.resolve() != src.resolve():
                    out.unlink()
                if src.resolve() != out.resolve():
                    # Copy rather than rename so duplicate timestamps can share source.
                    out.write_bytes(src.read_bytes())
                ok_flags.append(out.is_file() and out.stat().st_size > 0)
            except OSError:
                ok_flags.append(single_frame(path, ts, out, ffmpeg=ffmpeg))

        return ok_flags
