#!/usr/bin/env python3
"""Post-build visual/structure gate for JianYing drafts.

This is intentionally independent from shot matching: it opens the generated
draft, extracts fresh frames from the placed source ranges, checks the draft
timeline/media graph, and asks the configured vision model to judge the
selected frames against the script claims.  A successful build alone is never
treated as acceptance.
"""
from __future__ import annotations

import argparse
from collections import Counter
from functools import partial
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any

try:
    from ..runtime.json_extract import EmptyResponseError, is_blank, iter_json_values
    from ..media.video_decode import run_ffmpeg_decode
    from ..media.action_frames import showinfo_timestamps
    from ..media.frames import extract_accurate_seek_frames, extract_verified_preceding_frames
    from ..runtime.file_safety import atomic_write_text
    from ..runtime.runtime_policy import load_policy, media_slot
    from ..visual_qc_contract import MATCH_LEVELS, REPORT_VERSION, RESPONSE_VERSION, draft_metadata_fingerprint, normalize_match_level, response_errors, _source_identity, carton_landing_required, clear_carton_landing, member_stage_observed, member_repair, presentation_selection_errors
except ImportError:
    # 这个文件会被 python draft_visual_qc.py 直接启动，没有包上下文。
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from orchestrator.runtime.json_extract import EmptyResponseError, is_blank, iter_json_values
    from orchestrator.media.video_decode import run_ffmpeg_decode
    from orchestrator.media.action_frames import showinfo_timestamps
    from orchestrator.media.frames import extract_accurate_seek_frames, extract_verified_preceding_frames
    from orchestrator.runtime.file_safety import atomic_write_text
    from orchestrator.runtime.runtime_policy import load_policy, media_slot
    from orchestrator.visual_qc_contract import (MATCH_LEVELS, REPORT_VERSION, RESPONSE_VERSION,
                                                draft_metadata_fingerprint, normalize_match_level,
                                                response_errors, _source_identity, carton_landing_required, clear_carton_landing, member_stage_observed, member_repair, presentation_selection_errors)


def _claim_gate_summary(claim: dict[str, Any]) -> str:
    gate = claim.get("claim_gate") or {}
    required = gate.get("required") if isinstance(gate, dict) else {}
    if not isinstance(required, dict):
        required = {}
    fields = {
        "gate_status": gate.get("status", "") if isinstance(gate, dict) else "",
        "required_role": required.get("required_role", ""),
        "required_action": required.get("required_action", ""),
        "required_result": required.get("required_result", ""),
        "evidence_status": required.get("evidence_status", ""),
    }
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":"))


def _normalize_match_level(row: dict[str, Any]) -> str:
    return normalize_match_level(row)


def _hard_issue(issue: str) -> bool:
    return str(issue).startswith((
        "VIDEO_TRACK_MISSING",
        "SEGMENT_",
        "TIMELINE_GAP",
        "SINGLE_SOURCE_FOR_MULTI_SEGMENT_DRAFT",
        "PLACEHOLDER_COUNT_MISMATCH",
        "MATCH_REPORT_MISSING_OR_EMPTY",
        "POST_DRAFT_VISUAL_MISMATCH",
        "AI_QC_",
        "AI_SELECTION_",
    ))


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _load_json(path: pathlib.Path) -> dict[str, Any]:
    from ..runtime.draft_documents import timeline
    return timeline(path)


def _ffmpeg() -> str | None:
    return os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")


def _is_file(path: pathlib.Path) -> bool:
    """Treat an unavailable network share as a miss and try draft-local media."""
    try:
        return path.is_file()
    except OSError:
        # Windows raises WinError 1326/53 here when a UNC session is stale or
        # unavailable.  Drafts produced by the pipeline carry a local media
        # copy, so an SMB authentication failure must not abort QC before the
        # fallback is attempted.
        return False


def _material_map(draft: pathlib.Path, info: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in (info.get("materials") or {}).get("videos") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("id") or item.get("material_id") or "").strip()
        if not key:
            continue
        raw = str(item.get("path") or item.get("media_path") or "").strip()
        path = pathlib.Path(raw) if raw else pathlib.Path()
        if not _is_file(path):
            path = draft / "media" / pathlib.Path(raw).name
        result[key] = {"item": item, "path": path}
    return result


def _video_track(info: dict[str, Any]) -> dict[str, Any] | None:
    tracks = [t for t in info.get("tracks") or [] if isinstance(t, dict)]
    preferred = [t for t in tracks if str(t.get("name") or "").casefold() in {
        "video_broll", "video", "main video", "主视频", "视频"
    }]
    candidates = preferred or [t for t in tracks if t.get("segments")]
    return max(candidates, key=lambda t: len(t.get("segments") or []), default=None)


def _extract(ffmpeg: str, source: pathlib.Path, seconds: float, output: pathlib.Path) -> tuple[bool, str]:
    output.parent.mkdir(parents=True, exist_ok=True)
    proc = run_ffmpeg_decode(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, seconds):.3f}",
         "-i", str(source), "-frames:v", "1", "-q:v", "2", str(output)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    ok = proc.returncode == 0 and output.is_file() and output.stat().st_size > 0
    return ok, (proc.stderr or "")[-500:]


