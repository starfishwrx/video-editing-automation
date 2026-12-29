"""Replayable visual and audio timing evidence from the actual draft."""
from __future__ import annotations

import io
import hashlib
import math
import os
from pathlib import Path
import subprocess

from . import catalog_cut_qc as cut


def audio_levels(draft: Path) -> dict:
    import numpy as np

    timeline = cut.draft_documents.timeline(draft)
    files = {m["id"]: m.get("path") for m in timeline["materials"]["audios"]}
    levels = {}
    for track in timeline["tracks"]:
        if track["type"] != "audio" or not track.get("segments"):
            continue
        name = track.get("name")
        if name not in {"Narration", "BGM"} or name in levels or len(track["segments"]) != 1:
            raise ValueError("QC_AUDIO_LAYOUT")
        segment = track["segments"][0]
        start, end = cut._interval(segment, "target_timerange")
        source = cut._interval(segment, "source_timerange")
        volume = float(segment.get("volume", 0))
        if start or source != (start, end) or not (math.isfinite(volume) and volume > 0):
            raise ValueError("QC_AUDIO_RANGE")
        cmd = [os.getenv("JY_FFMPEG") or "ffmpeg", "-v", "error", "-nostdin", "-i", files[segment["material_id"]],
               "-t", f"{end/1e6:.6f}", "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"]
        raw = subprocess.run(cmd, capture_output=True, check=True, timeout=cut._media_timeout(60)).stdout
        samples = np.frombuffer(raw, dtype="<f4") * volume
        if (abs(samples.size - end * .008) > 270 or not np.all(np.isfinite(samples))
                or not np.any(samples)):
            raise ValueError("QC_AUDIO_INCOMPLETE")
        rms = np.sqrt(np.mean(np.pad(samples, (0, -samples.size % 800)).reshape(-1, 800)**2, axis=1))
        levels[name] = {"end_us": end, "dbfs_100ms": np.rint(20*np.log10(rms.clip(min=1e-5))).astype(int).tolist()}
    if set(levels) != {"Narration", "BGM"}:
        raise ValueError("QC_AUDIO_MISSING")
    return levels


def scopes(current, task):
    cues = current["sentences"]
    for pos, cue in enumerate(cues):
        start = cue["start"] if pos else 0
        end = cues[pos+1]["start"] if pos+1 < len(cues) else current["cuts"][-1]["end"]
        if end < cue["end"]:
            raise ValueError("QC_CAPTION_OUTSIDE_VIDEO")
        approved = cut.sentence_visuals.approved(task, cue["index"], cue["text"])
        yield {"kind": "sentence", "indices": [cue["index"]], "texts": [cue["text"]],
               "start": start, "end": end, "caption_us": [cue["start"], cue["end"]],
               "windows": cut._windows(current["cuts"], start, end),
               "approved": approved["show"] if approved else None}


def render(directory, scope, *, verify):
    path = directory / f'{scope["indices"][0]}.mp4'
    aligned = path.with_suffix(".aligned.mp4")
    if not verify:
        try:
            return cut._ensure_render(scope, directory, path)
        except ValueError as exc:
            if str(exc) not in {"CUT_FRAME_COVERAGE_INCOMPLETE", "CUT_DURATION_MISMATCH",
                                "CUT_SOURCE_WINDOW_FRAME_COVERAGE_INCOMPLETE"}:
                raise
    if not verify or aligned.exists():
        # Explicit EDLs can accumulate rounding errors across shots. Re-render
        # with the existing cumulative frame clock, retaining the same windows.
        path = aligned
        scope["windows"] = [dict(w, source_clock="planned-presentation-times-v1") for w in scope["windows"]]
    if verify:
        proof = cut._read(path.with_suffix(".render.json"))
        if not cut._render_proof_valid(scope, path, proof):
            raise ValueError("QC_CUT_CHANGED")
    else:
        proof = cut._ensure_render(scope, directory, path)
    return proof


def sheets(directory, scope, proof, dense, *, verify):
    import cv2
    from PIL import Image, ImageDraw

    cue = scope["indices"][0]
    path = directory / f"{cue}.mp4"
    if path.with_suffix(".aligned.mp4").is_file():
        path = path.with_suffix(".aligned.mp4")
    fps, count = proof["output"]["fps"], proof["output"]["frames"]
    native = dense == "native"
    frames = set(range(0, count, 1 if native else 2 if dense else 6)) | {count - 1}
    for window in scope["windows"]:
        for bound in ("target_start", "target_end"):
            edge = round((window[bound] - scope["start"]) * fps / 1e6)
            frames.update(i for i in (edge - 1, edge) if 0 <= i < count)
    selected = sorted(frames)
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    images, frame_ids = {}, []
    ordinal = 0
    width, height = (216, 384) if native else (396, 704) if dense else (270, 480)
    columns, rows_per_sheet = (6, 5) if native else (4, 3)
    per_sheet = columns * rows_per_sheet
    try:
        for pos in range(count):
            cut._media_timeout(60)
            ok, frame = capture.read()
            if not ok:
                raise ValueError("QC_FRAME_DECODE_FAILED")
            if pos not in frames:
                continue
            if native:
                frame_ids.append(hashlib.sha256(frame.tobytes()).hexdigest())
            if not images or ordinal % per_sheet == 0:
                rows = min(rows_per_sheet, math.ceil((len(frames) - len(images)*per_sheet)/columns))
                sheet = Image.new("RGB", (columns*width, (height+26)*rows))
                draw = ImageDraw.Draw(sheet)
                mode = "native" if native else "zoom" if dense else "base"
                images[f"{cue}-{mode}-{len(images)}.jpg"] = sheet
            x = ordinal % columns * width
            y = ordinal % per_sheet // columns * (height+26)
            img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            sheet.paste(img.resize((width, height), Image.Resampling.LANCZOS), (x, y+26))
            seconds = scope["start"]/1e6 + pos/fps
            draw.text((x+3, y+2), f"S{cue}  F{pos}  {seconds:.3f}s", fill="white", font_size=19)
            ordinal += 1
    finally:
        capture.release()
    hashes = {}
    for name, sheet in images.items():
        data = io.BytesIO()
        sheet.save(data, format="JPEG", quality=92)
        output = directory / name
        if verify:
            if output.read_bytes() != data.getvalue():
                raise ValueError("QC_SHEET_CHANGED")
        else:
            cut._keep_bytes(output, data.getvalue())
        hashes[name] = cut._file_hash(output)
    result = {"index": cue, "frames": selected, "fps": fps, "images": hashes}
    if native:
        result["frame_ids"] = frame_ids
    return result
