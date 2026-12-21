from __future__ import annotations

import json
from array import array
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import wave

from tools.acceptance import evaluation as pe
from tools.acceptance.catalog_cut_qc import SCHEMA as QC_VERSION


_MEDIA_WORKERS = 4
VIDEO_EXTENSIONS = (".mp4", ".mov", ".m4v", ".avi", ".mkv")
_MEDIA_SLOTS = threading.BoundedSemaphore(_MEDIA_WORKERS)


class _MediaCommands:
    def __init__(self):
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._children = set()

    def read(self, args, **options):
        with self._lock:
            if self.cancelled.is_set():
                raise CancelledError()
            child = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
            self._children.add(child)
        try:
            with child:
                try:
                    stdout, stderr = child.communicate(timeout=45)
                except subprocess.TimeoutExpired as exc:
                    child.kill()
                    exc.output, exc.stderr = child.communicate()
                    raise
                if child.returncode:
                    raise subprocess.CalledProcessError(child.returncode, args, stdout, stderr)
                return stdout
        finally:
            with self._lock:
                self._children.discard(child)

    def cancel(self):
        with self._lock:
            self.cancelled.set()
            for child in self._children:
                if child.poll() is None:
                    child.kill()


def _ordered_media_results(fn, items):
    commands = _MediaCommands()

    def run(item):
        while not _MEDIA_SLOTS.acquire(timeout=0.1):
            if commands.cancelled.is_set():
                raise CancelledError()
        try:
            if commands.cancelled.is_set():
                raise CancelledError()
            return fn(item, commands)
        finally:
            _MEDIA_SLOTS.release()

    items = iter(items)
    pool = ThreadPoolExecutor(max_workers=_MEDIA_WORKERS)
    try:
        pending = deque()
        for item in items:
            pending.append(pool.submit(run, item))
            if len(pending) == _MEDIA_WORKERS:
                break
        while pending:
            yield pending.popleft().result()
            try:
                item = next(items)
            except StopIteration:
                continue
            pending.append(pool.submit(run, item))
    finally:
        try:
            commands.cancel()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)


def is_catalog(task: dict) -> bool:
    return "catalog_draft" in task