def _black_hint(ffmpeg: str, source: pathlib.Path, seconds: float) -> bool:
    """Return true only when the sampled frame is strongly indicated black."""
    proc = run_ffmpeg_decode(
        [ffmpeg, "-hide_banner", "-loglevel", "info", "-ss", f"{max(0.0, seconds):.3f}",
         "-i", str(source), "-frames:v", "1", "-vf", "blackdetect=d=0.05:pix_th=0.08",
         "-an", "-f", "null", "-"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    return bool(re.search(r"black_start:\s*\d", (proc.stderr or "")))


def _timeline_items(info: dict[str, Any], draft: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    track = _video_track(info)
    if not track:
        return [], ["VIDEO_TRACK_MISSING"]
    materials = _material_map(draft, info)
    speeds: dict[str, list[dict[str, Any]]] = {}
    for item in (info.get("materials") or {}).get("speeds") or []:
        if isinstance(item, dict) and item.get("id"):
            speeds.setdefault(str(item["id"]), []).append(item)
    rows: list[dict[str, Any]] = []
    issues: list[str] = []
    for idx, segment in enumerate(track.get("segments") or [], 1):
        if not isinstance(segment, dict):
            issues.append(f"SEGMENT_{idx}_MALFORMED")
            continue
        material_id = str(segment.get("material_id") or "").strip()
        material = materials.get(material_id)
        if not material:
            issues.append(f"SEGMENT_{idx}_MATERIAL_MISSING:{material_id}")
            continue
        source = material["path"]
        material_name = str((material.get("item") or {}).get("material_name") or source.name)
        source_range = segment.get("source_timerange") or {}
        target_range = segment.get("target_timerange") or {}
        source_start = _num(source_range.get("start")) / 1_000_000
        source_duration = _num(source_range.get("duration")) / 1_000_000
        target_start = _num(target_range.get("start")) / 1_000_000
        target_duration = _num(target_range.get("duration")) / 1_000_000
        if not _is_file(source):
            issues.append(f"SEGMENT_{idx}_MEDIA_MISSING:{source}")
        if source_duration <= 0 or target_duration <= 0:
            issues.append(f"SEGMENT_{idx}_INVALID_RANGE")
        rows.append({
            "index": idx,
            "material_id": material_id,
            "source": str(source),
            "source_start": source_start,
            "source_duration": source_duration,
            "target_start": target_start,
            "target_duration": target_duration,
            "intentional_gap": material_name.startswith("visual_missing_placeholder")
            or source.name.startswith("visual_missing_placeholder"),
            "segment": segment,
            "speed_materials": [node for ref in segment.get("extra_material_refs") or []
                                for node in speeds.get(str(ref), [])],
        })
    rows.sort(key=lambda r: (r["target_start"], r["index"]))
    for left, right in zip(rows, rows[1:]):
        gap = right["target_start"] - (left["target_start"] + left["target_duration"])
        if gap > 0.05:
            issues.append(f"TIMELINE_GAP:{gap:.3f}s:after_segment_{left['index']}")
    return rows, issues


def _match_delivery_mode(data: dict[str, Any]) -> str:
    """Unknown historical provenance cannot become a formal build by default."""
    manifest = data.get("manifest")
    if manifest is not None and not isinstance(manifest, dict):
        return "unknown"
    values = [container["delivery_mode"] for container in (data, manifest or {})
              if "delivery_mode" in container]
    if not values:
        return "unknown"
    modes = set()
    for value in values:
        raw = value.strip().lower() if isinstance(value, str) else ""
        if raw == "formal":
            modes.add("formal")
        elif raw in {"preview", "preview_only", "预览"}:
            modes.add("preview")
        else:
            return "unknown"
    return modes.pop() if len(modes) == 1 else "unknown"


def _expected_claims(report_dir: pathlib.Path) -> list[dict[str, Any]]:
    path = report_dir / "shot_match_report.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    from orchestrator.policy import sentence_visuals
    result = []
    manifest = data.get("manifest") or {}
    for idx, row in enumerate(data.get("segments") or [], 1):
        if not isinstance(row, dict):
            continue
        parts = row.get("span_parts") if row.get("multi_shot") else None
        spoken = str(row.get("claim_text") or row.get("text") or "")
        approval = sentence_visuals.approved(manifest, idx, spoken)
        if approval != row.get("approved_visual"):
            raise ValueError(f"SENTENCE_VISUAL_APPROVAL_CHANGED:{idx}")
        result.append({
            # 一句口播在时间线上占几个物理片段（场景分段变速、多镜段会拆成多段）。
            "slots": len(parts) if isinstance(parts, list) and len(parts) >= 2 else 1,
            "scene_rule": row.get("scene_rule") if isinstance(row.get("scene_rule"), dict) else {},
            "index": idx,
            "claim": spoken,
            **({"approved_visual": approval} if approval else {}),
            "shot_id": str(row.get("temporary_shot_id") or ""),
            "selection_mode": str(row.get("selection_mode") or ""),
            "delivery_mode": _match_delivery_mode(data),
            "degraded": bool(row.get("degraded_no_match")
                             or row.get("cta_product_display_fallback")
                             or row.get("preview_unresolved")),
            "visual_missing": bool(row.get("visual_missing")),
            "claim_gate": row.get("claim_gate") or {},
            "sentence_kind": row.get("sentence_kind"),
            "ai_segment": row if row.get("selection_mode") == "ai_editor" else None,
            "product": (data.get("manifest") or {}).get("product", ""),
            "category": (data.get("manifest") or {}).get("category", ""),
            "max_absorb_demo_speed": (data.get("manifest") or {}).get("max_absorb_demo_speed"),
        })
    return result


def _prompt(claims: list[dict[str, Any]], frame_count: int, *, force_ai: bool = False) -> str:
    if force_ai or any(c.get("selection_mode") == "ai_editor" for c in claims):
        from orchestrator.quality import ai_editor_qc
        return ai_editor_qc.prompt(claims, frame_count)
    from orchestrator.policy.playback import ABSORPTION_SPEED_GUIDANCE
    mapping = "\n".join(
        f"- S{local_index:02d}: claim={c['claim']}; expected_shot={c['shot_id']}; "
        f"selection={c['selection_mode']}; degraded={c['degraded']}; parts={c.get('slots', 1)}; "
        f"gate={_claim_gate_summary(c)}" for local_index, c in enumerate(claims, 1)
    )
    return f"""你是成片生成后的独立视觉验收员。图片是刚从已生成的剪映草稿所引用的源素材区间抽出的新帧，不要相信上游匹配报告，只根据图片判断。

每个脚本段的帧依次排列：parts=1 的段有 mid/end 两帧；parts>1 的段是一句话拆成几段连续动作画面，按顺序给每段中点 p1、p2…，再加最后一段的 end，要连起来当一个完整动作判断。共 {len(claims)} 段、{frame_count} 张图。S 编号只在本批次内使用，汇总时必须按批次映射回真实语义段编号。
{mapping}

{ABSORPTION_SPEED_GUIDANCE}

对每个 S 判断画面与文案的匹配等级：
1. DIRECT：画面直接出现文案要求的对象、动作或结果；
2. ACCEPTABLE_DEGRADED：没有直接动作/结果，但画面是与该卖点对应的产品部位或材质特写，且没有明显矛盾。上游 degraded=true 时，相关产品特写可以按此等级承接；这表示“可接受降级”，不表示它证明了功能效果；
3. MISMATCH：画面与文案无关，或出现相反/冲突事实；
4. INSUFFICIENT_EVIDENCE：画面可能相关，但遮挡、分辨率、时序或证据不足，无法可靠判断。

卖点动作/结果优先直接匹配；只有泛包装、远景、静态陈列不能证明瞬吸、干爽、透气、反渗、柔软等效果。卫品反渗、回流、干爽、不黏或黏腻的按压验证只认纸巾接触巾体并提起。手掌、手指、手离开、手掌干净都不是按压验证；没看见纸巾时标 INSUFFICIENT_EVIDENCE，不得标 DIRECT 或 ACCEPTABLE_DEGRADED。对已标记 degraded=true 的语义段，相关的产品/对应部位特写不因缺少直接动作被判为 MISMATCH。品牌、包装、联名、数量、赠品和 CTA 按对应画面相关性判断。黑帧、空帧、完全看不到产品、明显无关画面仍为 MISMATCH。不要因为上游 expected_shot 或 gate 状态自动通过。

只输出一个 JSON 对象：{{"response_version":"{RESPONSE_VERSION}","segments":[{{"index":1,"match_level":"DIRECT|ACCEPTABLE_DEGRADED|MISMATCH|INSUFFICIENT_EVIDENCE","visual_ok":true,"observed":"看到的具体事实","reason":"这些事实为什么满足或不满足本句","confidence":0.8}}],"overall":"PASS|PASS_WITH_DEGRADED|FAIL|UNCERTIFIED"}}。每段必须且只能有一条，index 是从 1 开始且只对应本批次的整数，不得重复、漏段或输出其他批次编号。所有字段必填，observed/reason 不得为空。confidence 必须为有限数值且在 0 到 1 内；零置信度不得给 DIRECT/ACCEPTABLE_DEGRADED，无法判断时应给 INSUFFICIENT_EVIDENCE。ACCEPTABLE_DEGRADED 和 DIRECT 的 visual_ok 都填 true；MISMATCH 和 INSUFFICIENT_EVIDENCE 填 false。不得只给布尔值代替匹配等级。"""


def _parse_model(text: str) -> dict[str, Any]:
    if is_blank(text):
        raise EmptyResponseError("visual QC model returned an empty response")
    payloads: list[Any] = list(iter_json_values(text))

    if payloads:
        # Preserve negative judgments even in legacy/malformed envelopes.
        # Formatting recovery is useful for diagnosis, never certification.
        rows_by_index: dict[int, dict[str, Any]] = {}
        overall_values: list[str] = []
        versions: list[Any] = []
        errors: list[str] = []
        recognized = 0
        for payload in payloads:
            if isinstance(payload, dict):
                rows = payload.get("segments")
                if isinstance(rows, list):
                    recognized += 1
                    versions.append(payload.get("response_version"))
                    overall = str(payload.get("overall") or "").strip().upper()
                    if overall:
                        overall_values.append(overall)
                elif str(payload.get("index") or "").isdigit():
                    recognized += 1
                    errors.append("RESPONSE_ENVELOPE_MISSING")
                    rows = [payload]
                else:
                    recognized += 1
                    errors.append("SEGMENTS_NOT_LIST")
                    if str(payload.get("overall") or "").strip().upper() == "FAIL":
                        overall_values.append("FAIL")
                    rows = []
            elif isinstance(payload, list):
                recognized += 1
                errors.append("RESPONSE_ENVELOPE_MISSING")
                rows = payload
            else:
                errors.append("RESPONSE_NOT_OBJECT")
                rows = []
            for row in rows:
                if isinstance(row, dict) and _normalize_match_level(row) == "MISMATCH":
                    overall_values.append("FAIL")
                if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] < 1:
                    errors.append("SEGMENT_INDEX_INVALID")
                    continue
                index = row["index"]
                previous = rows_by_index.get(index)
                if previous is not None:
                    errors.append(f"DUPLICATE_SEGMENT:{index}")
                    if previous != row:
                        errors.append(f"CONFLICTING_SEGMENT:{index}")
                    if _normalize_match_level(row) != "MISMATCH":
                        continue
                rows_by_index[index] = row
        if recognized:
            if recognized != 1:
                errors.append("MULTIPLE_RESPONSE_ENVELOPES")
            unknown = [value for value in overall_values if value not in {
                "PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS", "FAIL", "UNCERTIFIED"}]
            overall = "FAIL" if "FAIL" in overall_values else (
                "UNCERTIFIED" if "UNCERTIFIED" in overall_values or unknown else
                "PASS_WITH_GAPS" if "PASS_WITH_GAPS" in overall_values else
                "PASS_WITH_DEGRADED" if "PASS_WITH_DEGRADED" in overall_values else
                ("PASS" if overall_values else ""))
            return {"segments": [rows_by_index[i] for i in sorted(rows_by_index)],
                    "overall": overall,
                    "response_version": versions[0] if len(versions) == 1 else None,
                    "contract_errors": sorted(set(errors))}
    raise ValueError("visual QC response is not JSON")


def _call_qc_model(vision_analyzer: Any, sheet: pathlib.Path, prompt: str,
                   response: pathlib.Path, *, timeout: int,
                   expected_count: int | None = None,
                   expected_version: str = RESPONSE_VERSION, experiment_indices=()) -> tuple[bool, str]:
    """The transport owns the complete two-attempt logical request budget."""
    def validate(data):
        model = data if isinstance(data, dict) else _parse_model(data)
        if expected_count is not None:
            errors = response_errors(model, expected_count, expected_version=expected_version, experiment_indices=experiment_indices)
            if errors:
                raise ValueError("QC_RESPONSE_CONTRACT: " + ";".join(errors))
        return model

    return vision_analyzer._run_vision_with_retry(
        sheet, prompt, response,
        timeout=timeout, max_retries=2, validator=validate,
    )


def _output_frame_times(cut, fps, output_tick):
    start, duration = cut["target_start"], cut["target_duration"]
    if not math.isfinite(fps) or fps <= 0 or duration <= 0:
        return None
    if any(ref.get("curve_speed") for ref in cut.get("speed_materials") or []):
        return None
    tick = math.ceil((start + duration) * fps - 1e-8) - 1 if output_tick is None else output_tick
    last_tick = tick / fps
    if last_tick < start - 1e-8 or last_tick >= start + duration:
        return None
    source_start = cut["source_start"]
    instant = source_start + max(0., last_tick - start) * cut["source_duration"] / duration
    return last_tick, instant


def _terminal_frame(ffmpeg, cut, fps, path, *, output_tick=None):
    """Sample the source at the last timeline frame within this physical cut."""
    clock = _output_frame_times(cut, fps, output_tick)
    if clock is None:
        return None
    last_tick, instant = clock
    source_start = cut["source_start"]
    # Keep input presentation timestamps relative to media start, including
    # after seeking. showinfo reports the PTS of the exact JPEG we retain.
    seek = max(0., instant - 1.)
    filters = (f"trim=end={instant + 1:.9f},"
               f"select='between(t,{source_start - 1e-7:.9f},{instant + 1e-7:.9f})',showinfo")
    command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "info", "-copyts", "-start_at_zero",
               "-ss", f"{seek:.9f}", "-i", cut["source"], "-map", "0:v:0", "-an", "-vf", filters,
               "-fps_mode", "passthrough", "-q:v", "2", "-update", "1", str(path)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    proc = run_ffmpeg_decode(command, capture_output=True, timeout=60)
    if proc.returncode or not path.is_file() or not path.stat().st_size:
        return None
    # Integer PTS and time base avoid the rounded pts_time in ffmpeg's log.
    log = proc.stderr.decode("utf-8", errors="replace")
    timestamps = showinfo_timestamps(log)
    if not timestamps:
        return None
    pts = float(timestamps[-1])
    if not source_start - 1e-7 <= pts <= instant + 1e-7:
        return None
    return {"path": str(path), "timestamp": pts, "mapped_source_time": instant,
            "target_time": last_tick}


def _terminal_frame_batch(ffmpeg, cut, fps, requests):
    windows = {}
    for suffix, path in requests:
        tick = int(suffix.rsplit("_output", 1)[1])
        times = _output_frame_times(cut, fps, tick)
        if times is not None:
            windows[path] = (suffix, tick, *times)
    decoded = extract_verified_preceding_frames(pathlib.Path(cut["source"]), cut["source_start"],
        [(window[-1], path) for path, window in windows.items()], ffmpeg=ffmpeg)
    results = {}
    for path, point in decoded.items():
        suffix, tick, target, instant = windows[path]
        results[path] = {"path": str(path), "timestamp": float(point), "suffix": suffix,
                         "requested_output_tick": tick, "output_tick": tick, "target_time": target,
                         "mapped_source_time": instant}
    return results


def _locate_output_sample(ffmpeg, row, fps, frame_dir, suffix):
    """A cut may start between input PTS. Only its first sample can move one timeline tick."""
    part, requested = suffix.rsplit("_output", 1)
    requested = int(requested)
    first = math.ceil(row["target_start"] * fps - 1e-8)
    last = math.ceil((row["target_start"] + row["target_duration"]) * fps - 1e-8) - 1
    ticks = (requested, requested + 1) if requested == first < last else (requested,)
    for tick in ticks:
        actual = f"{part}_output{tick}"
        path = frame_dir / f"segment_{row['index']:03d}_{actual}.jpg"
        located = _terminal_frame(ffmpeg, row, fps, path, output_tick=tick)
        if located:
            return {**located, "suffix": actual, "requested_output_tick": requested, "output_tick": tick}
    return None


def _inspect_carton_landing(vision, frame, output, timeout):
    """Inspect only the last sampled in-cut image, without narration or selector verdict."""
    prompt = ('只查看这一张真实静帧。先辨认纸箱四个翻盖/顶板与箱内物品的位置。'
        '箱外印刷图案、白色箱盖、胶带和外箱文字不算里面的商品。若开口仍被盖住或只见窄缝、'
        '局部一角，填 partially_covered。只见运输外箱搬运或箱子关闭填 outer_carton。'
        '能直接辨认箱内独立零售包装且开口已经敞开才填 contents_exposed。独立零售商品已经在箱外'
        '清楚展示填 retail_product。箱内商品即便文字清晰，只要任一硬纸板还横跨箱口、压在或遮住顶层商品，就仍未露全。逐片看前后左右四个箱盖：全部翻到外侧才是no；仍横搭在商品上为yes。无法辨别用uncertain。返回JSON：'
        '{"view":"retail_product|contents_exposed|partially_covered|outer_carton|uncertain","flap_over_goods":"yes|no|uncertain","observation":"分别描述近侧和远侧盖板与顶层商品的实际位置"}')
    def validate(data):
        result = data if isinstance(data,dict) else next((v for v in iter_json_values(data) if isinstance(v,dict)), {})
        if (result.get('view') not in {'retail_product','contents_exposed','partially_covered','outer_carton','uncertain'}
                or result.get('flap_over_goods') not in {'yes','no','uncertain'}
                or not isinstance(result.get('observation'),str) or not result['observation'].strip()):
            raise ValueError('TERMINAL_FRAME_INVALID')
        return result
    if timeout <= 0:
        return {'view':'unverified','observation':'末端实帧复核超时'}
    ok, text = vision._run_vision_with_retry(pathlib.Path(frame['path']),prompt,output,
        timeout=timeout,max_retries=2,validator=validate)
    if not ok:
        return {'view':'unverified','observation':'末端实帧复核失败'}
    result = validate(text)
    return {**result, "source_time": frame["timestamp"], "target_time": frame["target_time"],
            "mapped_source_time": frame["mapped_source_time"]}


def _inspect_experiment_outcomes(vision, claims, claim_frames, directory, batch_no, ffmpeg):
    """Inspect each physical phase before semantic review, using its own output frames."""
    from orchestrator import visual_qc_contract as qc
    from orchestrator.quality.ai_editor_qc import experiment_output_frames
    targets, images = {}, {}
    for local, claim in enumerate(claims, 1):
        index = claim["index"]
        group = (claim.get("ai_segment") or {}).get("continuity_group") or {}
        member = next((m for m in group.get("input", {}).get("members", []) if m["index"] == index), None)
        if not member:
            continue
        for n, sample in enumerate(experiment_output_frames(claim_frames[index]), 1):
            if not sample or not 1 <= sample[0] <= len(member["parts"]):
                continue
            part = sample[0]
            event = member["parts"][part - 1].get("experiment_phase")
            if event in qc.EXPERIMENT_OUTCOMES:
                targets.setdefault((local, part, event), set()).add(n)
                images[local, n] = dict(claim_frames[index][n - 1], label=f"S{local:02d} P{part} F{n:02d}")
    if not targets:
        return {}
    sheet = directory / f"physical_outcomes_{batch_no:02d}.jpg"
    items = [images[k] for k in sorted(images)]
    if not _prepare_media(vision._write_sheet, items, sheet, columns=min(4, len(items)),
                          tile_width=360, tile_height=674, fit=True, ffmpeg=ffmpeg):
        return None
    form = [{"sentence": s, "part": p, "event": event, "subject": "uncertain", "outcome": "uncertain",
             "frames": [], "observation": ""} for s, p, event in sorted(targets)]
    prompt = ("只输出有 observations 键的JSON对象。照抄以下模板的行数和每行 sentence、part 整数及 event 字符串，"
              "这三个字段是编号或阶段，不能写描述。填写其余四个字段。模板 " + json.dumps({"observations": form})
              + "。只观察这些按时间顺序排列的原比例画面。每个S/P单独回答。只引用该组实际可见的F编号，"
              "不要跨镜头推断。absorb观察巾体表面液体是否减少，填receding、unchanged或uncertain；"
              "result只看提起离开后的纸巾本身，填clean_tissue、stained_tissue或uncertain。"
              "巾体上的液体不能当作提起纸巾上的液体；不清楚填uncertain。列出直接证明所见的全部帧号，"
              "描述对象、前后变化和遮挡。返回JSON对象，observations数组每项含sentence、part、event、"
               "outcome、frames、observation和subject。subject按实际所见填pad_liquid、lifted_tissue或uncertain，"
               "无法看清指定对象时outcome填uncertain。要看的组和各自提供的帧为：" + json.dumps([
                  [s, p, e, sorted(numbers)] for (s, p, e), numbers in sorted(targets.items())]))
    def validate(raw):
        data = raw if isinstance(raw, dict) else next((v for v in iter_json_values(raw) if isinstance(v, dict)), {})
        facts = data.get("observations")
        if not isinstance(facts, list) or len(facts) != len(targets):
            raise ValueError("EXPERIMENT_PHYSICAL_COVERAGE_INVALID")
        seen = set()
        for fact in facts:
            if not isinstance(fact, dict):
                raise ValueError("EXPERIMENT_PHYSICAL_FACT_INVALID")
            key = fact.get("sentence"), fact.get("part"), fact.get("event")
            numbers = fact.get("frames")
            if (type(key[0]) is not int or type(key[1]) is not int or not isinstance(key[2], str)
                    or key not in targets or key in seen or fact.get("outcome") not in qc.EXPERIMENT_OUTCOMES[key[2]]
                    or fact.get("subject") not in (qc.OUTCOME_SUBJECT[key[2]], "uncertain")
                    or (fact["outcome"] != "uncertain" and fact["subject"] != qc.OUTCOME_SUBJECT[key[2]])
                    or not isinstance(fact.get("observation"), str) or not fact["observation"].strip()
                    or not isinstance(numbers, list) or any(type(n) is not int or n not in targets[key] for n in numbers)
                    or numbers != sorted(set(numbers)) or (not numbers and fact["outcome"] != "uncertain")):
                raise ValueError("EXPERIMENT_PHYSICAL_FACT_INVALID")
            seen.add(key)
        return facts
    validate.expects_json_object = True
    timeout = _remaining_request_timeout()
    if timeout <= 0:
        return None
    ok, raw = vision._run_vision_with_retry(sheet, prompt, sheet.with_suffix(".json"),
                                            timeout=timeout, max_retries=1, validator=validate)
    if not ok:
        return None
    by_index = {}
    for fact in validate(raw):
        by_index.setdefault(claims[fact["sentence"] - 1]["index"], []).append(fact)
    return by_index


def _ordered_cut_frames(frames):
    # track.segments can be stored out of playback order. claim_rows supplies the order of physical cuts.
    order = {slot: n for n, slot in enumerate(dict.fromkeys(f["draft_segment"] for f in frames))}
    return sorted(frames, key=lambda f: (f.get("timeline_part", order[f["draft_segment"]]), f["timestamp"]))


def _inspect_approved_show(vision, frames, directory, index, approval, ffmpeg):
    ordered = _ordered_cut_frames(frames)
    items = [dict(f, label=f"F{n:02d}") for n, f in enumerate(ordered, 1)]
    sheet = directory / f"approved_show_{index:03d}.jpg"
    if not items or not _prepare_media(vision._write_sheet, items, sheet, columns=min(4, len(items)),
                                       tile_width=360, tile_height=674, fit=True, ffmpeg=ffmpeg):
        return {}
    prompt = ("只检查画面指定的展示，不评价口播。要看的展示为 " + json.dumps(approval["show"], ensure_ascii=False)
              + '。独立辨认展示对象、动作和结果。输出JSON对象，state为visible、absent或uncertain，'
                'main_product为布尔，说明是否属于前景主商品。frames为直接支持判读的F整数编号，observation写实际所见。')
    def validate(raw):
        data = raw if isinstance(raw, dict) else next((v for v in iter_json_values(raw) if isinstance(v, dict)), {})
        if (data.get("state") not in {"visible", "absent", "uncertain"} or type(data.get("main_product")) is not bool
                or not isinstance(data.get("observation"), str) or not data["observation"].strip()
                or not isinstance(data.get("frames"), list)
                or any(type(n) is not int or not 1 <= n <= len(items) for n in data["frames"])):
            raise ValueError("APPROVED_SHOW_OBSERVATION_INVALID")
        return data
    validate.expects_json_object = True
    remaining = _remaining_request_timeout()
    if remaining <= 0:
        return {}
    ok, raw = vision._run_vision_with_retry(sheet, prompt, sheet.with_suffix(".json"), timeout=remaining,
                                            max_retries=0, validator=validate)
    if not ok:
        return {}
    data = validate(raw)
    return {**data, "approval": approval, "cited_frames": [[ordered[n - 1]["draft_segment"],
            round(ordered[n - 1]["timestamp"] * 1e6)] for n in data["frames"]]}


def _inspect_paper_facts(vision, frames, directory, index, ffmpeg, *, read_labels=False, inspect_water=False):
    """Observe only this sentence's final pixels without revealing expected quantities or copy."""
    unique = {(f["draft_segment"], round(f["timestamp"] * 1e6)): f for f in _ordered_cut_frames(frames)}
    ordered = list(unique)
    items = [dict(unique[key], label=f"F{n:02d} cut {key[0]}") for n, key in enumerate(ordered, 1)]
    sheet = directory / f"paper_facts_{index:03d}.jpg"
    capture = {"frames": [list(k) for k in ordered], "facts": []}
    if not items or not _prepare_media(vision._write_sheet, items, sheet, columns=min(4, len(items)),
                                      tile_width=400, tile_height=710, fit=True, ffmpeg=ffmpeg):
        return capture
    prompt = ('只看本组按裁切与时间排序的实帧。只输出JSON对象。格式为 {"best_label_frame":null,"facts":'
              '[{"kind":"readable_label","object_matches":true,"action_frame":1,"result_frame":1,'
              '"label_text":"实际文字","result_observed":"实际看到的事实"}]}。'
              'object_matches 只准用 true 或 false，表示事实是否属于本次主体商品，不能填物品名称。'
              'kind 只准用 readable_label、counted_items、rub_unfold、wet_intact、wet_use、visible_feature。'
              '可见独立特征填visible_feature，feature可选soft_drape（轻捏或垂坠）、embossing（可见压花）、'
              'stretch（拉伸形变），填result_clear布尔并描述具体可见变化或纹理。'
              '帧号从1开始，属于本组的F整数。best_label_frame 填包装规格文字最容易看清的单帧号或null。'
              '可读包装填 readable_label 和 label_text 原样抄字。实物计数填 counted_items、group（画面位置及所数的组合）、'
              'unit、count、result_observed（这个时刻如何数清）。背景库存及之后手里加入的商品另记。'
              '数不清或无法分组就省略。静态事实两帧号可相同。'
              '揉搓后展开检查掉絮填 rub_unfold，湿纸提起或展开检查完整性填 wet_intact。'
              '实际看到巾体遇水或用于湿擦填 wet_use，直接描述哪张巾体在哪格接触水或湿擦。'
              '两格可相同。包装印字填 readable_label。'
              '动作项额外填写布尔 action_complete（确见湿纸提起或揉后重新展开）、result_clear（确见结果）、'
              'contrary_visible（纸面可见碎絮或湿纸已破）。写 action_observed 及 result_observed 描述先后实际情况。'
              '动作跨切片还须填写 same_demonstration，说明是否确能认出同一张纸。'
              '只看到揉搓、未展示结果或看不清时如实描述，禁止推测。')
    if read_labels:
        prompt += ("\n读到 PCS 时，该条事实额外填 pcs_scope，single_sheet_pack 表示从实帧确认件数属于前景单包"
                   "抽纸或洁面巾内的单张，other 表示其他物品或组合总数，unclear 表示无法辨认。")
    if inspect_water:
        prompt += ('\n另独立记录前景巾体与水的关系。按图片实际情况在 JSON 顶层填写 water_state：'
                   'contact（看见水或湿擦接触巾体）、no_contact（只有干态、包装或水流未接触主体）、'
                   'unclear（无法看清或辨认）。注意背景里的水龙头和包装字样。'
                   '只有 contact 才在 facts 里列同款巾体的 wet_use，写清实体、实际接触动作与帧号。'
                   '在同一格看清接触即可。其余状态可留空 facts 或记录其他独立可见的事实。')
    def validate(raw):
        value = raw if isinstance(raw, dict) else next((v for v in iter_json_values(raw) if isinstance(v, dict)), {})
        if (not isinstance(value.get("facts"), list) or not all(
                isinstance(f, dict) and type(f.get("object_matches")) is bool
                and f.get("kind") in {"readable_label", "counted_items", "rub_unfold", "wet_intact", "wet_use", "visible_feature"}
                and all(type(f.get(k)) is int and 1 <= f[k] <= len(items) for k in ("action_frame", "result_frame"))
                and (f["kind"] not in {"rub_unfold", "wet_intact"} or
                     all(type(f.get(k)) is bool for k in ("action_complete", "result_clear", "contrary_visible")))
                for f in value["facts"])):
            raise ValueError("PAPER_FACT_OBSERVATIONS_INVALID")
        if inspect_water:
            state = value.get("water_state")
            wet = [f for f in value["facts"] if f["kind"] == "wet_use" and f["object_matches"]]
            if (state not in ("contact", "no_contact", "unclear") or (state == "contact") != bool(wet)
                    or any(f["action_frame"] > f["result_frame"] or not isinstance(f.get("result_observed"), str)
                           or not f["result_observed"].strip() for f in wet)):
                raise ValueError("PAPER_WATER_OBSERVATION_INVALID")
        return value
    validate.expects_json_object = True
    timeout = _remaining_request_timeout()
    if timeout > 0:
        ok, raw = vision._run_vision_with_retry(sheet, prompt, directory / f"paper_facts_{index:03d}.json",
                                                timeout=timeout, max_retries=1, validator=validate)
        if ok:
            answer = validate(raw)
            capture["facts"] = answer["facts"]
            if inspect_water:
                capture["water_state"] = answer["water_state"]
            number = answer.get("best_label_frame")
            if read_labels and type(number) is int and 1 <= number <= len(items):
                # Read the original full-size frame. The observer sees neither the claim nor the expected value.
                def validate_label(raw):
                    data = raw if isinstance(raw, dict) else next((v for v in iter_json_values(raw) if isinstance(v, dict)), {})
                    if type(data.get("main_product")) is not bool or not isinstance(data.get("label_text"), str):
                        raise ValueError("PAPER_LABEL_TRANSCRIPTION_INVALID")
                    return data
                validate_label.expects_json_object = True
                prompt = ('仅抄录前景主商品自身纸品或包装上清晰可读的文字，尤其品名、原料、百分比、规格、层数、抽数和包数，'
                          '用原图逐行查看。背景纸箱、其他商品和猜测不写。输出JSON对象 '
                           '{"main_product":true,"label_text":"逐字抄录"}。无法定位主商品或读不到文字时写空串。'
                           '读到 PCS 时另填 pcs_scope。看清是单包抽纸或洁面巾内单张数量填 single_sheet_pack，'
                           '其他物品、整箱或组合总数填 other，无法确认件数指向填 unclear。')
                remaining = _remaining_request_timeout()
                if remaining > 0:
                    ok, raw = vision._run_vision_with_retry(pathlib.Path(items[number - 1]["path"]), prompt,
                        directory / f"paper_label_{index:03d}.json", timeout=remaining, max_retries=0, validator=validate_label)
                    if ok:
                        label = validate_label(raw)
                        if label["main_product"] and label["label_text"].strip():
                            fact = {"kind": "readable_label", "object_matches": True, "action_frame": number,
                                    "result_frame": number, "label_text": label["label_text"], "result_observed": "主商品包装原帧可读标示"}
                            if "pcs_scope" in label:
                                fact["pcs_scope"] = label["pcs_scope"]
                            capture["facts"].append(fact)
    return capture


def _inspect_member_stage(vision, frames, directory, index, ffmpeg):
    """Use just this member's chronological frames, without adjacent action or narration."""
    items = [dict(frame, label=f"F{i:02d}") for i, frame in enumerate(
        sorted(frames, key=lambda f: (f["draft_segment"], f["timestamp"])), 1)]
    sheet = directory / f"member_stage_{index:03d}.jpg"
    if not items or not vision._write_sheet(items, sheet, columns=min(4, len(items)),
                                             tile_width=420, tile_height=300, ffmpeg=ffmpeg):
        return {}
    prompt = ('仅比较这几张按时间排序的实帧。描述同一件商品相对桌面、背景的位置或朝向变化。'
              '包装被举入、转正、抽出、放下、打开为change。此前遮挡或看不清，到本句才首次清楚可辨为first_readable。'
              '包装从头到尾已清楚且姿态几乎不变，重复托举、手指指点包装或轻微抖动为hold。'
              '仅机位移动填camera。不能确认填uncertain。返回一个JSON对象，例如'
              '{"phase":"hold","observation":"各帧包装与桌边位置相同，只有手指在移动"}。按实际画面填写。')
    def validate(data):
        value = data if isinstance(data, dict) else next((v for v in iter_json_values(data) if isinstance(v, dict)), {})
        if not member_stage_observed({"member_stage": value}):
            raise ValueError("MEMBER_STAGE_INVALID")
        return value
    timeout = _remaining_request_timeout()
    if timeout <= 0:
        return {}
    ok, raw = vision._run_vision_with_retry(sheet, prompt, directory / f"member_stage_{index:03d}.json",
                                            timeout=timeout, max_retries=2, validator=validate)
    return validate(raw) if ok else {}


def _checkpoint_binding(draft_identity: str, prompt: str, claims: list,
                        items: list, rows: list) -> dict:
    """Cache identity for the current final windows and the model's exact input."""
    sources = []
    for row in rows:
        source = pathlib.Path(row["source"])
        stat = source.stat()
        sources.append({"path": str(source.resolve()), "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns, "window": row})
    binding = {"draft": draft_identity, "prompt": prompt,
        "claims": claims, "sources": sources,
        "frames": [{key: item.get(key) for key in
                    ("label", "source_start", "source_end", "timestamp", "draft_segment", "suffix", "output_tick")}
                   for item in items]}
    from orchestrator.vision import vision_analyzer
    if vision_analyzer._vision_transport() == "qwen":
        cfg = vision_analyzer._qwen_settings()
        binding["model_route"] = {"transport": "qwen", "model": cfg["model"],
                                  "endpoint": cfg["base_url"], "thinking": False}
    return json.loads(json.dumps(binding, ensure_ascii=False, default=str))


def _load_batch_checkpoint(path: pathlib.Path, binding: dict, count: int,
                           version: str, experiment_indices=()) -> str | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("input") != binding:
            return None
        text = payload["text"]
        if response_errors(_parse_model(text), count, expected_version=version, experiment_indices=experiment_indices):
            return None
        return text
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _save_batch_checkpoint(path: pathlib.Path, binding: dict, text: str,
                           count: int, version: str, experiment_indices=()) -> None:
    try:
        valid = not response_errors(_parse_model(text), count, expected_version=version, experiment_indices=experiment_indices)
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        return
    atomic_write_text(path, json.dumps({"input": binding, "text": text,
        "completed_at": time.time()}, ensure_ascii=False, indent=2))


def _remaining_request_timeout() -> float:
    timeout = load_policy().request_timeout
    for name in ("STAGE", "TASK"):
        value = (os.environ.get(f"JY_{name}_DEADLINE_TS") or
                 os.environ.get(f"JY_{name}_DEADLINE_EPOCH", "")).strip()
        if value:
            timeout = min(timeout, float(value) - time.time())
    return max(0, timeout)


def _prepare_media(fn, *args, **kwargs):
    with media_slot(timeout=600) as handle:
        if not handle.acquired:
            raise TimeoutError("QC_MEDIA_SLOT_TIMEOUT")
        return fn(*args, **kwargs)


def _frame_source_binding(source: pathlib.Path) -> dict:
    stat = source.stat()
    return {"source": str(source.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _bound_frame_exists(frame: pathlib.Path, binding: dict) -> bool:
    try:
        return (frame.is_file() and frame.stat().st_size > 0
                and json.loads(frame.with_suffix(".frame.json").read_text(encoding="utf-8")) == binding)
    except (OSError, ValueError):
        return False


def _resume_frame(ffmpeg: str, source: pathlib.Path, seconds: float, frame: pathlib.Path):
    source_binding = _frame_source_binding(source)
    binding = {**source_binding, "seconds": seconds}
    if _bound_frame_exists(frame, binding):
        return True, ""
    ok, error = _extract(ffmpeg, source, seconds, frame)
    if ok and frame.is_file() and frame.stat().st_size:
        if _frame_source_binding(source) != source_binding:
            return False, "QC_SOURCE_CHANGED_DURING_FRAME_PREPARATION"
        atomic_write_text(frame.with_suffix(".frame.json"), json.dumps(binding))
    return ok, error


def _resume_frame_batch(ffmpeg: str, source: pathlib.Path,
                        requests: list[tuple[float, pathlib.Path]]) -> set[pathlib.Path]:
    source_binding = _frame_source_binding(source)
    ready, pending = set(), []
    for seconds, frame in requests:
        if _bound_frame_exists(frame, {**source_binding, "seconds": seconds}):
            ready.add(frame)
        else:
            pending.append((seconds, frame))
    if len(pending) < 2:
        return ready
    decoded = _prepare_media(extract_accurate_seek_frames, source, pending, ffmpeg=ffmpeg)
    if _frame_source_binding(source) != source_binding:
        return set()
    for seconds, frame in pending:
        if frame in decoded:
            atomic_write_text(frame.with_suffix(".frame.json"),
                              json.dumps({**source_binding, "seconds": seconds}))
    return ready | decoded


def _resume_sample_frame(ffmpeg: str, source: pathlib.Path, seconds: float, frame: pathlib.Path,
                         *, source_start: float, suffix: str):
    """Retry ordinary sampling just before EOF; never move an evidence frame.

    Some containers report an end time after the last decodable frame. Any
    retry remains inside the placed source window and returns its actual seek
    timestamp so the review prompt and checkpoint retain the true location.
    """
    ok, error = _resume_frame(ffmpeg, source, seconds, frame)
    if ok or not re.fullmatch(r"p[0-9]+_t[0-9]+", suffix):
        return ok, error, seconds
    for delta in (0.04, 0.08):
        candidate = seconds - delta
        if candidate < source_start:
            continue
        ok, retry_error = _resume_frame(ffmpeg, source, candidate, frame)
        if ok:
            return True, "", candidate
        error = retry_error or error
    return False, error, seconds


def _completed_review_batches(vision, requests, workers):
    """Overlap independent model requests, then release each complete QC batch."""
    counts = Counter(batch for batch, _, _ in requests)
    pending = {}

    def run(request):
        batch, role, call = request
        return batch, role, call()

    for batch, role, answer in vision._iter_indexed(requests, run, workers):
        answers = pending.setdefault(batch, {})
        answers[role] = answer
        if len(answers) == counts[batch]:
            yield batch, pending.pop(batch)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--draft", required=True)
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    draft = pathlib.Path(args.draft)
    report_dir = pathlib.Path(args.report_dir)
    out_path = pathlib.Path(args.output)
    result: dict[str, Any] = {
        "version": REPORT_VERSION,
        "draft": str(draft),
        "status": "UNCERTIFIED",
        "checks": [],
        "issues": [],
        "warnings": [],
        "uncertified": False,
        "degraded_matches": [],
        "batch_results": [],
        "preview_only_reasons": [],
        "response_contract": {"version": RESPONSE_VERSION, "status": "NOT_VALIDATED",
                              "validated_batches": [], "errors": []},
    }
    try:
        result["draft_metadata_sha256"] = draft_metadata_fingerprint(draft)
        info = _load_json(draft)
        claims = _expected_claims(report_dir)
        modes = {claim["delivery_mode"] for claim in claims}
        result["delivery_mode"] = modes.pop() if len(modes) == 1 else "unknown"
        ai_mode = any(c.get("selection_mode") == "ai_editor" for c in claims)
        response_version = RESPONSE_VERSION
        from orchestrator.quality import ai_editor_qc
        from orchestrator import ai_editor_contract
        match_path = report_dir / "shot_match_report.json"
        match_data = json.loads(match_path.read_text(encoding="utf-8-sig")) if match_path.is_file() else {}
        manifest = match_data.get("manifest") or {}
        result["category"] = ai_editor_contract.rules_identity(manifest)["category"]
        missing = ai_editor_contract.unverified_absorption_indices(manifest, match_data.get("segments", []), allow_reviewed=ai_mode)
        if missing:
            raise ValueError(f"EXPERIMENT_THREE_STAGES_UNVERIFIED:{missing}")
        if ai_mode:
            selection_mode = str(match_data.get("selection_mode") or "ai_editor")
            mixed = any(c.get("selection_mode") != "ai_editor" for c in claims)
            if mixed and selection_mode != "rule_then_ai":
                raise ValueError("MIXED_SELECTION_MODES")
            result.update(version=ai_editor_qc.REPORT_VERSION, selection_mode=selection_mode)
            response_version = ai_editor_qc.RESPONSE_VERSION
            result["response_contract"]["version"] = response_version
            result["selection_sha256"] = ai_editor_contract.digest(match_data.get("segments", []))
            result['selection_segments'] = match_data.get('segments',[])
            result["editorial_rules"] = ai_editor_contract.rules_identity(match_data.get("manifest"))
            result["policy_version"] = ai_editor_contract.POLICY_VERSION
            identity_path = draft / "ai_selection_identity.json"
            if not identity_path.is_file() and mixed and os.environ.get("JY_ALLOW_UNSEALED_MIXED_QC") == "1":
                result["warnings"].append("MIXED_DRAFT_IDENTITY_NOT_SEALED_PREVIEW_ONLY")
                result["uncertified"] = True
            else:
                identity = json.loads(identity_path.read_text(encoding="utf-8-sig"))
                if identity.get("selection_mode") != selection_mode or identity.get("selection_sha256") != result["selection_sha256"]:
                    raise ValueError("AI_SELECTION_DRAFT_IDENTITY_CHANGED")
                if identity.get("editorial_rules") != result["editorial_rules"] or identity.get("policy_version") != result["policy_version"]:
                    raise ValueError("AI_SELECTION_RULES_CHANGED")
        result["preview_only_reasons"] = [
            f"UPSTREAM_PREVIEW:S{claim['index']:02d}" for claim in claims if claim["degraded"]]
        active_claims = [claim for claim in claims if not claim["visual_missing"]]
        intentional_gaps = [claim["index"] for claim in claims if claim["visual_missing"]]
        rows, issues = _timeline_items(info, draft)
        active_rows = [row for row in rows if not row.get("intentional_gap")]
        placeholder_rows = [row for row in rows if row.get("intentional_gap")]
        result["timeline"] = {
            "duration_us": info.get("duration"),
            "fps": info.get("fps"),
            "canvas": info.get("canvas_config"),
            "video_segments": len(rows),
            "active_video_segments": len(active_rows),
            "placeholder_segments": len(placeholder_rows),
            "distinct_materials": len({r["material_id"] for r in active_rows}),
            "intentional_visual_gaps": intentional_gaps,
        }
        # A duration ratio is an average for variable-speed cuts, not a peak.
        # This is a viewing advisory and does not change the quality verdict.
        fast_segments = []
        for row in active_rows:
            source, target = row["source_duration"], row["target_duration"]
            if (math.isfinite(source) and math.isfinite(target) and source > 0 and target > 0
                    and source / target > 3):
                fast_segments.append({"draft_segment": row["index"], "average_speed": source / target})
        result["timeline"]["fast_segments_for_playback_review"] = fast_segments
        if fast_segments:
            result["warnings"].append("PLAYBACK_AVERAGE_SPEED_REVIEW:" + ",".join(
                f"segment_{item['draft_segment']}={item['average_speed']:.2f}x" for item in fast_segments))
        expected_rows = sum(claim["slots"] for claim in active_claims)
        result["timeline"]["expected_active_video_segments"] = expected_rows
        if not claims:
            issues.append("MATCH_REPORT_MISSING_OR_EMPTY")
        elif len(active_rows) != expected_rows:
            issues.append(f"SEGMENT_COUNT_MISMATCH:draft_active={len(active_rows)},expected_active={expected_rows},active_match={len(active_claims)},intentional_gaps={len(intentional_gaps)}")
        if not ai_mode and len(active_claims) > 1 and len({r["material_id"] for r in active_rows}) < 2:
            issues.append("SINGLE_SOURCE_FOR_MULTI_SEGMENT_DRAFT")
        # 物理片段 → 原句：按时间线顺序，每句吃掉自己的 slots 个片段。数量对不上时不配对，免得错配。
        claim_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        if claims and len(active_rows) == expected_rows:
            cursor = 0
            for claim in active_claims:
                claim_rows.append((claim, active_rows[cursor:cursor + claim["slots"]]))
                cursor += claim["slots"]
        if ai_mode:
            ai_claim_rows = [(claim, rows) for claim, rows in claim_rows if claim.get("selection_mode") == "ai_editor"]
            from ..media.source_normalization import read_prepared_sources
            prepared_sources = read_prepared_sources(draft)
            cut_errors = [error for claim, cut_rows in ai_claim_rows
                          for error in ai_editor_qc.validate_cut(claim, cut_rows, prepared_sources)]
            issues.extend(cut_errors)
            result["final_windows_verified"] = bool(ai_claim_rows) and not cut_errors and not mixed
            result["ai_final_windows_verified"] = bool(ai_claim_rows) and not cut_errors
            result["uncertified"] = result["uncertified"] or bool(cut_errors)
        materials = _material_map(draft, info)
        used_materials = {str(segment.get("material_id") or "") for track in info.get("tracks", [])
                          for segment in track.get("segments", []) if isinstance(segment, dict)}
        result["source_bindings"] = [{"path": str(materials[key]["path"]),
                                      "identity": _source_identity(str(materials[key]["path"]))}
                                     for key in sorted(used_materials) if key in materials]
        if ai_mode:
            bound = {row["path"] for row in result["source_bindings"]}
            for row in prepared_sources:
                path = row["source"]["path"]
                if path not in bound:
                    result["source_bindings"].append({"path": path, "identity": _source_identity(path)})
                    bound.add(path)
        slots_by_claim = {claim["index"]: [r["index"] for r in rows] for claim, rows in claim_rows}
        result["segment_map"] = [{"claim_index": i, "draft_segments": slots} for i, slots in slots_by_claim.items()]
        for claim in active_claims:
            rule = claim["scene_rule"]
            if rule.get("status") not in ("unmet", "partial"):
                continue
            code = str(rule.get("reason") or "")
            line = f"SCENE_RULE_UNMET:S{claim['index']:02d}:{rule.get('id') or ''}:{code}"
            if code.startswith("SCENE_ACTION_"):
                result["preview_only_reasons"].append(line)
            else:
                result["warnings"].append(line)
                result["uncertified"] = True
        if len(placeholder_rows) != len(intentional_gaps):
            issues.append(f"PLACEHOLDER_COUNT_MISMATCH:draft={len(placeholder_rows)},match={len(intentional_gaps)}")
        result["issues"].extend(issues)
        result["checks"].append({"name": "draft_structure", "status": "FAIL" if issues else "PASS"})

        ffmpeg = _ffmpeg()
        frame_dir = report_dir / "draft_visual_qc_frames"
        frame_items: list[dict[str, Any]] = []
        frame_issues: list[str] = []
        if not ffmpeg:
            frame_issues.append("FFMPEG_MISSING")
        from orchestrator.vision import vision_analyzer

        claim_frames: dict[int, list[dict[str, Any]]] = {}
        expected_frames = 0
        def sample_claim(job):
            position, (claim, rows) = job
            fps = 30.0
            if ai_mode and claim.get("selection_mode") == "ai_editor":
                fps = float(info.get("fps") or 30)
                plan = ai_editor_qc.frame_plan(claim, rows, fps=fps)
            elif ai_mode:
                plan = [(row, f"p{n}_{label}", fraction) for n, row in enumerate(rows, 1)
                        for label, fraction in (("start", 0.05), ("mid", 0.5), ("end", 0.95))]
            elif len(rows) == 1:
                plan = [(rows[0], "mid", 0.5), (rows[0], "end", 0.9)]
            else:
                plan = [(row, f"p{n}", 0.5) for n, row in enumerate(rows, 1)]
                plan.append((rows[-1], "end", 0.9))
            expected = len(plan)
            frames, errors = [], []
            sampled_outputs = set()
            part_order = {r["index"]: n for n, r in enumerate(rows)}
            sources = {row["index"]: pathlib.Path(row["source"]) for row in rows if ffmpeg
                       and _is_file(pathlib.Path(row["source"]))}
            available = [(row, suffix, row["source_start"] + row["source_duration"] * fraction,
                          frame_dir / f"segment_{row['index']:03d}_{suffix}.jpg")
                         for row, suffix, fraction in plan if row["index"] in sources]
            regular, output_ticks = {}, {}
            for row, suffix, seconds, frame in available:
                if "_output" in suffix:
                    output_ticks.setdefault(row["index"], []).append((suffix, frame))
                else:
                    regular.setdefault(row["index"], []).append((seconds, frame))
            prepared_frames = set()
            for index, requests in regular.items():
                prepared_frames.update(_resume_frame_batch(ffmpeg, sources[index], requests))
            prepared_outputs = {}
            for row in rows:
                requests = output_ticks.get(row["index"], [])
                if len(requests) >= 2:
                    prepared_outputs.update(_prepare_media(_terminal_frame_batch, ffmpeg, row, fps, requests))
            for row, suffix, seconds, frame in available:
                output_evidence = {}
                if "_output" in suffix:
                    if (row["index"], suffix) in sampled_outputs:
                        # A bounded first-tick recovery already supplied this exact display frame.
                        expected -= 1
                        continue
                    located = prepared_outputs.get(frame)
                    if located is None:
                        located = _prepare_media(_locate_output_sample, ffmpeg, row, fps, frame_dir, suffix)
                    ok, error = bool(located), "OUTPUT_FRAME_MISSING"
                    if located:
                        suffix, frame, seconds = located["suffix"], pathlib.Path(located["path"]), located["timestamp"]
                        sampled_outputs.add((row["index"], suffix))
                        output_evidence = {key: located[key] for key in (
                            "requested_output_tick", "output_tick", "target_time", "mapped_source_time")}
                elif frame in prepared_frames:
                    ok, error = True, ""
                else:
                    ok, error, seconds = _prepare_media(
                        _resume_sample_frame, ffmpeg, sources[row["index"]], seconds, frame,
                        source_start=row["source_start"], suffix=suffix)
                if not ok:
                    errors.append(f"FRAME_EXTRACT_FAILED:S{row['index']:02d}:{suffix}:{error}")
                    continue
                item = {
                    "path": str(frame), "label": f"S{claim['index']:02d} {suffix}",
                    "shot_id": claim["shot_id"], "source_start": row["source_start"],
                    "source_end": row["source_start"] + row["source_duration"],
                    "suffix": suffix, "timestamp": seconds, "draft_segment": row["index"],
                    "timeline_part": part_order[row["index"]], **output_evidence,
                }
                frames.append(item)
            return position, (claim["index"], frames, errors, expected)

        # Claim rows partition the timeline, so jobs have distinct frame paths.
        # Sampling within each claim stays ordered for first-tick recovery.
        sampled = vision_analyzer._call_indexed(list(enumerate(claim_rows)), sample_claim,
                                                load_policy().prep_workers)
        for position in range(len(claim_rows)):
            index, frames, errors, expected = sampled[position]
            claim_frames.setdefault(index, []).extend(frames)
            frame_items.extend(frames)
            frame_issues.extend(errors)
            expected_frames += expected
        result["issues"].extend(frame_issues)
        result["checks"].append({"name": "fresh_source_frames", "status": "FAIL" if frame_issues else "PASS", "count": len(frame_items)})
        if frame_issues or not claim_rows or len(frame_items) < max(2, expected_frames):
            result["warnings"].append("FRESH_FRAME_EVIDENCE_INCOMPLETE")
            result["uncertified"] = True
        else:
            sheet = report_dir / "draft_visual_qc_contact_sheet.jpg"
            if not _prepare_media(vision_analyzer._write_sheet, frame_items, sheet, columns=6, tile_width=260, tile_height=190, ffmpeg=ffmpeg):
                result["issues"].append("CONTACT_SHEET_FAILED")
                result["uncertified"] = True
            else:
                # Keep the overall sheet as evidence, but send bounded
                # semantic batches so one large prompt cannot block all QC.
                batch_size = max(1, int(os.environ.get("JY_POST_QC_BATCH_CLAIMS", "2" if ai_mode else "4")))
                visual_rows = []
                batches = (ai_editor_qc.claim_batches(active_claims, batch_size) if ai_mode else
                           [active_claims[start:start + batch_size] for start in range(0, len(active_claims), batch_size)])
                batch_count = len(batches)
                bindings = {}
                checkpoints = {}
                request_errors = {}
                paper_observations = {}
                approved_observations = {}
                def prepare_batch(job):
                    batch_no, claims = job
                    items = [dict(item, label=(ai_editor_qc.blind_frame_label(local,frame_no,item) if ai_mode else f"S{local:02d} {item['suffix']}"))
                             for local, claim in enumerate(claims, 1)
                             for frame_no,item in enumerate(claim_frames.get(claim["index"], []),1)]
                    chunk_sheet = report_dir / f"draft_visual_qc_contact_sheet_{batch_no:02d}.jpg"
                    # Each claim contributes two frames (mid/end), or one
                    # per action part plus the final end frame.
                    # With a one-claim batch, four columns would leave two
                    # black padding tiles; the vision reviewer can mistake
                    # those empty cells for a black end frame.  Keep the
                    # sheet dense so every visible tile is evidence.
                    chunk_columns = min(4, max(2, len(items)))
                    paper_detail = result["category"] == "zhipin" and any(
                        ai_editor_contract.paper_claims.requirements(c["claim"]) for c in claims)
                    tile = ({"tile_width": 360, "tile_height": 674, "fit": True} if paper_detail else
                            {"tile_width": 420 if ai_mode else 260, "tile_height": 300 if ai_mode else 190})
                    if not vision_analyzer._write_sheet(items, chunk_sheet, columns=chunk_columns, **tile, ffmpeg=ffmpeg):
                        return batch_no, None
                    response = report_dir / f"draft_visual_qc_vision_{batch_no:02d}.json"
                    batch_meta = report_dir / f"draft_visual_qc_batch_{batch_no:02d}.json"
                    batch_meta.write_text(json.dumps({
                        "batch_no": batch_no,
                        "claim_indices": [claim["index"] for claim in claims],
                        "frame_labels": [item["label"] for item in items],
                        "output_samples": [{key: item[key] for key in ("label", "draft_segment", "source_start",
                            "source_end", "requested_output_tick", "output_tick", "target_time", "mapped_source_time",
                            "timestamp")} for item in items if "output_tick" in item],
                        "prompt_version": response_version,
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                    prompt = _prompt(claims, len(items), force_ai=ai_mode)
                    indices = {claim["index"] for claim in claims}
                    windows = [row for claim, cut_rows in claim_rows
                               if claim["index"] in indices for row in cut_rows]
                    bindings[batch_no] = _checkpoint_binding(
                        result["draft_metadata_sha256"], prompt, claims, items, windows)
                    bindings[batch_no]["sheet_layout"] = {"columns": chunk_columns, **tile}
                    checkpoints[batch_no] = report_dir / f"draft_visual_qc_completed_{batch_no:02d}.json"
                    return batch_no, (claims, chunk_sheet, prompt, response)

                prepared = vision_analyzer._prepare_indexed(
                    list(enumerate(batches, 1)), prepare_batch)
                jobs = []
                for batch_no in sorted(prepared):
                    if prepared[batch_no] is None:
                        result["warnings"].append(f"CONTACT_SHEET_FAILED:B{batch_no:02d}")
                        result["uncertified"] = True
                    else:
                        jobs.append((batch_no, prepared[batch_no]))

                def experiment_indices(claims):
                    return [n for n, claim in enumerate(claims, 1) if ai_editor_qc.contract.continuity.is_experiment(
                        (claim.get("ai_segment") or {}).get("continuity_group"))]

                def call_batch(job):
                    batch_no, (claims, chunk_sheet, prompt, response) = job
                    cached = _load_batch_checkpoint(checkpoints[batch_no],
                        bindings[batch_no], len(claims), response_version, experiment_indices(claims))
                    if cached is not None:
                        return True, cached
                    timeout = _remaining_request_timeout()
                    if timeout <= 0:
                        request_errors[batch_no] = {"error_code": "DEADLINE_EXCEEDED"}
                        return False, "QC_STAGE_DEADLINE_EXCEEDED"
                    answer = _call_qc_model(vision_analyzer, chunk_sheet,
                        prompt, response, timeout=timeout, expected_count=len(claims),
                        expected_version=response_version, **({"experiment_indices": experiment_indices(claims)} if experiment_indices(claims) else {}))
                    if answer[0]:
                        _save_batch_checkpoint(checkpoints[batch_no], bindings[batch_no],
                                               answer[1], len(claims), response_version, experiment_indices(claims))
                    else:
                        try:
                            ledger = json.loads(response.with_suffix(".call.json").read_text(encoding="utf-8"))
                            request_errors[batch_no] = {key: ledger.get("last_result", {}).get(key)
                                for key in ("error_code", "http_status", "request_id", "finish_reason", "usage")}
                        except (OSError, ValueError, AttributeError):
                            request_errors[batch_no] = {"error_code": "CALL_FAILED"}
                    return answer

                requests = []
                for job in jobs:
                    batch_no, (claims, _, _, _) = job
                    if experiment_indices(claims):
                        requests.append((batch_no, ("physical", 0), partial(_inspect_experiment_outcomes,
                            vision_analyzer, claims, claim_frames, report_dir, batch_no, ffmpeg)))
                    for claim in claims:
                        i = claim["index"]
                        if claim.get("approved_visual"):
                            requests.append((batch_no, ("approved", i), partial(_inspect_approved_show,
                                vision_analyzer, claim_frames[i], report_dir, i, claim["approved_visual"], ffmpeg)))
                        elif result["category"] == "zhipin":
                            kinds = {f["kind"] for _, f in ai_editor_contract.paper_claims.requirements(claim["claim"])}
                            if kinds:
                                requests.append((batch_no, ("paper", i), partial(_inspect_paper_facts,
                                    vision_analyzer, claim_frames[i], report_dir, i, ffmpeg,
                                    read_labels=bool(kinds & {"quantity", "composition"}),
                                    inspect_water="wet_use" in kinds)))
                    requests.append((batch_no, ("semantic", 0), partial(call_batch, job)))
                workers = vision_analyzer._batch_workers(len(requests))
                result["batch_workers"] = workers
                for batch_no, answers in _completed_review_batches(vision_analyzer, requests, workers):
                    ok, text = answers[("semantic", 0)]
                    for (role, index), observation in answers.items():
                        if role == "paper":
                            paper_observations[index] = observation
                        elif role == "approved":
                            approved_observations[index] = observation
                    claims = prepared[batch_no][0]
                    if not ok:
                        result["response_contract"]["errors"].append(f"B{batch_no:02d}:CALL_FAILED")
                        result["batch_results"].append({
                            "batch_no": batch_no,
                            "claim_indices": [claim["index"] for claim in claims],
                            "status": "FAILED",
                            "error": text[-500:],
                            **request_errors.get(batch_no, {}),
                        })
                        result["warnings"].append(
                            f"POST_DRAFT_VISION_CALL_FAILED:B{batch_no:02d}:" + text[-500:])
                        result["uncertified"] = True
                        continue
                    try:
                        model = _parse_model(text)
                        contract_errors = response_errors(model, len(claims), expected_version=response_version, experiment_indices=experiment_indices(claims))
                        if contract_errors:
                            result["response_contract"]["errors"].extend(
                                f"B{batch_no:02d}:{error}" for error in contract_errors)
                            result["warnings"].append(
                                f"POST_DRAFT_VISION_CONTRACT_INVALID:B{batch_no:02d}:" + ";".join(contract_errors))
                            result["uncertified"] = True
                        else:
                            result["response_contract"]["validated_batches"].append(batch_no)
                        overall = model.get("overall")
                        if overall == "FAIL":
                            result["issues"].append(f"POST_DRAFT_VISUAL_MISMATCH:B{batch_no:02d}:MODEL_OVERALL_FAIL")
                        elif overall == "UNCERTIFIED":
                            result["warnings"].append(f"POST_DRAFT_VISION_UNCERTIFIED:B{batch_no:02d}")
                            result["uncertified"] = True
                        elif overall in {"PASS_WITH_DEGRADED", "PASS_WITH_GAPS"}:
                            result["preview_only_reasons"].append(f"MODEL_PREVIEW:B{batch_no:02d}:{overall}")
                        claim_indices = [claim["index"] for claim in claims]
                        model_rows: dict[int, dict[str, Any]] = {}
                        for raw_row in model.get("segments") or []:
                            if not isinstance(raw_row, dict):
                                continue
                            local_index = int(raw_row.get("index")) if str(raw_row.get("index") or "").isdigit() else 0
                            if 1 <= local_index <= len(claim_indices):
                                index = claim_indices[local_index - 1]
                                if local_index in experiment_indices(claims):
                                    raw_row = {**raw_row, "experiment_output_frames":
                                               ai_editor_qc.experiment_output_frames(claim_frames[index])}
                                model_rows[index] = raw_row
                        if experiment_indices(claims):
                            physical = answers.get(("physical", 0))
                            if physical is None:
                                result["response_contract"]["errors"].append(f"B{batch_no:02d}:EXPERIMENT_PHYSICAL_CALL_FAILED")
                                result["uncertified"] = True
                            for local in experiment_indices(claims):
                                index = claim_indices[local - 1]
                                if index in model_rows:
                                    model_rows[index]["physical_outcome_protocol"] = ai_editor_qc.visual_qc_contract.EXPERIMENT_OUTCOME_PROTOCOL
                                    model_rows[index]["physical_outcomes"] = (physical or {}).get(index, [])
                        result["batch_results"].append({
                            "batch_no": batch_no,
                            "claim_indices": claim_indices,
                            "status": "PARSED",
                            "contract_status": "INVALID" if contract_errors else "VALIDATED",
                            "contract_errors": contract_errors,
                            "returned_local_indices": sorted(
                                int(x.get("index")) for x in model.get("segments") or []
                                if isinstance(x, dict) and str(x.get("index") or "").isdigit()
                            ),
                        })
                        for claim in claims:
                            raw_row = model_rows.get(claim["index"])
                            if not raw_row:
                                result["warnings"].append(f"POST_DRAFT_VISION_MISSING:S{claim['index']:02d}")
                                result["uncertified"] = True
                                continue
                            row = dict(raw_row)
                            row["batch_no"] = batch_no
                            row["batch_index"] = int(raw_row.get("index"))
                            row["index"] = claim["index"]
                            row["claim"] = claim["claim"]
                            row["selection_mode"] = claim["selection_mode"]
                            row["degraded_expected"] = claim["degraded"]
                            row["match_level"] = _normalize_match_level(row)
                            row = ai_editor_qc.apply_presentation_gate(row,claim)
                            if ai_mode and ai_editor_qc.visual_qc_contract.promotion_group_requires_stages(claim.get("ai_segment") or {}):
                                row["member_stage"] = _inspect_member_stage(vision_analyzer, claim_frames[claim["index"]],
                                                                            report_dir, claim["index"], ffmpeg)
                            if ai_mode and carton_landing_required(claim.get('ai_segment') or {}):
                                cut = next(rows[-1] for current,rows in claim_rows if current['index']==claim['index'])
                                endpoint = _prepare_media(_terminal_frame,ffmpeg,cut,float(info.get('fps') or 30),
                                    frame_dir / f"terminal_{claim['index']:03d}.jpg")
                                check = _inspect_carton_landing(vision_analyzer, endpoint,
                                    report_dir / f"terminal_view_{claim['index']:03d}.json",_remaining_request_timeout()) if endpoint else {
                                        'view':'unverified','observation':'末端时间线帧未取得'}
                                row['terminal_check'] = check
                                if not clear_carton_landing(check) and row['match_level'] != 'MISMATCH':
                                    row.update(match_level='INSUFFICIENT_EVIDENCE',visual_ok=False)
                                    row['observed'] += ' 末端单帧：' + check['observation']
                                    row['reason'] += ' 裁切结束时未确认商品完整露出。'
                            check = row.get('terminal_check') or {}
                            phases = ai_editor_qc._action_phases(claim)
                            if check.get('view') in {'unverified', 'uncertain'} or check.get('flap_over_goods') == 'uncertain':
                                row['action_repair'] = 'review'
                                result['response_contract']['errors'].append(f"S{claim['index']:02d}:TERMINAL_FRAME_CALL_FAILED")
                            elif check and not clear_carton_landing(check):
                                reveal = any((phase.get('change') or {}).get('kind') == 'reveal' for phase in phases)
                                row['action_repair'] = 'recut' if reveal else 'replace'
                            elif (phases or ai_editor_qc.contract.presentation.promotion_motion(claim.get('claim'))) and row.get('match_level') in {'MISMATCH','INSUFFICIENT_EVIDENCE'}:
                                action = row.get('action_check') or {}
                                if action.get('actor') in {'camera','hand_only','none'} or action.get('change_visible') is not True:
                                    row['action_repair'] = 'replace'
                                else:
                                    row['action_repair'] = 'recut'
                            experiment = (claim.get("ai_segment") or {}).get("continuity_group")
                            if ai_editor_qc.contract.continuity.is_experiment(experiment):
                                if (not ai_editor_qc.visual_qc_contract.group_events_visible(experiment, model_rows)
                                        and row["match_level"] in {"DIRECT", "ACCEPTABLE_DEGRADED"}):
                                    row.update(match_level="INSUFFICIENT_EVIDENCE",
                                               reason="成稿帧及独立观察未共同确认倒液、可见吸收、纸巾接触提起和口播所需的纸面结果。")
                                if ai_editor_qc.visual_qc_contract.experiment_outcomes_disputed(experiment, model_rows):
                                    row["action_repair"] = "review"
                            else:
                                row = ai_editor_qc.apply_tissue_press_gate(row, category=str(claim.get("category") or ""))
                            if claim.get("approved_visual"):
                                row["evidence_basis"] = "approved_presentation"
                                index = claim["index"]
                                segment = match_data["segments"][index - 1]
                                slots = slots_by_claim[index]
                                cuts = ai_editor_contract.paper_claims.selected_cut_bounds(segment, slots)
                                capture = row["approved_show_evidence"] = approved_observations.get(index, {})
                                visible = ai_editor_contract.sentence_visuals.presentation_visible(
                                    claim["approved_visual"], capture, cuts, row.get("observed"))
                                if row.get("approved_show_seen") is not True or not visible:
                                    if row["match_level"] != "MISMATCH":
                                        row.update(match_level="INSUFFICIENT_EVIDENCE", reason="成稿未确认本句获批准的实际展示。")
                                    if visible or capture.get("state") != "absent" or row.get("approved_show_seen") is True:
                                        row["action_repair"] = "review"
                            elif result["category"] == "zhipin" and ai_editor_contract.paper_claims.requirements(claim["claim"]):
                                index = claim["index"]
                                capture = paper_observations.get(index, {})
                                row["paper_output_evidence"] = capture
                                slots = slots_by_claim[index]
                                segment = match_data["segments"][index - 1]
                                cuts = ai_editor_contract.paper_claims.selected_cut_bounds(segment, slots)
                                covered, missing = ai_editor_contract.paper_claims.output_coverage(
                                    claim["claim"], capture, cuts, observed_cut=row.get("observed"))
                                row["visible_paper_facts"], row["unverified_paper_facts"] = covered, missing
                                if ai_editor_contract.paper_claims.count_disputed(covered, row.get("observed")):
                                    row.update(match_level="INSUFFICIENT_EVIDENCE", action_repair="review",
                                               reason="独立计数和本句对所见商品组的描述不一致，须复看同稿。")
                                elif row["match_level"] == "MISMATCH":
                                    if covered or not capture.get("facts"):
                                        row["action_repair"] = "review"
                                elif not covered:
                                    # Disagreement or missing observations require rereading this cut.
                                    # A jointly rejected, observable cut keeps its existing local refill path.
                                    if row["match_level"] in {"DIRECT", "ACCEPTABLE_DEGRADED"} or not capture.get("facts"):
                                        row["action_repair"] = "review"
                                    row.update(match_level="INSUFFICIENT_EVIDENCE",
                                               reason="本句成稿的独立观察未确认可读规格、可数的商品组或完整动作结果。")
                            row["visual_ok"] = row["match_level"] in {"DIRECT", "ACCEPTABLE_DEGRADED"}
                            visual_rows.append(row)
                            if row["match_level"] == "ACCEPTABLE_DEGRADED":
                                result["degraded_matches"].append({
                                    "index": claim["index"],
                                    "claim": claim["claim"],
                                    "batch_no": batch_no,
                                    "reason": row.get("reason", ""),
                                })
                            elif row["match_level"] == "MISMATCH":
                                result["issues"].append(f"POST_DRAFT_VISUAL_MISMATCH:S{claim['index']:02d}:{row.get('reason','')}")
                            elif row["match_level"] == "INSUFFICIENT_EVIDENCE":
                                result["warnings"].append(f"POST_DRAFT_VISUAL_INSUFFICIENT:S{claim['index']:02d}:{row.get('reason','')}")
                                result["uncertified"] = True
                    except (ValueError, TypeError, AttributeError) as exc:
                        result["response_contract"]["errors"].append(f"B{batch_no:02d}:JSON_INVALID")
                        result["warnings"].append("POST_DRAFT_VISION_JSON_INVALID:" + str(exc))
                        result["uncertified"] = True
                # Requests finish out of order; retain timeline order in the evidence report.
                if ai_mode:
                    action_errors=presentation_selection_errors(match_data.get('segments',[]),visual_rows)
                    for row in visual_rows:
                        if "PROMOTION_MEMBER_ACTION_MISSING" in action_errors.get(row["index"], []):
                            row.update(match_level="INSUFFICIENT_EVIDENCE", visual_ok=False, action_repair=member_repair(row))
                            result["uncertified"] = True
                            result["warnings"].append(f"POST_DRAFT_MEMBER_STAGE_UNVERIFIED:S{row['index']:02d}")
                            if not member_stage_observed(row):
                                result["response_contract"]["errors"].append(f"S{row['index']:02d}:MEMBER_STAGE_INVALID")
                            row["reason"] += " 本句没有独立的商品变化或首次可辨认落点。"
                        if row['index'] in action_errors and row.get('match_level') in {'DIRECT','ACCEPTABLE_DEGRADED'}:
                            row.update(match_level='INSUFFICIENT_EVIDENCE',visual_ok=False)
                            row['reason']=str(row.get('reason') or '')+' 动作检查与绑定的选镜意图或同组检查不一致。'
                            result['warnings'].append(f"POST_DRAFT_PRESENTATION_UNVERIFIED:S{row['index']:02d}")
                            result['uncertified']=True
                result["model_review"] = sorted(visual_rows, key=lambda row: row["index"])
                result["batch_results"].sort(key=lambda row: row["batch_no"])
                result["degraded_matches"].sort(key=lambda row: row["index"])
                result["response_contract"]["validated_batches"].sort()
                if (not result["response_contract"]["errors"] and
                        result["response_contract"]["validated_batches"] == list(range(1, batch_count + 1))):
                    result["response_contract"]["status"] = "VALIDATED"
                result["checks"].append({
                    "name": "independent_visual_match",
                    "status": "FAIL" if any(str(x).startswith("POST_DRAFT_VISUAL_MISMATCH")
                                               for x in result["issues"]) else
                              "UNCERTIFIED" if result["uncertified"] else "PASS",
                    "batches": batch_count,
                    "batch_size_claims": batch_size,
                })
        result["draft_metadata_sha256_final"] = draft_metadata_fingerprint(draft)
        if any(_source_identity(b["path"]) != b["identity"] for b in result["source_bindings"]):
            result["issues"].append("AI_QC_SOURCE_CHANGED_DURING_REVIEW" if ai_mode else "QC_SOURCE_CHANGED_DURING_REVIEW")
            result["uncertified"] = True
        if result["draft_metadata_sha256_final"] != result["draft_metadata_sha256"]:
            result["issues"].append("DRAFT_METADATA_CHANGED_DURING_QC")
            result["uncertified"] = True
        degraded_count = len(result.get("degraded_matches") or [])
        result["match_grade_counts"] = {
            "degraded": degraded_count,
            "mismatch": sum(1 for issue in result["issues"] if str(issue).startswith("POST_DRAFT_VISUAL_MISMATCH")),
        }
        result["material_gap_count"] = len(intentional_gaps)
        result["material_gap_status"] = "HAS_GAPS" if intentional_gaps else "CLEAR"
        result["visual_match_status"] = (
            "FAIL" if any(_hard_issue(issue) for issue in result["issues"]) else
            "UNCERTIFIED" if result["uncertified"] else
            "PASS_WITH_DEGRADED" if degraded_count or result["preview_only_reasons"] else "PASS"
        )
        if any(_hard_issue(issue) for issue in result["issues"]):
            result["status"] = "FAIL"
        elif result["uncertified"]:
            result["status"] = "UNCERTIFIED"
        elif intentional_gaps:
            result["status"] = "PASS_WITH_GAPS"
        elif degraded_count or result["preview_only_reasons"]:
            result["status"] = "PASS_WITH_DEGRADED"
        else:
            result["status"] = "PASS"
        result["visual_observation_status"] = result["status"]
        preview_observed = (result["delivery_mode"] == "preview"
                            and result["status"] in {"PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS"})
        if preview_observed:
            result["status"] = "UNCERTIFIED"
            result["uncertified"] = True
            result["preview_only_reasons"].append("UPSTREAM_DELIVERY_MODE_PREVIEW")
        unknown_mode = result["delivery_mode"] not in {"formal", "preview"}
        if unknown_mode and result["status"] != "FAIL":
            result["status"] = "UNCERTIFIED"
            result["uncertified"] = True
            result["warnings"].append("DELIVERY_MODE_MISSING_OR_INVALID")
        result["release_eligibility"] = (
            "BLOCKED" if unknown_mode
            else "PREVIEW_ONLY" if preview_observed
            else "SHIP_ALLOWED" if result["status"] == "PASS"
            else "PREVIEW_ONLY" if result["status"] in {"PASS_WITH_DEGRADED", "PASS_WITH_GAPS"}
            else "BLOCKED"
        )
    except Exception as exc:  # noqa: BLE001
        result["status"] = "UNCERTIFIED"
        result["uncertified"] = True
        result["issues"].append("POST_DRAFT_QC_EXCEPTION:" + str(exc))
    if "release_eligibility" not in result:
        result["release_eligibility"] = "BLOCKED"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    from orchestrator.vision import evidence_store
    if evidence_store.database() and result.get("selection_sha256"):
        from orchestrator.vision.evidence_import import import_qc
        if result["status"] == "PASS":
            import_qc(match_data.get("manifest") or {}, result, out_path)
        evidence_store.record(match_data.get("manifest") or {}, "final_qc",
                              {"status":result["status"], "report":str(out_path)})
    print(json.dumps({"status": result["status"], "issues": result["issues"][-8:], "output": str(out_path)}, ensure_ascii=False))
    return 0 if result["status"] in {"PASS", "PASS_WITH_DEGRADED", "PASS_WITH_GAPS"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
