"""Compile an assistant's per-sentence cuts to the catalog writer's source EDL."""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import subprocess
import wave

from tools.acceptance import catalog_draft, evaluation as pe
from tools.queueing.contracts import meeting_bgm_spec


def planned(task):
    spec = task.get("catalog_draft")
    return isinstance(spec, dict) and "plan" in spec


def _number(value, where, *, zero=False):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (not zero and not value):
        raise ValueError("EDIT_PLAN_INVALID_NUMBER:" + where)
    return value


def _source(task, name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("EDIT_PLAN_SOURCE_REQUIRED")
    path = Path(name)
    directory = task.get("material_dir")
    if directory:
        root = Path(directory)
        if not root.is_absolute():
            raise ValueError("EDIT_PLAN_ABSOLUTE_MATERIAL_DIR_REQUIRED")
        path = (root / path).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("EDIT_PLAN_OUTSIDE_PRODUCT:" + name)
    if not path.is_absolute() or path.suffix.lower() not in catalog_draft.VIDEO_EXTENSIONS:
        raise ValueError("EDIT_PLAN_INVALID_SOURCE:" + name)
    return path.resolve()


def bind(task, work):
    """Validate before admission. No TTS, probing, draft or directory creation."""
    if not planned(task):
        if "catalog_draft" in task and (not isinstance(task["catalog_draft"], dict)
                                        or not task["catalog_draft"].get("edl")):
            raise ValueError("EDIT_PLAN_REQUIRED")
        return task
    spec = task["catalog_draft"]
    cues = spec["plan"]
    rid = task["record_id"]
    if (set(spec) - {"plan", "edl"} or not isinstance(cues, list) or not cues
            or not re.fullmatch(r"[A-Za-z0-9_-]+", rid) or task.get("count", 1) != 1):
        raise ValueError("EDIT_PLAN_ONE_ORDER_REQUIRED")
    if not str(task.get("voice") or "").strip():
        raise ValueError("EDIT_PLAN_VOICE_REQUIRED")
    if task.get("category") not in {"zhipin", "weipin", "general"}:
        raise ValueError("EDIT_PLAN_CATEGORY_REQUIRED")
    if task.get("delivery_mode", "preview") not in {"formal", "preview"}:
        raise ValueError("INVALID_DELIVERY_MODE")
    if not task.get("material_dir") and not task.get("material_sources"):
        raise ValueError("EDIT_PLAN_PRODUCT_SOURCES_REQUIRED")
    if task.get("manifest") or task.get("segments") or task.get("material_catalog_file"):
        raise ValueError("EDIT_PLAN_MIXED_MANIFEST")
    fixed = 0
    for i, cue in enumerate(cues, 1):
        if (not isinstance(cue, dict) or set(cue) - {"text", "shots", "audio"}
                or not isinstance(cue.get("text"), str) or not cue["text"].strip()
                or cue["text"] != cue["text"].strip()
                or not isinstance(cue.get("shots"), list) or not cue["shots"]):
            raise ValueError(f"EDIT_PLAN_CUE_REQUIRED:{i}")
        if "audio" in cue:
            fixed += 1
            if not isinstance(cue["audio"], str) or not Path(cue["audio"]).is_absolute():
                raise ValueError(f"EDIT_PLAN_AUDIO_PATH:{i}")
        for j, shot in enumerate(cue["shots"], 1):
            at = f"{i}.{j}"
            if not isinstance(shot, dict) or set(shot) - {"source", "start_s", "speed", "weight", "end_s"}:
                raise ValueError("EDIT_PLAN_INVALID_SHOT:" + at)
            _source(task, shot.get("source"))
            start = _number(shot.get("start_s"), at, zero=True)
            _number(shot.get("weight", 1), at)
            _number(shot.get("speed", 1), at)
            if "end_s" in shot and ("speed" in shot or _number(shot["end_s"], at) <= start):
                raise ValueError("EDIT_PLAN_INVALID_END:" + at)
    if fixed not in (0, len(cues)):
        raise ValueError("EDIT_PLAN_PARTIAL_AUDIO")
    if "".join(cue["text"] for cue in cues) != task.get("script"):
        raise ValueError("EDIT_PLAN_SCRIPT_MISMATCH")
    base = {k: v for k, v in task.items() if not k.startswith("_dispatch_") and k != "catalog_draft"}
    key = pe.digest([base, cues])
    edl = Path(work).resolve() / rid / "plans" / (key + ".json")
    if "edl" in spec and spec["edl"] != str(edl):
        raise ValueError("EDIT_PLAN_EDL_PATH_CONFLICT")
    return {**task, "catalog_draft": {"plan": cues, "edl": str(edl)}}


def shot_revision(old, new):
    """Allow a new set of windows only for the same spoken order and audio files."""
    if not planned(old) or not planned(new):
        return False

    def identity(task):
        cues = [(c["text"], c.get("audio")) for c in task["catalog_draft"]["plan"]]
        return {k: v for k, v in task.items() if k != "catalog_draft"}, cues

    return identity(old) == identity(new) and old["catalog_draft"]["plan"] != new["catalog_draft"]["plan"]


def sources(task):
    """Only open chosen files. Never walk a product tree or borrow another SKU."""
    allowed = None
    if "material_sources" in task:
        files = task["material_sources"]
        if not isinstance(files, list) or not files or not all(isinstance(f, str) and Path(f).is_absolute() for f in files):
            raise ValueError("EDIT_PLAN_ABSOLUTE_SOURCES_REQUIRED")
        allowed = {Path(os.path.normpath(f)) for f in files}
    paths = {}
    for i, cue in enumerate(task["catalog_draft"]["plan"], 1):
        if "audio" in cue:
            catalog_draft._absolute_file(cue["audio"], "TTS")
        for shot in cue["shots"]:
            name = shot["source"]
            if name not in paths:
                path = _source(task, name)
                requested = Path(os.path.normpath(Path(task.get("material_dir") or "") / name))
                if allowed is not None and requested not in allowed and path not in allowed:
                    raise ValueError(f"EDIT_PLAN_SOURCE_NOT_ALLOWED:{i}:{name}")
                paths[name] = catalog_draft._absolute_file(str(path), "SHOT_SOURCE")
    return paths


def speech_manifest(task):
    from orchestrator import rulepack
    return rulepack.apply_manifest_defaults({
        "category": task["category"], "voice": task["voice"], "full_script": task["script"],
        "voice_tempo": task.get("voice_tempo"),
        "segments": [{"text": c["text"]} for c in task["catalog_draft"]["plan"]], "fps": 30,
    })


def _speech(task, folder, cues):
    from orchestrator.application.cli import _lock_voice_once, _pre_synthesize_narration
    manifest = speech_manifest(task)
    preset, error = _lock_voice_once(manifest)
    if error:
        raise ValueError("EDIT_PLAN_VOICE:" + str(error))
    timing = _pre_synthesize_narration(manifest, folder, preset)
    rows = timing["rows"]
    if (timing.get("tts_error") or timing.get("estimated_count") or [r["text"] for r in rows] != [c["text"] for c in cues]
            or any(r.get("estimated") or not r.get("tts_path") for r in rows)):
        raise ValueError("EDIT_PLAN_REAL_NARRATION_REQUIRED")
    return [Path(r["tts_path"]).resolve(strict=True) for r in rows]


def _audio(task, folder, cues):
    """Keep measured PCM, voice identity and music stable across shot-only revisions."""
    from orchestrator.audio.final_bgm import prepare_task_bgm
    from orchestrator.audio.voice_catalog import resolve_voice

    task_id = task.get("task_id") or task["record_id"]
    preset = resolve_voice(task["voice"])
    spec = meeting_bgm_spec(task.get("bgm"), base_dir=Path(__file__).resolve().parents[1])
    fixed = [Path(c["audio"]) for c in cues if "audio" in c]
    tempo = speech_manifest(task)["voice_tempo"]
    key = pe.digest([task_id, task["voice"], preset.sami, tempo, task.get("category"), spec,
                     [c["text"] for c in cues], [(str(p), pe.file_hash(p)) for p in fixed]])
    root = folder / key[:24]
    root.mkdir(parents=True, exist_ok=True)
    binding = root / "timing.json"
    bgm = root / "bgm" / "bgm_receipt.json"
    if not binding.is_file():
        files = fixed or _speech(task, root, cues)
        rows = []
        voice = root / "narration.wav"
        count = start = 0
        with wave.open(str(voice), "wb") as full:
            full.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            for i, (cue, path) in enumerate(zip(cues, files, strict=True), 1):
                pcm = subprocess.check_output([os.getenv("FFMPEG_BIN") or "ffmpeg", "-v", "error", "-nostdin",
                    "-i", str(path), "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"], timeout=60)
                if not pcm or not any(pcm):
                    raise ValueError(f"EDIT_PLAN_SILENT_NARRATION:{i}")
                part = root / f"cue-{i}.wav"
                with wave.open(str(part), "wb") as clip:
                    clip.setparams(full.getparams())
                    clip.writeframes(pcm)
                full.writeframes(pcm)
                count += len(pcm) // 2
                end = round(count * 1_000_000 / 48000)
                rows.append(dict(text=cue["text"], start_us=start, end_us=end,
                                 tts_path=str(part), audio_sha256=pe.file_hash(part)))
                start = end
        pe.write_once(binding, dict(voice_original=task["voice"], voice_id=preset.sami, tempo=tempo,
                                    rows=rows, full_audio=str(voice), full_audio_sha256=pe.file_hash(voice)))
    timing = pe.read(binding)
    duration = timing["rows"][-1]["end_us"]
    if not bgm.is_file():
        prepare_task_bgm(spec, script=task["script"], task_id=task_id, batch_id=task.get("batch_id") or task_id,
                         state_dir=folder.parents[1] / "music_choices", output_dir=bgm.parent,
                         duration_us=duration, ffmpeg=os.getenv("FFMPEG_BIN") or "ffmpeg",
                         ffprobe=os.getenv("FFPROBE_BIN") or "ffprobe")
    return timing, binding, pe.read(bgm), bgm


def place(cues, rows, paths, lengths):
    shots = []
    for i, (cue, row) in enumerate(zip(cues, rows, strict=True), 1):
        if cue["text"] != row["text"]:
            raise ValueError(f"EDIT_PLAN_NARRATION_DRIFT:{i}")
        total = sum(s.get("weight", 1) for s in cue["shots"])
        cursor = row["start_us"]
        used = 0
        for j, shot in enumerate(cue["shots"], 1):
            used += shot.get("weight", 1)
            end = row["start_us"] + round((row["end_us"] - row["start_us"]) * used / total)
            span = end - cursor
            begin = round(shot["start_s"] * 1_000_000)
            stop = (round(shot["end_s"] * 1_000_000) if "end_s" in shot
                    else begin + round(span * shot.get("speed", 1)))
            source = paths[shot["source"]]
            if span < 33333 or stop <= begin or stop > lengths[source]:
                raise ValueError(f"EDIT_PLAN_WINDOW_OUT_OF_RANGE:{i}.{j}:{source.name}")
            shots.append(dict(source=str(source), source_start_us=begin, source_end_us=stop,
                              start_us=cursor, duration_us=span))
            cursor = end
    return shots


def compile_edl(task, work):
    """Called inside the admitted worker's record lock, never during a dry run."""
    if bind(task, work) != task:
        raise ValueError("EDIT_PLAN_BINDING_REQUIRED")
    spec = task["catalog_draft"]
    path = Path(spec["edl"])
    cues = spec["plan"]
    paths = sources(task)
    ffprobe = os.getenv("FFPROBE_BIN") or "ffprobe"

    def measure(source, commands):
        return source, catalog_draft._media_probe(source, "video", ffprobe, commands)

    lengths = dict(catalog_draft._ordered_media_results(measure, dict.fromkeys(paths.values())))
    for i, cue in enumerate(cues, 1):
        for j, shot in enumerate(cue["shots"], 1):
            source = paths[shot["source"]]
            if (round(shot["start_s"] * 1_000_000) >= lengths[source]
                    or round(shot.get("end_s", 0) * 1_000_000) > lengths[source]):
                raise ValueError(f"EDIT_PLAN_WINDOW_OUT_OF_RANGE:{i}.{j}:{source.name}")
    timing, binding, music, receipt = _audio(task, path.parent, cues)
    rows = timing["rows"]
    duration = rows[-1]["end_us"]
    edl = dict(task_id=task.get("task_id") or task["record_id"], record_id=task["record_id"],
               width=1080, height=1920, fps=30, duration_us=duration,
               subtitles=[dict(text=r["text"], start_us=r["start_us"], duration_us=r["end_us"] - r["start_us"])
                          for r in rows],
               shots=place(cues, rows, paths, lengths),
               voice=dict(file=timing["full_audio"], start_us=0, duration_us=duration),
               music=dict(file=music["path"], start_us=0, duration_us=duration, volume=1.0),
               provenance=dict(narration_timing=str(binding), bgm_receipt=str(receipt), voice_request=task["voice"],
                               voice_sami=timing["voice_id"], voice_tempo=timing["tempo"],
                               voice_sha256=timing["full_audio_sha256"]))
    catalog_draft._audio_identity(task, edl)
    pe.write_once(path, edl)