def _absolute_file(raw, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("CATALOG_" + label + "_REQUIRED")
    path = Path(raw)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("CATALOG_" + label + "_NOT_READABLE")
    return path.resolve(strict=True)


def spec(task: dict) -> tuple[Path | None, Path, dict]:
    value = task.get("catalog_draft")
    if not isinstance(value, dict):
        raise ValueError("CATALOG_DRAFT_OBJECT_REQUIRED")
    mode = str(task.get("delivery_mode") or "preview").lower()
    if mode != "formal" and not (mode == "preview" and "plan" in value and "draft" not in value):
        raise ValueError("CATALOG_FORMAL_MODE_REQUIRED")
    if int(task.get("count") or 1) != 1 or not str(task.get("script") or "").strip():
        raise ValueError("CATALOG_ONE_DRAFT_AND_SCRIPT_REQUIRED")
    raw = value.get("draft")
    source = None
    if "draft" in value:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("CATALOG_DRAFT_NOT_READABLE")
        source = Path(raw)
        if not source.is_absolute() or source.is_symlink() or not source.is_dir():
            raise ValueError("CATALOG_DRAFT_NOT_READABLE")
        source = source.resolve(strict=True)
    edl = _absolute_file(value.get("edl"), "EDL")
    timeline = pe.read(edl)
    if (str(timeline.get("task_id") or "") != str(task.get("task_id") or task.get("record_id") or "")
            or str(timeline.get("record_id") or "") != str(task.get("record_id") or "")):
        raise ValueError("CATALOG_EDL_TASK_ID_MISMATCH")
    for key in ("shots", "subtitles"):
        if not isinstance(timeline.get(key), list) or not timeline[key] or not all(isinstance(row, dict) for row in timeline[key]):
            raise ValueError("CATALOG_EDL_" + key.upper() + "_REQUIRED")
    if not isinstance(timeline.get("voice"), dict) or not isinstance(timeline.get("music"), dict):
        raise ValueError("CATALOG_EDL_VOICE_AND_BGM_REQUIRED")
    return source, edl, timeline


def _integer(row: dict, key: str, *, positive: bool = False) -> int:
    value = row.get(key)
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError("CATALOG_EDL_INVALID_" + key.upper())
    return value


def _normalize_text(value: object) -> str:
    value = unicodedata.normalize("NFKC", str(value or ""))
    return "".join(c for c in value if c == "%" or (not c.isspace() and not unicodedata.category(c).startswith("P")))


def _media_probe(path: Path, kind: str, ffprobe: str, commands: _MediaCommands | None = None,
                 *, material_sizes=None) -> int:
    if commands is None:
        commands = _MediaCommands()
    output = commands.read([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                           text=True, encoding="utf-8", errors="replace")
    payload = json.loads(output)
    streams = [s for s in payload.get("streams", []) if s.get("codec_type") == kind]
    if not streams:
        raise ValueError("CATALOG_MEDIA_STREAM_MISSING:" + str(path))
    if material_sizes:
        from orchestrator.media.source_normalization import display_size
        stream = streams[0]
        expected = display_size(stream)
        if expected != (stream["width"], stream["height"]) and material_sizes != {expected}:
            raise ValueError("CATALOG_ROTATED_MATERIAL_SIZE_MISMATCH:" + str(path))
    duration = streams[0].get("duration")
    if not duration and kind == "video":
        from tools.acceptance.catalog_cut_qc import _source_timing
        duration = _source_timing(str(path), pe.file_hash(path), ffprobe).duration
    if not duration:
        duration = (payload.get("format") or {}).get("duration")
    duration = float(duration)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("CATALOG_MEDIA_DURATION_INVALID:" + str(path))
    return round(duration * 1_000_000)


def full_video_source(path: Path, ffprobe: str) -> Path:
    from orchestrator.media.source_normalization import legacy_rotation_supported, normalize_video

    work = Path(os.environ.get("JY_WORK_ROOT") or Path(tempfile.gettempdir()) / "jy-catalog")
    try:
        result = normalize_video(path, work / ".cache" / "upright-sources",
                                 ffmpeg=os.environ.get("FFMPEG_BIN") or "ffmpeg", ffprobe=ffprobe)
    except ValueError as exc:
        if legacy_rotation_supported(str(exc)):
            return path
        raise
    return Path(result["prepared"]["path"])


def selected_inputs(task: dict) -> list[Path]:
    _, edl, data = spec(task)
    paths = [edl]
    paths.extend(_absolute_file(cue["audio"], "TTS") for cue in task["catalog_draft"].get("plan", [])
                 if "audio" in cue)
    paths.extend(_absolute_file(row.get("source"), "SHOT_SOURCE") for row in data["shots"])
    paths.extend(_absolute_file(data[key].get("file"), key.upper()) for key in ("voice", "music"))
    provenance = data.get("provenance") or {}
    timing = _absolute_file(provenance.get("narration_timing"), "NARRATION_TIMING")
    bgm = _absolute_file(provenance.get("bgm_receipt"), "BGM_RECEIPT")
    timing_data = pe.read(timing)
    paths.extend([timing, bgm, _absolute_file(timing_data.get("full_audio"), "FULL_NARRATION")])
    if timing_data.get("original_timing"):
        paths.append(_absolute_file(timing_data["original_timing"], "ORIGINAL_TIMING"))
    for row in timing_data.get("rows") or []:
        if row.get("tts_path"):
            paths.append(_absolute_file(row["tts_path"], "TTS"))
        if timing_data.get("schema") == "verified-narration-binding-v1":
            paths.extend((_absolute_file(row.get("raw_sami"), "RAW_TTS"),
                          _absolute_file(row.get("backend_marker"), "TTS_BACKEND")))
    return list(dict.fromkeys(paths))


def _audio_identity(task: dict, edl: dict) -> None:
    from orchestrator.audio.voice_catalog import resolve_voice
    provenance = edl.get("provenance") or {}
    timing = pe.read(_absolute_file(provenance.get("narration_timing"), "NARRATION_TIMING"))
    bgm = pe.read(_absolute_file(provenance.get("bgm_receipt"), "BGM_RECEIPT"))
    voice = _absolute_file(edl["voice"].get("file"), "VOICE")
    full_audio = _absolute_file(timing.get("full_audio"), "FULL_NARRATION")
    preset = resolve_voice(task.get("voice"))
    tempo = preset.speed or 1
    if "plan" in task.get("catalog_draft", {}):
        from tools.edit_plan import speech_manifest
        tempo = speech_manifest(task)["voice_tempo"]
    if (not str(task.get("voice") or "").strip() or provenance.get("voice_request") != task.get("voice")
            or timing.get("voice_original") != task.get("voice")
            or timing.get("voice_id") != provenance.get("voice_sami")
            or timing.get("tempo") != provenance.get("voice_tempo")
            or timing.get("voice_id") != preset.sami
            or not math.isclose(float(timing.get("tempo") or 0), float(tempo), abs_tol=1e-9)
            or pe.file_hash(voice) != provenance.get("voice_sha256")
            or pe.file_hash(full_audio) != timing.get("full_audio_sha256")):
        raise ValueError("CATALOG_VOICE_IDENTITY_MISMATCH")
    rows = timing.get("rows") or []
    subtitles = edl["subtitles"]
    if len(rows) != len(subtitles):
        raise ValueError("CATALOG_NARRATION_SEGMENT_COUNT_MISMATCH")
    for row, cue in zip(rows, subtitles):
        if (_normalize_text(row.get("text")) != _normalize_text(cue.get("text"))
                or row.get("start_us") != cue.get("start_us")
                or row.get("end_us") != cue.get("start_us") + cue.get("duration_us")):
            raise ValueError("CATALOG_NARRATION_CUE_MISMATCH")
    if timing.get("schema") == "verified-narration-binding-v1":
        _verify_narration_binding(task, timing, full_audio, preset)
    else:
        with wave.open(str(full_audio), "rb") as stream:
            expected_audio = stream.readframes(stream.getnframes())
            params = (stream.getnchannels(), stream.getsampwidth(), stream.getframerate())
        actual_parts = []
        for row in rows:
            source = _absolute_file(row.get("tts_path"), "TTS")
            if pe.file_hash(source) != row.get("audio_sha256"):
                raise ValueError("CATALOG_NARRATION_SEGMENT_HASH_MISMATCH")
            with wave.open(str(source), "rb") as stream:
                if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != params:
                    raise ValueError("CATALOG_NARRATION_SEGMENT_FORMAT_MISMATCH")
                actual_parts.append(stream.readframes(stream.getnframes()))
        if b"".join(actual_parts) != expected_audio:
            raise ValueError("CATALOG_NARRATION_SEGMENT_CONTENT_MISMATCH")
    with wave.open(str(voice), "rb") as actual, wave.open(str(full_audio), "rb") as expected:
        if ((actual.getnchannels(), actual.getsampwidth(), actual.getframerate(), actual.getcomptype()) !=
                (expected.getnchannels(), expected.getsampwidth(), expected.getframerate(), expected.getcomptype())
                or actual.getnframes() < expected.getnframes()
                or actual.getnframes() - expected.getnframes() > math.ceil(actual.getframerate() / edl["fps"])):
            raise ValueError("CATALOG_NARRATION_AUDIO_FORMAT_MISMATCH")
        remaining = expected.getnframes()
        while remaining:
            count = min(remaining, 65536)
            if actual.readframes(count) != expected.readframes(count):
                raise ValueError("CATALOG_NARRATION_AUDIO_CONTENT_MISMATCH")
            remaining -= count
        if any(actual.readframes(actual.getnframes() - expected.getnframes())):
            raise ValueError("CATALOG_NARRATION_PADDING_NOT_SILENT")
    if (bgm.get("status") != "BGM_PREPARED"
            or str(bgm.get("task_id") or "") != str(task.get("task_id") or task.get("record_id") or "")
            or not bgm.get("selected")
            or not _same_file(_absolute_file(bgm.get("path"), "BGM_RECEIPT_MEDIA"),
                              _absolute_file(edl["music"].get("file"), "MUSIC"))
            or bgm.get("event_duration_us") != edl["music"].get("duration_us")):
        raise ValueError("CATALOG_BGM_IDENTITY_MISMATCH")
    requested = task.get("bgm")
    if requested:
        from tools.queueing.contracts import meeting_bgm_spec
        wanted = meeting_bgm_spec(requested, base_dir=Path(__file__).resolve().parents[2])
        if wanted.get("music_id") and str(wanted["music_id"]) != str(bgm["selected"].get("music_id") or ""):
            raise ValueError("CATALOG_BGM_REQUEST_MISMATCH")
        if wanted.get("path") and not _same_file(_absolute_file(wanted["path"], "REQUESTED_BGM"),
                                                 _absolute_file(bgm.get("source"), "BGM_SOURCE")):
            raise ValueError("CATALOG_BGM_REQUEST_MISMATCH")


def _verify_narration_binding(task: dict, timing: dict, full_audio: Path, preset) -> None:
    from orchestrator.audio import voice_tts
    if str(timing.get("task_id") or "") != str(task.get("task_id") or task.get("record_id") or ""):
        raise ValueError("CATALOG_NARRATION_TASK_MISMATCH")
    with wave.open(str(full_audio), "rb") as stream:
        if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (1, 2, 48000):
            raise ValueError("CATALOG_NARRATION_FORMAT_UNSUPPORTED")
        expected = stream.readframes(stream.getnframes())
    ffmpeg = os.environ.get("FFMPEG_BIN") or "ffmpeg"

    def decode_row(row, commands):
        raw = _absolute_file(row.get("raw_sami"), "RAW_TTS")
        processed = _absolute_file(row.get("tts_path"), "TTS")
        backend = _absolute_file(row.get("backend_marker"), "TTS_BACKEND")
        count = round(row["end_us"] * 48000 / 1_000_000) - round(row["start_us"] * 48000 / 1_000_000)
        if (raw.name != voice_tts._cache_name(row["text"], preset.sami)
                or backend != Path(str(raw) + ".backend") or backend.read_text(encoding="utf-8-sig").strip() != "sami"
                or not any(processed == voice_tts._post_name(raw, float(timing["tempo"]), 25, flag)
                           for flag in (True, False))
                or pe.file_hash(raw) != row.get("raw_sha256") or pe.file_hash(processed) != row.get("tts_sha256")
                or row.get("pcm_sample_count") != count or row.get("pcm_match") != "EXACT"):
            raise ValueError("CATALOG_NARRATION_TTS_PROVENANCE_INVALID")
        pcm = commands.read([ffmpeg, "-v", "error", "-nostdin", "-i", str(processed), "-ac", "1", "-ar", "48000",
                             "-f", "s16le", "-"])
        return count, pcm

    offset = 0
    with closing(_ordered_media_results(decode_row, timing["rows"])) as results:
        for count, pcm in results:
            samples = array("h")
            samples.frombytes(pcm)
            try:
                low = next(i for i, sample in enumerate(samples) if abs(sample) >= 104)
                high = len(samples) - next(i for i, sample in enumerate(reversed(samples)) if abs(sample) >= 104)
                trimmed = samples[max(0, low - 480):high + 480].tobytes()
            except StopIteration:
                trimmed = b""
            direct = pcm[:2 * count].ljust(2 * count, b"\x00") if abs(len(samples) - count) <= 1200 else b""
            expected_chunk = expected[offset:offset + 2 * count]
            if len(expected_chunk) != 2 * count or expected_chunk not in (trimmed, direct):
                raise ValueError("CATALOG_NARRATION_TTS_PCM_MISMATCH")
            offset += 2 * count
    if offset != len(expected):
        raise ValueError("CATALOG_NARRATION_TTS_LENGTH_MISMATCH")


def _same_file(left: Path, right: Path) -> bool:
    return left == right or pe.file_hash(left) == pe.file_hash(right)


def validate_package(draft: Path) -> dict:
    from tools.acceptance.task_review import validate_draft_package

    return validate_draft_package(draft, video_extensions=VIDEO_EXTENSIONS)


def windows_check(task: dict, draft: Path, *, ffprobe: str | None = None) -> dict:
    from tools.native_drafts import timeline as read_timeline
    from orchestrator.quality.draft_safety import post_write_validate

    supplied_draft, _, edl = spec(task)
    selected_inputs(task)
    _audio_identity(task, edl)
    draft = Path(draft).resolve(strict=True)
    actual = read_timeline(draft)
    total = _integer(edl, "duration_us", positive=True)
    fps = _integer(edl, "fps", positive=True)
    width, height = _integer(edl, "width", positive=True), _integer(edl, "height", positive=True)
    if fps != 30 or actual.get("duration") != total or int(actual.get("fps") or 0) != fps:
        raise ValueError("CATALOG_DRAFT_DURATION_OR_FPS_MISMATCH")
    canvas = actual.get("canvas_config") or {}
    if (canvas.get("width"), canvas.get("height")) != (width, height):
        raise ValueError("CATALOG_DRAFT_CANVAS_MISMATCH")
    if _normalize_text("".join(str(row.get("text") or "") for row in edl["subtitles"])) != _normalize_text(task["script"]):
        raise ValueError("CATALOG_SUBTITLES_SCRIPT_MISMATCH")
    tracks = actual.get("tracks") or []
    def named(name, kind):
        found = [row for row in tracks if row.get("name") == name and row.get("type") == kind]
        if len(found) != 1:
            raise ValueError("CATALOG_REQUIRED_TRACK_MISSING_OR_DUPLICATE:" + name)
        return found[0].get("segments") or []
    video, narration, music = named("Video", "video"), named("Narration", "audio"), named("BGM", "audio")
    if len(video) != len(edl["shots"]) or len(narration) != 1 or len(music) != 1:
        raise ValueError("CATALOG_TRACK_COUNT_MISMATCH")
    mats = actual.get("materials") or {}
    by_id = {str(row.get("id")): row for kind in ("videos", "audios")
             for row in mats.get(kind, []) if isinstance(row, dict)}
    ffprobe = ffprobe or os.environ.get("FFPROBE_BIN") or "ffprobe"
    probes = {}
    windows = []
    source_files = {}
    material_lengths = []
    material_sizes = {}
    tolerance = math.ceil(1_000_000 / fps)
    def verify_media(segment, row, source_key, kind, begin, length):
        original = _absolute_file(row.get(source_key), kind.upper())
        if kind == "video" and supplied_draft is None:
            if original not in source_files:
                source_files[original] = full_video_source(original, ffprobe)
            original = source_files[original]
        material = by_id.get(str(segment.get("material_id"))) or {}
        observed = _absolute_file(material.get("path"), "DRAFT_MEDIA")
        if not _same_file(original, observed):
            raise ValueError("CATALOG_DRAFT_MEDIA_MISMATCH:" + str(observed))
        target = segment.get("target_timerange") or {}
        source = segment.get("source_timerange") or {}
        start = _integer(row, "start_us")
        dur = _integer(row, "duration_us", positive=True)
        if target != {"start": start, "duration": dur} or source != {"start": begin, "duration": length}:
            raise ValueError("CATALOG_DRAFT_TIMELINE_MISMATCH")
        key = (str(original), kind)
        probes[key] = None
        if kind == "video":
            material_sizes.setdefault(key, set()).add((material.get("width"), material.get("height")))
        windows.append((key, begin + length))
        if kind == "video" and supplied_draft is None:
            material_lengths.append((key, _integer(material, "duration", positive=True)))
        if start + dur > total or not math.isclose(float(segment.get("speed", 1)), length / dur, rel_tol=1e-5, abs_tol=1e-5):
            raise ValueError("CATALOG_DRAFT_SPEED_OR_WINDOW_INVALID")
        if kind == "audio" and float(segment.get("volume", 0)) <= 0:
            raise ValueError("CATALOG_AUDIO_MUTED")
        return observed
    cursor = 0
    for segment, shot in zip(video, edl["shots"]):
        start, length = _integer(shot, "start_us"), _integer(shot, "duration_us", positive=True)
        begin, end = _integer(shot, "source_start_us"), _integer(shot, "source_end_us", positive=True)
        if start != cursor or end <= begin:
            raise ValueError("CATALOG_VIDEO_GAP_OR_WINDOW_INVALID")
        verify_media(segment, shot, "source", "video", begin, end - begin)
        cursor += length
    if cursor != total:
        raise ValueError("CATALOG_VIDEO_DOES_NOT_COVER_TIMELINE")
    for segment, key in ((narration[0], "voice"), (music[0], "music")):
        row = edl[key]
        verify_media(segment, row, "file", "audio", 0, _integer(row, "duration_us", positive=True))
        if _integer(row, "start_us") != 0 or _integer(row, "duration_us", positive=True) != total:
            raise ValueError("CATALOG_AUDIO_MUST_COVER_TIMELINE:" + key)
        if key == "music" and not math.isclose(float(segment.get("volume", 0)), float(row.get("volume", 1)), abs_tol=1e-6):
            raise ValueError("CATALOG_BGM_VOLUME_MISMATCH")
    def probe(key, commands):
        return _media_probe(Path(key[0]), key[1], ffprobe, commands, material_sizes=material_sizes.get(key))
    with closing(_ordered_media_results(probe, probes)) as results:
        for key, duration in zip(probes, results):
            probes[key] = duration
    for (original, kind), end in windows:
        if end > probes[(original, kind)] + tolerance:
            raise ValueError("CATALOG_SOURCE_WINDOW_OUT_OF_RANGE:" + original)
    if any(probes[key] != duration for key, duration in material_lengths):
        raise ValueError("CATALOG_FULL_MATERIAL_DURATION_MISMATCH")
    captions = edl["subtitles"]
    cursor = 0
    for row in captions:
        start, length = _integer(row, "start_us"), _integer(row, "duration_us", positive=True)
        if start < cursor or start + length > total or not _normalize_text(row.get("text")):
            raise ValueError("CATALOG_SUBTITLE_WINDOW_INVALID")
        cursor = start + length
    expected = {"video_segments": len(video), "narration_segments": 1,
                "subtitle_segments": len(captions), "native_subtitles_required": True,
                "subtitle_cues": [{"text": r["text"], "start_us": r["start_us"],
                                   "end_us": r["start_us"] + r["duration_us"]} for r in captions],
                "bgm_required": True, "bgm_segments": 1}
    structural = post_write_validate(draft, expected_tracks=expected)
    package = validate_package(draft)
    if structural or not package.get("ok"):
        raise ValueError("CATALOG_WINDOWS_CHECK_FAILED:" + str(structural or package.get("issues")))
    subtitle_segments = named("Subtitles", "text")
    texts = {str(m.get("id")): m for m in mats.get("texts", []) if isinstance(m, dict)}
    for segment in subtitle_segments:
        transform = (segment.get("clip") or {}).get("transform") or {}
        material = texts.get(str(segment.get("material_id"))) or {}
        content = material.get("content") or "{}"
        content = json.loads(content) if isinstance(content, str) else content
        styles = content.get("styles") if isinstance(content, dict) else None
        if (not styles or not all(s.get("bold") is True and float(s.get("size", 0)) > 0 for s in styles)
                or not math.isclose(float(transform.get("x", 9)), 0, abs_tol=1e-6)
                or not math.isclose(float(transform.get("y", 9)), -0.55, abs_tol=1e-6)):
            raise ValueError("CATALOG_SUBTITLE_STYLE_INVALID")
    if _normalize_text("".join(str((json.loads(texts[str(s["material_id"])]["content"]) or {}).get("text") or "")
                               for s in subtitle_segments)) != _normalize_text(task["script"]):
        raise ValueError("CATALOG_ACTUAL_SUBTITLE_TEXT_MISMATCH")
    return {"status": "PASS", "draft": str(draft), "video_segments": len(video),
            "subtitle_segments": len(captions), "narration_segments": 1, "bgm_segments": 1,
            "media_probed": len(probes), "package": package, "desktop_playback_verified": False}


def qc_status(report: dict, *, draft: Path, task: dict, report_dir: Path) -> str:
    from tools.acceptance import catalog_cut_qc
    return catalog_cut_qc.report_status(report, draft=draft, task=task, report_dir=report_dir)
