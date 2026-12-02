"""Source-PTS frames and motion cues for bounded action review, without AI."""
from __future__ import annotations

from bisect import bisect_left
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import subprocess

from .video_decode import run_ffmpeg_decode
from ..runtime.runtime_policy import media_slot


def identity(source: str | Path) -> dict:
    path = Path(source).resolve()
    stat = path.stat()
    return {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _key(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def _save(path: Path, row) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def monotonic_pts(raw):
    """Keep presentation order when rounding collapses neighboring frames.

    A tie, or a reversal no larger than one 60fps frame, is moved one
    microsecond after the previous frame. A larger reversal stays an error.
    """
    if len(raw) < 2:
        raise ValueError("ACTION_SOURCE_PTS_NOT_STRICTLY_INCREASING")
    frames = []
    previous = None
    for value in raw:
        if type(value) is not int:
            raise ValueError("ACTION_SOURCE_PTS_NOT_STRICTLY_INCREASING")
        if previous is not None and value <= previous:
            if previous - value > 16_667:
                raise ValueError("ACTION_SOURCE_PTS_NOT_STRICTLY_INCREASING")
            value = previous + 1
        frames.append(value)
        previous = value
    return frames


def probe(source: str | Path, directory: Path, *, ffprobe="ffprobe") -> dict:
    before = identity(source)
    path = Path(directory) / ("pts-" + _key(before) + ".json")
    if path.is_file():
        row = json.loads(path.read_text(encoding="utf-8"))
        if row.get("source_identity") == before and row.get("frames"):
            return row
    proc = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=width,height,time_base,avg_frame_rate:frame=best_effort_timestamp", "-of", "json", str(source)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=True)
    data = json.loads(proc.stdout)
    stream = data["streams"][0]
    unit = Fraction(stream["time_base"])
    raw = monotonic_pts([round(int(f["best_effort_timestamp"]) * unit * 1_000_000) for f in data["frames"]])
    origin = raw[0]
    frames = [{"index": i, "pts_us": value - origin} for i, value in enumerate(raw)]
    if before != identity(source):
        raise ValueError("ACTION_SOURCE_CHANGED_DURING_PROBE")
    row = {"schema": "action-source-pts-v1", "source_identity": before,
           "stream": stream, "timestamp_origin_us": origin, "frames": frames,
           "source_end_us": frames[-1]["pts_us"] + raw[-1] - raw[-2]}
    _save(path, row)
    return row


def showinfo_timestamps(stderr: str, *, time_base: Fraction | None = None) -> list[Fraction]:
    """Read decoder PTS on the reporting filter's clock, in output order."""
    clocks = {}
    timestamps = []
    for instance, message in re.findall(r"\[(Parsed_showinfo_[^\]]+)\]\s*([^\r\n]*)", stderr):
        if message.startswith("config in time_base:"):
            clock = re.match(r"config in time_base:\s*([1-9]\d*/[1-9]\d*)\s*,", message)
            if not clock:
                return []
            clocks[instance] = Fraction(clock[1])
            if time_base is not None and clocks[instance] != time_base:
                return []
        elif message.startswith("n:"):
            frame = re.match(r"n:\s*(\d+)\s+pts:\s*(-?\d+)\s", message)
            if not frame or instance not in clocks or int(frame[1]) != len(timestamps):
                return []
            timestamps.append(int(frame[2]) * clocks[instance])
    return timestamps


def extract(source: str | Path, metadata: dict, indices: list[int], directory: Path, *, ffmpeg="ffmpeg", width: int | None = 360) -> list[dict]:
    """Select decoder frame indices and verify the observed PTS, never relabel requested times."""
    if metadata["source_identity"] != identity(source):
        raise ValueError("ACTION_SOURCE_IDENTITY_CHANGED")
    if width is not None and (type(width) is not int or width < 32 or width % 2):
        raise ValueError("ACTION_EXTRACTION_WIDTH_INVALID")
    if (not isinstance(indices, list) or not indices
            or any(type(i) is not int or not 0 <= i < len(metadata["frames"]) for i in indices)
            or indices != sorted(set(indices))):
        raise ValueError("ACTION_FRAME_INDICES_INVALID")
    clock = [metadata["timestamp_origin_us"] + frame["pts_us"] for frame in metadata["frames"]]
    root = Path(directory) / ("frames-" + _key([metadata["source_identity"], width, "source-index-v2", clock]))
    root.mkdir(parents=True, exist_ok=True)
    rows = [dict(metadata["frames"][i], path=str(root / f"{i:06d}.jpg")) for i in indices]
    missing = [row for row in rows if not Path(row["path"]).is_file() or not Path(row["path"]).stat().st_size]
    if missing:
        import tempfile
        selected = "+".join("eq(n\\,%d)" % r["index"] for r in missing)
        filters = [f"select='{selected}'"]
        if width is not None:
            filters.append(f"scale={width}:-2")
        filters.append("showinfo")
        with tempfile.TemporaryDirectory(prefix="extract-", dir=root) as temp:
            pattern = str(Path(temp) / "%06d.jpg")
            with media_slot(timeout=600) as handle:
                if not handle.acquired:
                    raise ValueError("ACTION_MEDIA_SLOT_TIMEOUT")
                proc = run_ffmpeg_decode([ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-copyts", "-i", str(source),
                    "-an", "-vf", ",".join(filters), "-fps_mode", "vfr",
                    "-frames:v", str(len(missing)), "-q:v", "2", "-y", pattern],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            paths = sorted(Path(temp).glob("*.jpg"))
            observed = showinfo_timestamps(proc.stderr or "")
            if (proc.returncode or len(paths) != len(missing) or len(observed) != len(missing)
                    or any(path.stat().st_size == 0 for path in paths)):
                raise ValueError("ACTION_FRAME_EXTRACTION_INCOMPLETE")
            if any(abs(round(pts * 1_000_000) - metadata["timestamp_origin_us"] - row["pts_us"]) > 10
                   for row, pts in zip(missing, observed)):
                raise ValueError("ACTION_FRAME_PTS_MISMATCH")
            for row, path in zip(missing, paths):
                path.replace(row["path"])
    if metadata["source_identity"] != identity(source):
        raise ValueError("ACTION_SOURCE_CHANGED_DURING_EXTRACTION")
    return rows


def sample_window(source, requested, start, end, directory, *, ffmpeg, ffprobe):
    """Return distinct decoded source images at or after the requested instants, inside the cut."""
    metadata = probe(source, directory, ffprobe=ffprobe)
    pts = [frame["pts_us"] for frame in metadata["frames"]]
    lo, hi = bisect_left(pts, round(start * 1_000_000)), bisect_left(pts, round(end * 1_000_000))
    indices = {bisect_left(pts, round(t * 1_000_000), lo, hi) for t in requested}
    indices.discard(hi)
    if not indices:
        raise ValueError("ACTION_WINDOW_HAS_NO_SOURCE_FRAME")
    rows = extract(source, metadata, sorted(indices), directory, ffmpeg=ffmpeg, width=None)
    return [{"path": row["path"], "timestamp": row["pts_us"] / 1_000_000} for row in rows]


def motion_cues(frames: list[dict]) -> dict:
    """Measure background-compensated ROI motion; this is never semantic proof."""
    import cv2
    import numpy as np
    rows, previous = [], None
    for frame in frames:
        encoded = np.fromfile(frame["path"], dtype=np.uint8)
        image = cv2.imdecode(encoded, cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise ValueError("ACTION_FRAME_UNREADABLE")
        image = cv2.resize(image, (144, 256))
        if previous is not None:
            flow = cv2.calcOpticalFlowFarneback(previous, image, None, .5, 3, 15, 3, 5, 1.2, 0)
            background = np.concatenate((flow[:40].reshape(-1, 2), flow[-25:].reshape(-1, 2)))
            camera = np.median(background, axis=0)
            region = (flow - camera)[45:225, 15:130]
            magnitude = np.linalg.norm(region, axis=2)
            rows.append({"index": frame["index"], "pts_us": frame["pts_us"],
                         "motion_q75": float(np.quantile(magnitude, .75)),
                         "motion_q90": float(np.quantile(magnitude, .9)),
                         "camera_magnitude": float(np.linalg.norm(camera))})
        previous = image
    return {"semantic_evidence": False, "method": "ROI_Farneback_background_median", "rows": rows}


def detail_windows(cues: dict, *, margin_us: int = 200000, width_us: int = 700000) -> dict:
    """Suggest two bounded review regions; motion never labels an action or its result."""
    rows = cues.get("rows")
    if not isinstance(rows, list) or not rows or margin_us < 0 or width_us <= 0:
        raise ValueError("ACTION_MOTION_CUES_INVALID")
    values = sorted(r["motion_q90"] for r in rows)
    threshold = max(.5, values[len(values) // 2] * .7)
    active = [r for r in rows if r["motion_q90"] >= threshold]
    if not active:
        return {"semantic_evidence": False, "windows": [], "threshold": threshold}
    low, high = rows[0]["pts_us"], rows[-1]["pts_us"]
    start, end = active[0]["pts_us"], active[-1]["pts_us"]
    windows = [{"purpose": "motion_onset_detail", "start_us": max(low, start - margin_us),
                "end_us": min(high, start - margin_us + width_us)},
               {"purpose": "motion_offset_detail", "start_us": max(low, end + margin_us - width_us),
                "end_us": min(high, end + margin_us)}]
    return {"semantic_evidence": False, "threshold": threshold, "windows": windows,
            "active_start_us": start, "active_end_us": end}
