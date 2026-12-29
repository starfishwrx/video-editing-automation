"""Run one independent cut review and bind it to this task and this draft."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time
import uuid

from tools import native_drafts, selection_preview
from . import catalog_draft, evaluation as pe, review_agent, review_media

NAME = "lean_review"
FILENAME = NAME + ".json"


def _require(ok):
    if not ok:
        raise ValueError("INCOMPLETE_REVIEW_EVIDENCE")


def _decision(answer, sentences):
    """Invalid or absent agent output is an operational failure, never a content rejection."""
    _require(isinstance(answer, dict) and answer.get("missing") is False
             and isinstance(answer.get("overview"), str) and answer["overview"].strip())
    valid = {s["index"] for s in sentences}
    issues, unclear = answer["issues"], answer["unclear"]
    _require(valid and isinstance(issues, list) and isinstance(unclear, list))
    for ids in [unclear, *(item["lines"] for item in issues)]:
        _require(isinstance(ids, list) and all(type(i) is int and i in valid for i in ids))
    for item in issues:
        _require(item["kind"] in review_agent.KINDS and item["lines"]
                 and all(isinstance(item[k], str) and item[k].strip() for k in ("observed", "repair")))
    return issues, unclear


def _renderable(timeline):
    # The preview renderer represents ordinary catalog cuts. Do not certify an
    # edited project that depends on visual layers the proxy cannot render.
    materials = timeline.get("materials", {})
    if any(materials.get(k) for k in ("masks", "transitions", "video_effects", "stickers")):
        raise ValueError("PREVIEW_EFFECT_UNSUPPORTED")
    for track in timeline.get("tracks", []):
        if track.get("type") != "video":
            continue
        for seg in track["segments"]:
            clip = seg.get("clip") or {}
            if (seg.get("reverse") or seg.get("keyframe_refs") or seg.get("common_keyframes")
                    or clip.get("alpha", 1) != 1 or clip.get("rotation", 0)
                    or any((clip.get("flip") or {}).values())
                    or any((clip.get("transform") or {}).values())
                    or any(v != 1 for v in (clip.get("scale") or {}).values())):
                raise ValueError("PREVIEW_TRANSFORM_UNSUPPORTED")
    for video in materials.get("videos", []):
        crop = video.get("crop") or {}
        for side in ("left", "right"):
            for edge in ("upper", "lower"):
                if (crop.get(f"{edge}_{side}_x", int(side == "right")) != int(side == "right")
                        or crop.get(f"{edge}_{side}_y", int(edge == "lower")) != int(edge == "lower")):
                    raise ValueError("PREVIEW_CROP_UNSUPPORTED")


def _binding(task, draft, plan):
    _require(task["category"] in ("zhipin", "weipin"))
    timeline = native_drafts.timeline(draft)
    # The frozen intake and delivery gates verify the full content hashes.
    # Also invalidate a local status read immediately on a media replacement.
    sources = {Path(r["source"]) for r in plan["shots"]}
    sources.update(Path(plan[k]["file"]) for k in ("music", "voice"))
    sources.update(Path(row["source"]) for row in selection_preview.video_rows(timeline, draft))
    states = {}
    for source in sources:
        stat = source.stat()
        states[str(source)] = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino]
    return {"task": pe.digest(task), "edl": pe.digest(plan), "draft": str(draft.resolve()),
            "timeline": pe.digest(timeline), "media": pe.digest(states)}


def _evidence(folder, root):
    files = [*sorted(folder.rglob("*.jpg")), *sorted(folder.rglob("answer.json")),
             folder / "media.json", folder / "proxy" / "review.mp4"]
    return {f.relative_to(root).as_posix(): pe.file_hash(f) for f in files}


def _result(folder, media):
    _require(not media["sampling"]["limited"])
    timing = media["timing"]
    if timing["status"] != "PASS":
        _require(timing["status"] in ("FAIL", "UNCERTIFIED") and timing["issues"])
        return timing["status"], timing["issues"], 0
    _require(timing["voice_verified"] and not timing["issues"] and media["sheets"])
    first = pe.read(folder / "first/answer.json")
    issues, unclear = _decision(first, media["sentences"])
    if not unclear or issues:
        return "FAIL" if issues else "PASS", issues, 1
    follow = pe.read(folder / "detail/answer.json")
    fixes, unknown = _decision(follow, media["sentences"])
    _require(media.get("detail_sheets") and all(set(i["lines"]) & set(unclear) for i in fixes))
    return "FAIL" if fixes else "UNCERTIFIED" if unknown else "PASS", fixes, 2


def _perform(preview, plan, folder):
    def frames(target, focus=None):
        return review_media.prepare_review(preview["output"], plan, folder / target, render_receipt=preview,
            focus=focus, ffmpeg=os.getenv("FFMPEG_BIN") or "ffmpeg", ffprobe=os.getenv("FFPROBE_BIN") or "ffprobe")

    media = frames("frames")
    _require(not media["sampling"]["limited"])
    if media["timing"]["status"] == "PASS":
        first = review_agent.inspect_cut(media, folder / "first")
        media["agent_s"] = first["seconds"]
        issues, unclear = _decision(first["answer"], media["sentences"])
        if unclear and not issues:
            cues = [s for s in media["sentences"] if s["index"] in unclear]
            start = max(0., min(s["start_s"] for s in cues) - .4)
            end = min(media["timing"]["video_s"], max(s["end_s"] for s in cues) + .4)
            detail = frames("detail_frames", (start, end))
            media["detail_sheets"] = detail["sheets"]
            _require(not detail["sampling"]["limited"])
            media["agent_s"] += review_agent.inspect_cut(detail, folder / "detail", focus=unclear)["seconds"]
    pe.write_once(folder / "media.json", media)
    return media


def check(draft: Path, task: dict, report_dir: Path) -> dict:
    """Called after windows_check verifies the actual draft against the requested EDL."""
    start = time.monotonic()
    attempt = uuid.uuid4().hex
    folder = report_dir / attempt
    report = dict(reviewer=NAME, attempt=attempt, status="UNCERTIFIED", issues=[], calls=0)
    try:
        plan = catalog_draft.spec(task)[2]
        binding = _binding(task, draft, plan)
        folder.mkdir(parents=True)
        # Read native and plain drafts through the same verified timeline, never a user-supplied preview.
        source = folder / "timeline.json"
        timeline = native_drafts.timeline(draft)
        _require(pe.digest(timeline) == binding["timeline"])
        _renderable(timeline)
        pe.write_once(source, timeline)
        preview = selection_preview.render(source, folder / "proxy", draft_root=draft,
            width=360, height=640, sheets=False, render_workers=3, ffmpeg=os.getenv("FFMPEG_BIN") or "ffmpeg",
            ffprobe=os.getenv("FFPROBE_BIN") or "ffprobe")
        report["render_s"] = round(time.monotonic() - start, 2)
        media = _perform(preview, plan, folder)
        status, issues, calls = _result(folder, media)
        _require(binding == _binding(task, draft, catalog_draft.spec(task)[2]))
        report.update(binding=binding, evidence=_evidence(folder, report_dir), status=status, issues=issues,
                      calls=calls, agent_s=round(media.get("agent_s", 0.), 2))
        if status == "UNCERTIFIED":
            report["error"] = "REVIEW_INCONCLUSIVE"
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError, AttributeError,
            subprocess.SubprocessError) as exc:
        report["error"] = ("REVIEW_TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired)
                           else type(exc).__name__ + ":" + str(exc)[:180])
        report["calls"] = sum((folder / name).is_dir() for name in ("first", "detail"))
    report["seconds"] = round(time.monotonic() - start, 2)
    return report


def report_status(report, *, draft, task, report_dir):
    """Re-evaluate from the recorded observation without calling the model again."""
    try:
        _require(report["reviewer"] == NAME and report["status"] in ("PASS", "FAIL")
                 and not report.get("error") and str(uuid.UUID(hex=report["attempt"]).hex) == report["attempt"])
        _require(not (report_dir / FILENAME).is_symlink() and pe.read(report_dir / FILENAME) == report)
        folder = report_dir / report["attempt"]
        _require(folder.resolve().parent == report_dir.resolve() and not folder.is_symlink())
        plan = catalog_draft.spec(task)[2]
        _require(report["binding"] == _binding(task, draft, plan))
        media = pe.read(folder / "media.json")
        _require(report["evidence"] == _evidence(folder, report_dir))
        for sheet in media["sheets"] + media.get("detail_sheets", []):
            _require(Path(sheet).resolve().relative_to(report_dir.resolve()).as_posix() in report["evidence"])
        status, issues, calls = _result(folder, media)
        _require((status, issues, calls) == (report["status"], report["issues"], report["calls"]))
        return status
    except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError, RuntimeError):
        return "UNCERTIFIED"
