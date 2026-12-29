from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Optional
import hashlib
import uuid
import wave

from ..media.probe import probe_media
from ..runtime.file_safety import file_lock

SAMPLE_RATE = 48000
NORMALIZATION_VERSION = "narration-48k-pcm-v1"


def normalized_path(src: Path, directory: Path, *, target_lufs: float = -16.0,
                    tp_limit_db: float = -1.5, max_gain_db: float = 24.0) -> Path:
    src = Path(src).resolve(strict=True)
    stat = src.stat()
    identity = [str(src), stat.st_size, stat.st_mtime_ns, NORMALIZATION_VERSION,
                SAMPLE_RATE, "pcm_s16le", target_lufs, tp_limit_db, max_gain_db]
    key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:20]
    return Path(directory) / f"{src.stem}-{key}.wav"


def _audio_facts(path: Path, ffprobe: str) -> dict:
    facts = probe_media(path, ffprobe=ffprobe)
    audio = next((s for s in facts["streams"] if s.get("codec_type") == "audio"), None)
    if not audio or any(s.get("codec_type") == "video" for s in facts["streams"]):
        raise ValueError("NARRATION_AUDIO_ONLY_REQUIRED")
    if path.suffix.lower() == ".wav" and str(audio.get("codec_name", "")).startswith("pcm_"):
        try:
            with wave.open(str(path), "rb") as stream:
                remaining = stream.getnframes()
                frame_bytes = stream.getnchannels() * stream.getsampwidth()
                while remaining:
                    count = min(remaining, 65536)
                    if len(stream.readframes(count)) != count * frame_bytes:
                        raise ValueError("NARRATION_PCM_DATA_TRUNCATED")
                    remaining -= count
        except wave.Error as exc:
            raise ValueError("NARRATION_PCM_FORMAT_INVALID") from exc
    return {**facts, "sample_rate": int(audio.get("sample_rate") or 0),
            "channels": int(audio.get("channels") or 0)}


def _samples(duration_us: int) -> int:
    return (duration_us * SAMPLE_RATE + 500_000) // 1_000_000

TARGET_LUFS = -16.0
TP_LIMIT_DB = -1.5
MAX_GAIN_DB = 24.0
MIN_INPUT_LUFS = -50.0


def _loudnorm_summary(ffmpeg: str, src: Path) -> Optional[dict]:
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(src),
         "-af", "loudnorm=print_format=json", "-f", "null", "-"],
        capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def measure_integrated_lufs(ffmpeg: str, src: Path) -> Optional[float]:
    summary = _loudnorm_summary(ffmpeg, src)
    if not summary:
        return None
    try:
        return float(summary["input_i"])
    except (KeyError, TypeError, ValueError):
        return None


def normalize_narration(src: Path, dst: Path, *, ffmpeg: str = "ffmpeg",
                        ffprobe: str = "ffprobe",
                        target_lufs: float = TARGET_LUFS,
                        tp_limit_db: float = TP_LIMIT_DB,
                        max_gain_db: float = MAX_GAIN_DB) -> dict:
    with file_lock(dst, timeout=600):
        return _normalize_narration(src, dst, ffmpeg=ffmpeg, ffprobe=ffprobe,
            target_lufs=target_lufs, tp_limit_db=tp_limit_db, max_gain_db=max_gain_db)


def _normalize_narration(src: Path, dst: Path, *, ffmpeg: str, ffprobe: str,
                         target_lufs: float, tp_limit_db: float, max_gain_db: float) -> dict:
    src = Path(src)
    dst = Path(dst)
    detail: dict = {"src": str(src), "dst": str(dst),
                    "target_lufs": target_lufs, "tp_limit_db": tp_limit_db,
                    "processing_version": NORMALIZATION_VERSION, "sample_rate": SAMPLE_RATE}
    source = _audio_facts(src, ffprobe)
    expected_samples = _samples(source["duration_us"])
    if dst.exists() and dst.stat().st_size > 0:
        try:
            cached = _audio_facts(dst, ffprobe)
            if (cached["sample_rate"] == SAMPLE_RATE and cached["channels"] == 2
                    and _samples(cached["duration_us"]) == expected_samples):
                detail.update(reused=True, out_lufs=measure_integrated_lufs(ffmpeg, dst),
                              output_duration_us=cached["duration_us"], sample_count=expected_samples)
                return detail
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    summary = _loudnorm_summary(ffmpeg, src)
    if not summary:
        detail["skipped"] = "measure_failed"
        return detail
    try:
        in_lufs = float(summary["input_i"])
        in_tp = float(summary["input_tp"])
    except (KeyError, TypeError, ValueError):
        detail["skipped"] = "measure_unparsable"
        return detail
    detail.update(in_lufs=in_lufs, in_tp=in_tp)
    if in_lufs <= MIN_INPUT_LUFS:
        detail["skipped"] = "below_floor"
        return detail

    gain_db = min(target_lufs - in_lufs, max_gain_db)
    limit = 10 ** (tp_limit_db / 20.0)
    dst.parent.mkdir(parents=True, exist_ok=True)
    af = f"volume={gain_db:.3f}dB,alimiter=limit={limit:.6f}:level=disabled"
    src_duration = source["duration_us"] / 1_000_000
    if src_duration:
        af += f",aresample={SAMPLE_RATE},apad=whole_len={expected_samples},atrim=end_sample={expected_samples}"
        detail["pinned_duration_s"] = round(src_duration, 6)
        FADE_IN_S, FADE_OUT_S = 0.020, 0.030
        out_start = max(0.0, src_duration - FADE_OUT_S)
        af += f",afade=t=in:st=0:d={FADE_IN_S},afade=t=out:st={out_start:.6f}:d={FADE_OUT_S}"
        detail["fade_in_s"] = FADE_IN_S
        detail["fade_out_s"] = FADE_OUT_S
    codec = ["-c:a", "pcm_s16le"] if dst.suffix.lower() == ".wav" else ["-c:a", "aac", "-b:a", "192k"]
    temporary = dst.with_name(f".{dst.stem}-{uuid.uuid4().hex}{dst.suffix}")
    try:
        proc = subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             "-af", af, *codec, "-ar", str(SAMPLE_RATE), "-ac", "2", str(temporary)],
            capture_output=True, text=True)
        if proc.returncode != 0 or not temporary.is_file():
            detail.update(skipped="encode_failed", stderr=(proc.stderr or "")[-400:])
            return detail
        actual = _audio_facts(temporary, ffprobe)
        if (actual["sample_rate"] != SAMPLE_RATE or actual["channels"] != 2
                or _samples(actual["duration_us"]) != expected_samples):
            raise ValueError("NARRATION_NORMALIZATION_FORMAT_OR_LENGTH_CHANGED")
        stat = src.stat()
        if (stat.st_size, stat.st_mtime_ns) != (source["size"], source["mtime_ns"]):
            raise ValueError("NARRATION_SOURCE_CHANGED_DURING_NORMALIZATION")
        detail.update(gain_db=round(gain_db, 3), out_lufs=measure_integrated_lufs(ffmpeg, temporary),
            output_duration_us=actual["duration_us"], sample_count=expected_samples,
            out_duration_s=actual["duration_us"] / 1_000_000,
            duration_delta_ms=(actual["duration_us"] - source["duration_us"]) / 1000)
        temporary.replace(dst)
        return detail
    finally:
        temporary.unlink(missing_ok=True)
