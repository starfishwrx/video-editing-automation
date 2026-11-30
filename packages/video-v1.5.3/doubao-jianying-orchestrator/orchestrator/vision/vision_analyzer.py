"""Task-local GLM/Qwen image understanding and description-to-shot matching.

Build labelled contact sheets and send actual image bytes to the configured
vision backend. The default is Volcengine Ark GLM-5.3-Flash
(``glm-5.3-flash``), not GLM-5.3 or ChatGLM3. Validate observations before
downstream selection and evidence checks. The default ``ai_editor`` selector
re-extracts candidate frames for its own pixel review; ``match_sentences``
ranks descriptions for the rule-first and legacy selection routes.

Only the current task's frames are sent.  Nothing is written to the reusable
material library.  A failed vision call remains a hard blocker; it is never
replaced by guessed tags.

Only direct GLM and Qwen HTTP services are supported.
Batch and slot concurrency default to 20 (``JY_VISION_BATCH_WORKERS`` /
``JY_VISION_SLOTS``).
"""
from __future__ import annotations

import json
import base64
import hashlib
import math
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from queue import Queue
from typing import Any, Iterable

from ..runtime.file_safety import file_lock, locked_json_update, private_temp_dir
from ..runtime.json_extract import extract_json, is_blank
from ..runtime.proc_slots import env_float, env_int
from ..runtime.vision_config import transport as _vision_transport
from ..runtime import runtime_policy
from . import material_catalog


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


_DEMO_ROLES = ("direct_evidence", "usage_demo", "visual_metaphor",
               "product_display", "context", "CTA")
_DEMO_PHASES = ("prep", "perform", "result", "static")
VISION_ANALYSIS_VERSION = "product-visual-v3"
_VISION_CACHE_FIELDS = (
    "description", "visual_description", "visual_tags", "evidence_tags",
    "material_protocol", "action_complete", "head_waste", "tail_waste", "analysis_confidence",
    "analysis_source", "status", "analysis_error", "action", "object",
    "result", "role", "evidence_strength", "action_phase", "setup_id",
    "has_subject", "readable_claims", "packaging_claims", "pointed_claims",
    "pointing_to_text", "explicit_pointing", "pointing_action", "gesture",
    "evidence_intervals", "action_segments", "action_complete_source", "text_pass",
    "text_agreed", "pointed_agreed", "rule_checks",
    "visual_observation_complete", "text_reads", "shot_label_sources", "ocr_protocol", "source_sha256",
)
# A long take often holds several demonstrations (hang it, then pull one
# sheet); two frames per shot missed them, so frames follow the shot length.
# SAMPLE_MAX aligns with SHEET_TILES so one contact sheet can keep density on
# long takes without spilling into a second sheet. Override with JY_VISION_SAMPLE_MAX.
SAMPLE_STEP_S = 1.5
SAMPLE_MAX = 12
EVIDENCE_MAX_S = 2.5
SHEET_TILES = 12
_PORTRAIT_TILE = (360, 640)
_LANDSCAPE_TILE = (480, 270)
_TEXT_PORTRAIT_TILE = (720, 1280)
_TEXT_LANDSCAPE_TILE = (1280, 720)
_LABEL_H = 34


def _demo_action_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """从视觉结果里摘出 DEMO_ACTIONS V0.2 要求的素材侧字段。

    只在模型**确实给了值**时才写键 —— `demo_actions.judge()` 用「键不存在」
    区分「这是旧分析结果（放行但要标注）」和「模型明确说了主体不存在/没有
    可见结果（要拦）」。写 None 会把后者也归进旧结果，闸门就失效了。

    `result` 是例外：它显式为 null 是有意义的信息（只有动作、没有可见结果），
    所以模型给了 null 就写 null 并把强度压到 C —— 这正是「抚摸面层不得当
    事实证明」那条规则的落点。
    """
    out: dict[str, Any] = {}
    action = str(raw.get("action") or "").strip()
    if action:
        out["action"] = action
    obj = str(raw.get("object") or "").strip()
    if obj:
        out["object"] = obj
    if "result" in raw:
        result = raw.get("result")
        result = str(result).strip() if result is not None else None
        out["result"] = result or None
    role = str(raw.get("role") or "").strip()
    if role in _DEMO_ROLES:
        out["role"] = role
    strength = str(raw.get("evidence_strength") or "").strip().upper()[:1]
    if strength in ("A", "B", "C"):
        # result 为空时不得为 A（DEMO_ACTIONS_V0.2 §5 门禁）：
        # 没有可见结果就没有直接证据，模型高报也要压回去。
        if strength == "A" and not out.get("result"):
            strength = "C"
        out["evidence_strength"] = strength
    phase = str(raw.get("action_phase") or "").strip().lower()
    if phase in _DEMO_PHASES:
        out["action_phase"] = phase
    setup = str(raw.get("setup_id") or "").strip()
    if setup:
        out["setup_id"] = setup
    if "has_subject" in raw:
        out["has_subject"] = raw.get("has_subject") is True
    for key in ("readable_claims", "packaging_claims", "pointed_claims"):
        if key in raw:
            value = raw.get(key)
            if isinstance(value, (list, tuple)):
                out[key] = [str(item).strip() for item in value if str(item).strip()]
            elif str(value or "").strip():
                out[key] = [str(value).strip()]
    for key in ("pointing_to_text", "explicit_pointing"):
        if key in raw:
            out[key] = raw.get(key) is True
    for key in ("pointing_action", "gesture"):
        value = str(raw.get(key) or "").strip()
        if value:
            out[key] = value
    return out


def _evidence_intervals(raw: Any, shot: dict[str, Any], frame: dict[str, Any] | None,
                        *, evidence: bool) -> list[dict[str, Any]]:
    """Keep model-provided evidence windows only when they are auditable.

    The vision call may return a tighter interval than the representative
    frame.  It is still bounded to the detected shot window and discarded when
    it is malformed.  A representative-frame fallback keeps older model
    responses useful while preserving a traceable source timestamp.
    """
    if not evidence:
        return []
    start = _number(shot.get("source_start"))
    end = max(start, _number(shot.get("source_end"), start))
    intervals: list[dict[str, Any]] = []
    values = raw if isinstance(raw, list) else [raw]
    for value in values:
        if not isinstance(value, dict):
            continue
        left = max(start, _number(value.get("start"), start))
        right = min(end, _number(value.get("end"), end))
        if right <= left:
            continue
        record = {"start": round(left, 3), "end": round(right, 3)}
        if value.get("frame_path"):
            record["frame_path"] = str(value["frame_path"])
        intervals.append(record)
    if intervals:
        return intervals
    if frame:
        center = _number(frame.get("timestamp"))
        return [{"start": round(max(start, center - 0.25), 3),
                 "end": round(min(end, center + 0.25), 3),
                 "frame_path": frame["path"], "frame_time": round(center, 3)}]
    return []


def _json_from_text(text: str) -> Any:
    """Parse a JSON array/object from the provider final response.

    Tolerates ```json fences, bare arrays/objects and trailing prose; the
    first complete structured value wins.  Empty text raises
    ``EmptyResponseError`` (a ``ValueError``).
    """
    return extract_json(text)


def _load_image(path: Path, width: int, height: int):
    """Load/resize a frame with OpenCV, falling back to Pillow."""
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
        # OpenCV's path APIs on Windows do not reliably support Unicode.
        # Python opens the path; OpenCV only receives the encoded bytes.
        image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        return cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    except Exception:
        try:
            from PIL import Image  # type: ignore
            import numpy as np  # type: ignore
            image = Image.open(path).convert("RGB").resize((width, height))
            return np.asarray(image)[:, :, ::-1].copy()
        except Exception:
            return None


def _fit_size(width: int, height: int, box_w: int, box_h: int) -> tuple[int, int]:
    scale = min(box_w / max(1, width), box_h / max(1, height))
    return max(1, int(width * scale)), max(1, int(height * scale))


def _write_sheet(items: list[dict[str, Any]], output: Path, *, columns: int = 4,
                 tile_width: int = 320, tile_height: int = 220,
                 ffmpeg: str | None = None, fit: bool = False,
                 font_size: int | None = None) -> bool:
    """Create one labelled contact sheet for a vision call.

    ``fit`` keeps each frame's aspect ratio and pads the rest of the tile:
    stretching a 9:16 frame into a landscape tile made packaging text
    unreadable.
    """
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        # Pillow is present in the Mac validation environment even when the
        # optional OpenCV wheel is absent.  Keep the sheet format identical so
        # Windows and Mac produce the same labelled visual input.
        try:
            from PIL import Image, ImageDraw, ImageFont  # type: ignore
        except Exception:
            # Windows production Python intentionally has no NumPy/Pillow
            # requirement.  JianYing bundles ffmpeg, so use its image2/tile
            # filters as a dependency-free fallback and draw a numeric label
            # that is mapped to shot_id in the prompt.
            command = ffmpeg or os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
            if not command:
                return False
            tile_dir = output.parent / (output.stem + "_tiles")
            try:
                tile_dir.mkdir(parents=True, exist_ok=True)
                for index, item in enumerate(items, 1):
                    shutil.copyfile(item["path"], tile_dir / f"tile_{index:04d}.jpg")
                rows = max(1, (len(items) + columns - 1) // columns)
                if fit:
                    vf = (
                        f"scale={tile_width}:{tile_height - 34}:force_original_aspect_ratio=decrease,"
                        f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-34-ih)/2:color=0x191919,"
                        f"tile={columns}x{rows}"
                    )
                else:
                    vf = (
                        f"scale={tile_width}:{tile_height - 34},"
                        f"drawbox=y={tile_height - 34}:h=34:color=black@1:t=fill,"
                        f"tile={columns}x{rows}"
                    )
                proc = subprocess.run(
                    [str(command), "-y", "-hide_banner", "-loglevel", "error",
                     "-framerate", "1", "-i", str(tile_dir / "tile_%04d.jpg"),
                     "-vf", vf, "-frames:v", "1", str(output)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120, check=False,
                )
                return proc.returncode == 0 and output.is_file() and output.stat().st_size > 0
            except (OSError, subprocess.SubprocessError, shutil.Error):
                return False
            finally:
                shutil.rmtree(tile_dir, ignore_errors=True)
        rows = max(1, (len(items) + columns - 1) // columns)
        canvas = Image.new("RGB", (columns * tile_width, rows * tile_height), (25, 25, 25))
        draw = ImageDraw.Draw(canvas)
        font = None
        if font_size:
            try:
                font = ImageFont.load_default(size=font_size)
            except Exception:
                font = None
        if font is None:
            try:
                font = ImageFont.load_default()
            except Exception:
                font = None
        for index, item in enumerate(items):
            row, col = divmod(index, columns)
            x, y = col * tile_width, row * tile_height
            try:
                image = Image.open(item["path"]).convert("RGB")
                if fit:
                    size = _fit_size(image.width, image.height, tile_width, tile_height - 34)
                    image = image.resize(size)
                    canvas.paste(image, (x + (tile_width - size[0]) // 2,
                                         y + (tile_height - 34 - size[1]) // 2))
                else:
                    canvas.paste(image.resize((tile_width, tile_height - 34)), (x, y))
            except Exception:
                draw.text((x + 8, y + 60), "FRAME_UNREADABLE", fill=(255, 0, 0), font=font)
            draw.rectangle((x, y + tile_height - 34, x + tile_width, y + tile_height), fill=(0, 0, 0))
            label_y = y + tile_height - 34 + max(2, (34 - font_size) // 2) if font_size else y + tile_height - 25
            draw.text((x + 5, label_y), str(item["label"])[:42],
                      fill=(255, 255, 255), font=font)
        output.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output, quality=90)
        return output.is_file() and output.stat().st_size > 0
    rows = max(1, (len(items) + columns - 1) // columns)
    canvas = np.zeros((rows * tile_height, columns * tile_width, 3), dtype=np.uint8)
    canvas[:] = (25, 25, 25)
    for index, item in enumerate(items):
        row, col = divmod(index, columns)
        x, y = col * tile_width, row * tile_height
        if fit:
            try:
                raw = cv2.imdecode(np.fromfile(item["path"], dtype=np.uint8), cv2.IMREAD_COLOR)
            except (OSError, ValueError, cv2.error):
                raw = None
            image = None
            if raw is not None:
                w, h = _fit_size(raw.shape[1], raw.shape[0], tile_width, tile_height - 34)
                image = cv2.resize(raw, (w, h), interpolation=cv2.INTER_AREA)
        else:
            image = _load_image(Path(item["path"]), tile_width, tile_height - 34)
        if image is None:
            cv2.putText(canvas, "FRAME_UNREADABLE", (x + 8, y + 60),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 1, cv2.LINE_AA)
        elif fit:
            h, w = image.shape[:2]
            ox, oy = x + (tile_width - w) // 2, y + (tile_height - 34 - h) // 2
            canvas[oy:oy + h, ox:ox + w] = image
        else:
            canvas[y:y + tile_height - 34, x:x + tile_width] = image
        label = str(item["label"])
        cv2.rectangle(canvas, (x, y + tile_height - 34),
                      (x + tile_width, y + tile_height), (0, 0, 0), -1)
        cv2.putText(canvas, label[:42], (x + 5, y + tile_height - 12),
                    cv2.FONT_HERSHEY_SIMPLEX, font_size / 30 if font_size else 0.43,
                    (255, 255, 255), 2 if font_size else 1, cv2.LINE_AA)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        ok, encoded = cv2.imencode(output.suffix or ".jpg", canvas)
        if not ok:
            return False
        output.write_bytes(encoded.tobytes())
        return output.is_file() and output.stat().st_size > 0
    except (OSError, ValueError, cv2.error):
        return False


def _vision_summary(batches: list[Any], responses: list[dict[str, Any]],
                    errors: list[dict[str, Any]], *, partial: bool) -> dict[str, Any]:
    """Describe the batch run as it stands, including a partial one.

    The incremental persist writes this before each batch, so a file left
    behind by a failed run reports how many batches actually returned instead
    of carrying a stale count from an earlier attempt.
    """
    transport = _vision_transport()
    summary = {
        "provider": {"volc_glm": "volc_chat", "qwen": "qwen_compatible"}[transport],
        "transport": transport,
        "batch_count": len(batches),
        "responses": list(responses),
        "errors": list(errors),
        "partial": partial,
    }
    if transport == "volc_glm":
        summary["model"] = _volc_settings()["model"]
    elif transport == "qwen":
        summary["model"] = _qwen_settings()["model"]
    return summary


_PROGRESS_LOCK = threading.Lock()


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _persist(report_dir: Path, analysis: dict[str, Any]) -> None:
    """Write shot_candidates.json incrementally, after every batch.

    v1.3.20: this used to be the single write after the last batch, so one
    batch that hung or timed out discarded every already-validated row from
    the batches before it.  Persisting per batch makes the surviving work
    usable even when a later batch fails.  Readers (monitors, the next run)
    must never see a half-written file, hence the atomic replace.
    """
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        summary = analysis.get("vision_analysis")
        partial = isinstance(summary, dict) and summary.get("partial") is True
        options = {"separators": (",", ":")} if partial else {"indent": 2}
        _atomic_write(report_dir / "shot_candidates.json",
                      json.dumps(analysis, ensure_ascii=False, **options))
    except OSError:
        pass


def _progress(report_dir: Path, **fields: Any) -> None:
    """Where the analysis is right now, so a killed run says which step hung."""
    path = report_dir / "vision_progress.json"
    with _PROGRESS_LOCK:
        try:
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
            state = state if isinstance(state, dict) else {}
            state.update(fields)
            state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            state["pid"] = os.getpid()
            report_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2))
        except OSError:
            pass


def needs_vision(row: dict[str, Any]) -> bool:
    """动作没认证完，或包装文字的高清复核还没做完。CLI 与 enrich 共用这一个判据。"""
    return row.get("status") != "ready_for_matching" or row.get("text_pass") in ("pending", "failed")


def _hold_text(row: dict[str, Any], items: list[dict[str, Any]]) -> None:
    """排进高清文字复核：低清读到的字在复核完成前不算证据，复核要看的帧记在行上供续跑。"""
    row["text_pass"] = "pending"
    row["text_request_frames"] = [
        {"path": str(item["path"]), "timestamp": _number(item.get("timestamp")),
         "orientation": item.get("orientation") or "landscape"}
        for item in items if item.get("path")]
    row["readable_claims"] = []
    row["pointed_claims"] = []


def _resume_text_items(row: dict[str, Any]) -> list[dict[str, Any]]:
    """续跑文字复核要看的帧；旧文件没记就退回审核帧/抽样帧。帧文件都不在时返回空。"""
    raw = [f for f in row.get("text_request_frames") or [] if isinstance(f, dict)]
    if not raw:
        intervals = [i for i in row.get("evidence_intervals") or [] if isinstance(i, dict)]
        raw = [{"path": i.get("frame_path"), "timestamp": i.get("frame_time")}
               for i in intervals[:1] if i.get("frame_path")]
    if not raw:
        raw = [f for f in row.get("vision_frames") or [] if isinstance(f, dict)][:1]
    items = []
    for frame in raw[:2]:
        path = str(frame.get("path") or "")
        if not path or not Path(path).is_file():
            continue
        items.append({"path": path, "timestamp": _number(frame.get("timestamp")),
                      "orientation": frame.get("orientation") or _orientation(path),
                      "shot_id": str(row.get("shot_id") or "")})
    return items


def _vision_cache_path(report_dir: Path) -> Path:
    """Resolve the cross-task visual understanding cache.

    A task report remains the source of truth for its own result.  This cache is
    only a reusable accelerator, so it lives beside the queue work root and is
    invalidated by the source signature, shot window, model, or analyzer
    version.  ``JY_VISION_CACHE_DIR`` lets the Windows worker place it on a
    persistent local/NAS cache without changing task manifests.
    """
    configured = str(os.environ.get("JY_VISION_CACHE_DIR") or "").strip()
    if configured:
        root = Path(configured).expanduser()
    else:
        work_root = _queue_work_root(report_dir)
        if work_root is not None:
            root = work_root / ".cache"
        else:
            local = os.environ.get("LOCALAPPDATA", "").strip()
            root = (Path(local) if local else Path.home() / ".cache") / "JianyingVideoAutomation" / "vision"
    return root / "material_vision.json"


def _queue_work_root(report_dir: Path) -> Path | None:
    for parent in report_dir.resolve().parents:
        if parent.name.lower() == "work":
            return parent
    pipeline = os.environ.get("JY_PIPE_ROOT", "").strip()
    return Path(pipeline).expanduser().resolve() / "work" if pipeline else None


def _product_cache_lock(manifest: dict[str, Any], analysis: dict[str, Any], cache_path: Path) -> Path:
    identity = {field: str(manifest.get(field) or "").strip()
                for field in ("product_id", "product", "brand", "category", "sku")}
    if not any(identity.values()):
        identity["sources"] = sorted({str(row.get("video") or "")
            for row in analysis.get("shots", []) if isinstance(row, dict)})
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return cache_path.parent / "inflight" / digest


def _seed_legacy_vision_cache(manifest: dict[str, Any], analysis: dict[str, Any],
                              report_dir: Path, cache_path: Path) -> None:
    """Import matching observations from the old per-task caches, never task match decisions."""
    shared = _load_vision_cache(cache_path)
    wanted = {_vision_cache_key(manifest, row) for row in analysis.get("shots", [])
              if isinstance(row, dict)} - set(shared) - {""}
    if not wanted:
        return
    paths = {report_dir.parent.parent / ".cache" / "material_vision.json"}
    work_root = _queue_work_root(report_dir)
    if work_root is not None and work_root.is_dir():
        # Only the queue's immediate task directories, never a recursive report/media scan.
        paths.update(task / ".cache" / "material_vision.json"
                     for task in work_root.iterdir() if task.is_dir() and task.name != ".cache")
    imported = {}
    for path in sorted(paths):
        if path == cache_path or not path.is_file():
            continue
        for key, row in _load_vision_cache(path).items():
            if key in wanted and isinstance(row, dict):
                projection = _cache_projection(row)
                if projection is not None:
                    imported[key] = projection
        wanted.difference_update(imported)
        if not wanted:
            break
    if imported:
        _save_vision_cache(cache_path, imported)


_SHEET_BOUNDARY_RULE = ("每个 shot_id 只能依据映射给它的编号格子描述，不能把相邻镜头的动作或结果归到本镜头；"
                        "没有编号的黑色填充格不是素材帧。判断全黑或无动作前逐格核对该镜头实际编号，"
                        "只能报告该镜头的实际可见内容，不确定就保留不确定。")


def _analysis_rules(manifest: dict[str, Any]) -> list[str]:
    if material_catalog.enabled(manifest):
        return []
    try:
        from .. import rulepack
        rules = list(rulepack.prompt_rules(manifest, "analysis"))
    except Exception:
        rules = []
    return [*rules, _SHEET_BOUNDARY_RULE]


def _keyed_rules(manifest: dict[str, Any]) -> list[str]:
    if material_catalog.enabled(manifest):
        return [material_catalog.PROTOCOL]
    try:
        from .. import rulepack
        return rulepack.keyed_analysis_rules(manifest)
    except Exception:
        return []


def _rule_checks(manifest: dict[str, Any]) -> dict[str, list[str]]:
    if material_catalog.enabled(manifest):
        return {}
    try:
        from .. import rulepack
        pairs = rulepack.analysis_rechecks(manifest)
        strict = {_rule["text"] for _rule in rulepack.for_manifest(manifest).get("analysis_prompt_rules") or []
                  if isinstance(_rule, dict) and _rule.get("recheck_pixels") is True}
    except Exception:
        pairs, strict = [], set()
    pairs.append((_SHEET_BOUNDARY_RULE, ["全黑", "黑画面"]))
    return {("pixels:" if text in strict else "") + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]: words
            for text, words in pairs}


_RECHECK_FIELDS = ("description", "visual_description", "visual_tags", "evidence_tags",
                   "action", "object", "result")


def _needs_recheck(row: dict[str, Any] | None, checks: dict[str, list[str]]) -> bool:
    """旧观察没按某条新分析要求看过，且描述里沾着这条要求关心的词。"""
    done = set((row or {}).get("rule_checks") or [])
    words = [w for rid, ws in checks.items() if rid not in done for w in ws]
    if not words:
        return False
    parts = [str(v) for f in _RECHECK_FIELDS for v in _as_list((row or {}).get(f))]
    parts += [f"{s.get('action') or ''}{s.get('result') or ''}"
              for s in (row or {}).get("action_segments") or [] if isinstance(s, dict)]
    observed = "。".join(parts)
    return any(w in observed for w in words)


def _recheck_policy() -> str:
    """分析要求增量复核策略。

    - ``reuse``（默认）：缓存键一致且已有可用描述时，只盖章 ``rule_checks`` 复用，
      不再整段调视觉。卫品 ``recheck`` 词很宽时避免每升一次规则就重看整池。
    - ``vision``：命中 ``recheck`` 词就重新看图（旧行为）。
    - ``off``：忽略增量复核。
    """
    raw = os.environ.get("JY_VISION_RECHECK", "reuse").strip().lower()
    if raw in {"0", "off", "false", "no", "none"}:
        return "off"
    if raw in {"vision", "force", "1", "true", "yes", "full"}:
        return "vision"
    return "reuse"


def _stamp_rule_checks(row: dict[str, Any], checks: dict[str, list[str]]) -> dict[str, Any]:
    if not checks:
        return row
    return {**row, "rule_checks": sorted(checks)}


def _resolve_recheck(row: dict[str, Any] | None, checks: dict[str, list[str]]
                     ) -> tuple[dict[str, Any] | None, str]:
    """返回 ``(观察, 处置)``：``keep`` / ``stamp`` / ``redo``。"""
    if not isinstance(row, dict) or not _needs_recheck(row, checks):
        return row, "keep"
    policy = _recheck_policy()
    if policy == "off":
        return _stamp_rule_checks(row, checks), "stamp"
    ready = (row.get("status") == "ready_for_matching"
             and bool(str(row.get("description") or "").strip()))
    pixel_checks = {key: words for key, words in checks.items() if key.startswith("pixels:")}
    if policy == "reuse" and ready and not _needs_recheck(row, pixel_checks):
        return _stamp_rule_checks(row, checks), "stamp"
    return None, "redo"


def _vision_cache_key(manifest: dict[str, Any], shot: dict[str, Any],
                      rules: list[str] | None = None, *, transport_override: str | None = None,
                      model_override: str | None = None) -> str:
    source = str(shot.get("video") or "").strip()
    if not source:
        return ""
    try:
        path = Path(source).expanduser().resolve()
        stat = path.stat()
        signature = {"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}
        source = str(path)
    except OSError:
        return ""
    from ..media import frame_quality
    identity = {
        "version": VISION_ANALYSIS_VERSION,
        "profile": "volc",  # Fixed legacy disk-key namespace; not runtime configuration.
        "product": str(manifest.get("product_id") or manifest.get("product")
                        or manifest.get("brand") or "").strip(),
        "video": source,
        "signature": signature,
        "source_start_us": int(round(_number(shot.get("source_start")) * 1_000_000)),
        "source_end_us": int(round(_number(shot.get("source_end")) * 1_000_000)),
        "analysis_rules": hashlib.sha256(json.dumps(
            _keyed_rules(manifest) if rules is None else rules,
            ensure_ascii=False).encode("utf-8")).hexdigest()[:16],
        # Sampling grid + quality gate are part of the observation protocol.
        # Changing them must not reuse stale contact-sheet answers.
        "frame_protocol": {
            "step_s": SAMPLE_STEP_S,
            "sample_max": env_int("JY_VISION_SAMPLE_MAX", SAMPLE_MAX, minimum=2),
            "quality": frame_quality.FRAME_QUALITY_VERSION if frame_quality.enabled() else "off",
        },
    }
    if str(manifest.get("sku") or "").strip():
        identity["sku"] = str(manifest["sku"]).strip()
    transport = _vision_transport(transport_override)
    identity["transport"] = transport
    if transport == "qwen":
        cfg = _qwen_settings()
        identity["model"] = cfg["model"]
        identity["endpoint"] = cfg["base_url"]
    else:
        identity["model"] = model_override or os.environ.get("JY_VISION_MODEL", "").strip() or "glm-5.3-flash"
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _load_vision_cache(path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_vision_cache(path: Path, cache: dict[str, dict[str, Any]],
                       *, changed_keys: set[str] | None = None) -> bool:
    """并行任务共用这一份缓存：加锁合并写，不让后写的进程抹掉别人刚存的观察。"""
    def merge(disk: Any) -> dict[str, Any]:
        disk = dict(disk) if isinstance(disk, dict) else {}
        updates = cache if changed_keys is None else {k: cache[k] for k in changed_keys if k in cache}
        disk.update(updates)
        cache.update({k: v for k, v in disk.items() if k not in cache})
        return disk

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        locked_json_update(path, merge, default={}, indent=None, timeout=120)
        return True
    except ValueError:
        # A corrupt shared file is not permission to replace it with this
        # process's potentially stale snapshot.
        return False
    except (OSError, TimeoutError):
        return False


def _text_pass_enabled() -> bool:
    return os.environ.get("JY_VISION_TEXT_PASS", "1").strip().lower() not in (
        "0", "false", "no", "off")


_TEXT_SPLIT = re.compile(r"[\s*·•^＊、，,;；|/]+")
_TEXT_NOISE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def _text_key(atom: str) -> str:
    return _TEXT_NOISE.sub("", atom).upper().replace("O", "0")


def agreed_text(reads: list[list[str]]) -> list[str]:
    """Phrases every independent read agrees on.

    Small packaging print comes back different on each read ("0致敏" read as
    "0酒精"), while text that is actually legible repeats; keeping only the
    agreement stops a misread from becoming package evidence.
    """
    if not reads:
        return []
    atoms = [[a for item in read for a in _TEXT_SPLIT.split(str(item)) if _text_key(a)]
             for read in reads]
    others = [{_text_key(a) for a in atoms[i]} | {_text_key(str(item)) for item in reads[i]}
              for i in range(1, len(reads))]
    kept: list[str] = []
    seen: set[str] = set()
    for atom in atoms[0]:
        key = _text_key(atom)
        if key in seen or not all(key in other for other in others):
            continue
        seen.add(key)
        kept.append(atom.strip())
    return kept


def apply_cross_shot_text(shots: list[dict[str, Any]]) -> None:
    """Package text counts as read only when other shots of the task read it too.

    The same pack shows up in many takes, so legible print repeats; a phrase
    found in one take only is treated as unread (a gap, never evidence).
    """
    minimum = env_int("JY_VISION_TEXT_MIN_SHOTS", 2, minimum=1)
    counts: dict[str, int] = {}
    for row in shots:
        if row.get("excluded_from_pool") or row.get("text_pass") in ("pending", "failed"):
            continue
        for key in {_text_key(a) for a in row.get("text_agreed") or []}:
            counts[key] = counts.get(key, 0) + 1
    for row in shots:
        if "text_agreed" not in row:
            continue
        if row.get("excluded_from_pool") or row.get("text_pass") in ("pending", "failed"):
            row.update(readable_claims=[], pointed_claims=[])
            continue
        keep = {_text_key(a) for a in row["text_agreed"] if counts.get(_text_key(a), 0) >= minimum}
        row["readable_claims"] = [a for a in row["text_agreed"] if _text_key(a) in keep]
        row["pointed_claims"] = [a for a in row.get("pointed_agreed") or [] if _text_key(a) in keep]


def _cache_projection(row: dict[str, Any]) -> dict[str, Any] | None:
    """Keep only stable visual facts; never cache task-local frame paths/status noise."""
    if not _reusable_visual_observation(row):
        return None
    projection = {field: row[field] for field in _VISION_CACHE_FIELDS if field in row}
    if isinstance(projection.get("evidence_intervals"), list):
        projection["evidence_intervals"] = [
            {k: v for k, v in item.items() if k != "frame_path"}
            for item in projection["evidence_intervals"] if isinstance(item, dict)]
    return projection


def _qwen_ocr_override():
    model = os.environ.get("JY_OCR_MODEL", "").strip()
    if model and _vision_transport() == "qwen":
        return {**_qwen_settings(), "model":model}
    return None


def _ocr_protocol():
    qwen = _vision_transport() == "qwen"
    cfg = (_qwen_ocr_override() or _qwen_settings()) if qwen else (
        (_text_settings() if os.environ.get("JY_VISION_TEXT_DISABLE") != "1" else None)
        or _volc_settings())
    return hashlib.sha256(json.dumps(["hires-two-reads-v1", cfg["base_url"], cfg["model"]],
                                     ensure_ascii=False).encode()).hexdigest()


def _needs_text_backfill(row: dict[str, Any]) -> bool:
    return (_text_pass_enabled() and (row.get("action_complete") is True or material_catalog.enabled(row))
            and (row.get("text_pass") not in ("hires", "not_applicable", "unconfirmed")
                 or (row.get("text_pass") == "hires" and row.get("ocr_protocol")
                     and row["ocr_protocol"] != _ocr_protocol())
                 or (row.get("text_pass") == "hires" and not row.get("ocr_protocol")
                     and (_qwen_ocr_override() or (_vision_transport() != "qwen" and _text_settings())))))


def _reusable_visual_observation(row: dict[str, Any]) -> bool:
    if material_catalog.enabled(row):
        return (row.get("status") == "ready_for_matching" and row.get("visual_observation_complete") is True
                and bool(row.get("description")) and bool(row.get("visual_tags")))
    if row.get("status") == "ready_for_matching" and row.get("action_complete") is True:
        return True
    # An explicit unusable observation is still a completed model call. Reuse
    # the rejection without promoting it into the matching pool or calling again.
    return (row.get("visual_observation_complete") is True
            and row.get("action_complete") is False
            and row.get("status") == "pending_analysis"
            and bool(row.get("description"))
            and bool(row.get("visual_tags"))
            and (bool(row.get("evidence_tags")) or row.get("evidence_tags") == [])
            and _number(row.get("analysis_confidence")) > 0)


UNAUDITABLE_ERROR = "vision response lacks auditable description/tags/confidence"
UNAUDITABLE_WARNING = "shot_skipped_unauditable"
FORMAT_WARNING = "shot_skipped_invalid_format"
EXCLUSION_WARNINGS = (UNAUDITABLE_WARNING, FORMAT_WARNING)


def _reask_limit() -> int:
    """Extra single-shot asks for an unauditable answer (bounded: 0..2)."""
    return max(0, min(2, env_int("JY_VISION_REASK_LIMIT", 2, minimum=0)))


def _reask_max_shots(total: int) -> int:
    """At most this many shots per product may be re-asked or excluded.

    One or two odd answers are a model slip; many are a systemic fault that must
    stay blocking rather than be re-asked or hidden shot by shot.
    """
    return max(1, min(24, total // 100))


def logged_pool_exclusions(analysis: dict[str, Any]) -> set[str]:
    """Shot ids removed from the candidate pool with a logged, non-blocking warning.

    A row only counts when the row itself is flagged *and* the analysis carries
    the matching warning; neither alone relaxes readiness.
    """
    warned = {str(w.get("shot_id")) for w in analysis.get("warnings") or []
              if isinstance(w, dict) and w.get("type") in EXCLUSION_WARNINGS}
    return {str(row.get("shot_id")) for row in analysis.get("shots") or []
            if isinstance(row, dict) and row.get("excluded_from_pool") is True
            and row.get("status") != "ready_for_matching"
            and str(row.get("shot_id")) in warned}


def usable_pool(shots, excluded):
    if not excluded:
        return bool(shots)
    return (len(excluded) <= _reask_max_shots(len(shots))
            and any(str(row.get("shot_id")) not in excluded and not needs_vision(row)
                    for row in shots))


def _retain_exclusion(shot, warning, cached, key):
    if not key or not _reask_limit() or shot.get("exclusion_cache_key") != key:
        return False
    reusable = _reusable_visual_observation(cached or {})
    if warning["type"] == UNAUDITABLE_WARNING:
        return (not reusable and shot.get("exclusion_reason") == "VISION_UNAUDITABLE_AFTER_REASK"
                and warning.get("reasks") in (1, 2))
    from .vision_client import EXHAUSTED_FORMAT_ERRORS
    from . import evidence_store
    if (warning.get("error_code") not in EXHAUSTED_FORMAT_ERRORS.values()
            or shot.get("exclusion_reason") != warning["error_code"] or warning.get("attempts") != 2
            or warning.get("source_sha256") != evidence_store.identity(shot["video"])):
        return False
    if warning.get("phase") == "text":
        return (warning.get("ocr_protocol") == _ocr_protocol() and _text_pass_enabled()
                and (not reusable or _needs_text_backfill(cached)))
    return warning.get("phase") == "vision" and not reusable


def _apply_cached_visual(row: dict[str, Any], cached: dict[str, Any], key: str) -> None:
    if material_catalog.enabled(cached):
        for field in _VISION_CACHE_FIELDS:
            row.pop(field, None)
    for field in _VISION_CACHE_FIELDS:
        if field in cached:
            row[field] = cached[field]
    row["analysis_cache_hit"] = True
    row["analysis_cache_key"] = key


def _annotate_shot_labels(manifest: dict[str, Any], shots: list[dict[str, Any]]) -> None:
    """品类规则把可见卖点补进标签（不读文件夹名）；缓存命中和新分析都走这里。"""
    if material_catalog.enabled(manifest):
        return
    try:
        from .. import rulepack
        rules = rulepack.for_manifest(manifest)
    except Exception:
        return
    if not rules.get("shot_label_rules"):
        return
    for shot in shots:
        if not isinstance(shot, dict) or not shot.get("description"):
            continue
        rulepack.annotate_shot_labels(shot, rules)


def _run_vision(sheet: Path | None, prompt: str, output: Path, *,
                timeout: int, validator=None, max_attempts: int = 2) -> tuple[bool, str]:
    """Dispatch a direct HTTP call; unsupported transports never fall back."""
    caller = _run_qwen_chat if _vision_transport() == "qwen" else _run_volc_chat
    return caller(sheet, prompt, output, timeout=timeout,
                  validator=validator, max_attempts=max_attempts)


EMPTY_RESPONSE = "vision model returned an empty response"


def _contact_sheet_source() -> str:
    return {"volc_glm": "volc_glm_contact_sheet_v3",
            "qwen": "qwen_contact_sheet_v3"}[_vision_transport()]


def _requested_batch_workers() -> int:
    _vision_transport()
    return runtime_policy.load_policy().api_workers


def _batch_workers(batch_count: int) -> int:
    return max(1, min(_requested_batch_workers(), max(1, batch_count)))


def _iter_indexed(jobs: list[Any], fn, workers: int):
    """Yield completed jobs so the caller can validate and checkpoint immediately."""
    if workers <= 1 or len(jobs) <= 1:
        for job in jobs:
            yield fn(job)
        return
    with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        futures = [pool.submit(fn, job) for job in jobs]
        for future in as_completed(futures):
            yield future.result()


def _call_indexed(jobs: list[Any], fn, workers: int) -> dict[int, Any]:
    return dict(_iter_indexed(jobs, fn, workers))


def _prepare_with_slot(fn, job):
    with runtime_policy.media_slot(
            timeout=env_float("JY_VISION_PREP_TIMEOUT", 600.0)) as handle:
        if not handle.acquired:
            raise TimeoutError("VISION_PREP_SLOT_TIMEOUT")
        return fn(job)


def _prepare_indexed(jobs: list[Any], fn, *, on_done=None) -> dict[int, Any]:
    """Finish all inputs when packing the next stage depends on the whole set."""
    found = {}
    workers = runtime_policy.load_policy().prep_workers
    for index, value in _iter_indexed(jobs, lambda job: _prepare_with_slot(fn, job), workers):
        found[index] = value
        if on_done is not None:
            on_done(len(found), len(jobs))
    return found


def _iter_prepared_requests(jobs, prepare, request, workers, *, on_prepared):
    """Give each ready sheet to the request pool after releasing its media slot."""
    if not jobs:
        return
    completed = Queue()
    pending = {}
    prepared = 0
    media_workers = min(len(jobs), runtime_policy.load_policy().prep_workers)
    with ThreadPoolExecutor(max_workers=media_workers) as media_pool, \
            ThreadPoolExecutor(max_workers=min(len(jobs), workers)) as api_pool:
        def track(future, preparing):
            pending[future] = preparing
            future.add_done_callback(completed.put)

        try:
            for job in jobs:
                track(media_pool.submit(_prepare_with_slot, prepare, job), preparing=True)
            while pending:
                future = completed.get()
                preparing = pending.pop(future)
                result = future.result()
                if preparing:
                    _, value = result
                    prepared += 1
                    on_prepared(prepared, len(jobs))
                    track(api_pool.submit(request, value), preparing=False)
                else:
                    yield result
        finally:
            for future in pending:
                future.cancel()


def _redact_secret(text: str) -> str:
    text = re.sub(r"ark-[A-Za-z0-9_\-]{8,}", "ark-***", text)
    text = re.sub(r"sk-[A-Za-z0-9_\-\.]{8,}", "sk-***", text)
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]+", r"\1***", text)
    return text


def _volc_settings() -> dict[str, str]:
    return {
        "api_key": (os.environ.get("ARK_API_KEY", "").strip()
                    or os.environ.get("JY_VOLC_API_KEY", "").strip()),
        "base_url": (os.environ.get("JY_VOLC_BASE_URL", "").strip()
                     or "https://ark.cn-beijing.volces.com/api/plan/v3").rstrip("/"),
        "model": os.environ.get("JY_VISION_MODEL", "").strip() or "glm-5.3-flash",
    }


def _text_settings() -> dict[str, str] | None:
    """OpenAI-compatible route for high-res text reads only.

    Visual observation and the AI editor keep ``_volc_settings``. Credentials
    stay in the process environment; this function never records them.
    """
    base = os.environ.get("JY_VISION_TEXT_BASE_URL", "").strip().rstrip("/")
    key = os.environ.get("JY_VISION_TEXT_API_KEY", "").strip()
    model = os.environ.get("JY_VISION_TEXT_MODEL", "").strip()
    if not base or not key or not model:
        return None
    return {"base_url": base, "api_key": key, "model": model}


def _qwen_settings() -> dict[str, str]:
    """Return the explicit Qwen route; missing credentials never imply GLM."""
    return {
        "base_url": (os.environ.get("JY_QWEN_BASE_URL", "").strip()
                     or os.environ.get("JY_VISION_TEXT_BASE_URL", "").strip()).rstrip("/"),
        "api_key": (os.environ.get("JY_QWEN_API_KEY", "").strip()
                    or os.environ.get("JY_VISION_TEXT_API_KEY", "").strip()),
        "model": (os.environ.get("JY_QWEN_MODEL", "").strip()
                  or os.environ.get("JY_VISION_TEXT_MODEL", "").strip()),
    }


def _run_volc_chat(sheet: Path | None, prompt: str, output: Path,
                   *, timeout: int, validator=None, max_attempts: int = 2) -> tuple[bool, str]:
    """Post one contact sheet to Volcengine Ark chat completions.

    The request client owns cancellation, persistent attempts and validation.
    Only the provider's final content can become a business result.
    """
    from . import vision_client
    cfg = _volc_settings()
    if not cfg["api_key"]:
        return False, "VOLC_API_KEY_MISSING"
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if sheet is not None:
        try:
            image = base64.b64encode(sheet.read_bytes()).decode("ascii")
        except OSError as exc:
            return False, f"VOLC_IMAGE_READ_FAILED:{exc}"
        media_type = mimetypes.guess_type(sheet.name)[0] or "image/jpeg"
        content.append({"type": "image_url", "image_url": {
            "url": f"data:{media_type};base64,{image}",
        }})
    body = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content}],
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
        "max_tokens": env_int("JY_VISION_MAX_TOKENS", 16384, minimum=1),
        "temperature": 0,
        "stream": False,
    }
    result = vision_client.post_chat(
        cfg["base_url"] + "/chat/completions", cfg["api_key"], body, output,
        timeout=min(float(timeout), runtime_policy.load_policy().request_timeout),
        max_attempts=min(2, max(1, max_attempts)), validator=validator)
    return result.legacy_tuple()


def _image_content(sheet: Path | None, prompt: str) -> tuple[list[dict[str, Any]] | None, str]:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if sheet is None:
        return content, ""
    try:
        image = base64.b64encode(sheet.read_bytes()).decode("ascii")
    except OSError as exc:
        return None, f"VOLC_IMAGE_READ_FAILED:{exc}"
    media_type = mimetypes.guess_type(sheet.name)[0] or "image/jpeg"
    content.append({"type": "image_url", "image_url": {
        "url": f"data:{media_type};base64,{image}",
    }})
    return content, ""


def _run_text_chat(sheet: Path | None, prompt: str, output: Path,
                   *, timeout: int, validator=None, max_attempts: int = 2) -> tuple[bool, str]:
    """High-res text read on the compatible-mode Qwen route, thinking off.

    ``enable_thinking=false`` is the field this endpoint accepts. Visual
    batches do not call this function.
    """
    cfg = _text_settings()
    if not cfg:
        return False, "TEXT_ROUTE_MISSING"
    return _run_compatible_chat(cfg, sheet, prompt, output, timeout=timeout,
                                validator=validator, max_attempts=max_attempts)


def _run_qwen_chat(sheet: Path | None, prompt: str, output: Path,
                   *, timeout: int, validator=None, max_attempts: int = 2) -> tuple[bool, str]:
    cfg = _qwen_settings()
    if not all(cfg.values()):
        return False, "QWEN_CONFIG_MISSING"
    return _run_compatible_chat(cfg, sheet, prompt, output, timeout=timeout,
                                validator=validator, max_attempts=max_attempts)


def _run_compatible_chat(cfg: dict[str, str], sheet: Path | None, prompt: str, output: Path,
                         *, timeout: int, validator=None, max_attempts: int = 2) -> tuple[bool, str]:
    from . import vision_client
    content, error = _image_content(sheet, prompt)
    if content is None:
        return False, error
    body = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content}],
        "enable_thinking": False,
        "max_tokens": env_int("JY_VISION_TEXT_MAX_TOKENS", 16384, minimum=1),
        "temperature": 0,
        "stream": False,
    }
    if (validator is not None and 'json' in prompt.casefold()
            and (sheet is None or getattr(validator, "expects_json_object", False))):
        body['response_format'] = {'type': 'json_object'}
    result = vision_client.post_chat(
        cfg["base_url"] + "/chat/completions", cfg["api_key"], body, output,
        timeout=min(float(timeout), runtime_policy.load_policy().request_timeout),
        max_attempts=min(2, max(1, max_attempts)), validator=validator)
    return result.legacy_tuple()


def is_empty_failure(text: str) -> bool:
    lowered = str(text or "").casefold()
    return is_blank(text) or "empty response" in lowered or "empty_response" in lowered


def _run_vision_with_retry(sheet: Path, prompt: str, output: Path, *,
                           timeout: int, max_retries: int | None = None,
                           on_attempt: Any = None, validator=None) -> tuple[bool, str]:
    """Submit once; the shared HTTP client owns attempts, deadlines and slots."""
    attempts = 2 if max_retries is None else min(2, max(1, int(max_retries) + 1))
    if on_attempt is not None:
        on_attempt(1, attempts, "")
    ok, text = _run_vision(sheet, prompt, output, timeout=timeout,
                           validator=validator, max_attempts=attempts)
    return (False, EMPTY_RESPONSE) if ok and is_blank(text) else (ok, text)


def _shot_frames(shot: dict[str, Any]) -> list[dict[str, Any]]:
    paths = shot.get("frame_paths") or [shot.get("frame_path")]
    result = []
    for index, raw in enumerate(paths):
        if not raw:
            continue
        path = Path(str(raw))
        if not path.is_file():
            continue
        start = _number(shot.get("source_start"))
        end = _number(shot.get("source_end"), start)
        if index == 0:
            timestamp = (start + end) / 2.0
            suffix = "mid"
        else:
            timestamp = max(start, end - 0.15)
            suffix = "end"
        result.append({"path": str(path), "timestamp": timestamp, "suffix": suffix})
    return result


def sample_times(start: float, end: float, *, step: float = SAMPLE_STEP_S,
                 limit: int | None = None) -> list[float]:
    """Evenly spaced frame times for one shot, plus a frame just before the cut."""
    if limit is None:
        limit = env_int("JY_VISION_SAMPLE_MAX", SAMPLE_MAX, minimum=2)
    duration = max(0.0, end - start)
    if duration <= 0:
        return [round(start, 3)]
    count = max(2, min(limit, math.ceil(duration / step)))
    times = [start + duration * (i + 0.5) / count for i in range(count)]
    tail = max(start, end - 0.15)
    if tail - times[-1] > 0.3:
        times.append(tail)
    return [round(t, 3) for t in times]


def _sample_frames(shot: dict[str, Any], frame_dir: Path,
                   ffmpeg: str | None) -> list[dict[str, Any]]:
    video = Path(str(shot.get("video") or ""))
    start = _number(shot.get("source_start"))
    end = _number(shot.get("source_end"), start)
    if not str(shot.get("video") or "").strip() or not video.is_file() or end <= start:
        return _shot_frames(shot)
    from ..selection.shot_analyzer import extract_frame, extract_frames_batch
    from ..media import frame_quality
    times = sample_times(start, end)
    # Bucket half-width: distance from a sample to the midpoint between neighbors.
    half_width = (end - start) / (2.0 * max(1, len(times)))
    jobs = []
    reuse: list[dict[str, Any] | None] = []
    for index, timestamp in enumerate(times, 1):
        path = frame_dir / f"{shot['shot_id']}_{int(round(timestamp * 1000)):07d}.jpg"
        if path.is_file() and path.stat().st_size > 0 and not frame_quality.enabled():
            reuse.append({"path": str(path), "timestamp": timestamp, "suffix": f"t{index}"})
            continue
        reuse.append(None)
        jobs.append({
            "center": timestamp, "output": path, "start": start, "end": end,
            "half_width": half_width, "suffix": f"t{index}",
        })
    picked_list = frame_quality.select_frames(
        video, [{k: v for k, v in job.items() if k != "suffix"} for job in jobs],
        extract=extract_frame, extract_batch=extract_frames_batch, ffmpeg=ffmpeg,
    ) if jobs else []
    frames: list[dict[str, Any]] = []
    job_i = 0
    for index, cached in enumerate(reuse, 1):
        if cached is not None:
            frames.append(cached)
            continue
        picked = picked_list[job_i]
        job_i += 1
        if not picked.get("ok"):
            continue
        frames.append({
            "path": str(picked["path"]),
            "timestamp": float(picked["timestamp"]),
            "suffix": f"t{index}",
            "quality": picked.get("quality") or {},
            "replaced": bool(picked.get("replaced")),
        })
    if len(frames) >= 2:
        return frames
    return _shot_frames(shot) or frames


def _orientation(path: str) -> str:
    try:
        from PIL import Image  # type: ignore
        with Image.open(path) as image:
            return "portrait" if image.height > image.width else "landscape"
    except Exception:
        pass
    try:
        import cv2  # type: ignore
        image = cv2.imread(str(path))
        if image is not None:
            return "portrait" if image.shape[0] > image.shape[1] else "landscape"
    except Exception:
        pass
    return "landscape"


def _pack_batches(groups: list[list[dict[str, Any]]], limit: int) -> list[list[dict[str, Any]]]:
    """Pack whole shots into sheets of at most ``limit`` tiles, one orientation per sheet."""
    batches: list[list[dict[str, Any]]] = []
    for orientation in ("portrait", "landscape"):
        current: list[dict[str, Any]] = []
        for frames in groups:
            if not frames or frames[0].get("orientation") != orientation:
                continue
            if current and len(current) + len(frames) > limit:
                batches.append(current)
                current = []
            current.extend(frames)
        if current:
            batches.append(current)
    return batches


def _sheet_geometry(batch: list[dict[str, Any]], *, text: bool = False) -> dict[str, int]:
    portrait = (batch[0].get("orientation") if batch else "landscape") == "portrait"
    if text:
        width, height = _TEXT_PORTRAIT_TILE if portrait else _TEXT_LANDSCAPE_TILE
        columns = 2 if portrait else 1
    else:
        width, height = _PORTRAIT_TILE if portrait else _LANDSCAPE_TILE
        columns = 4 if portrait else 3
    return {"columns": min(columns, max(1, len(batch))), "tile_width": width,
            "tile_height": height + _LABEL_H}


def _label_number(value: Any) -> int | None:
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def _vision_prompt(items: list[dict[str, Any]], batch_index: int, batch_count: int,
                   rules: Iterable[str] = ()) -> str:
    mapping = "\n".join(
        f"- #{index}: shot_id={item['shot_id']}，素材时间 {item['timestamp']:.2f}s"
        f"（该镜头 {item['source_start']:.2f}-{item['source_end']:.2f}s）"
        for index, item in enumerate(items, 1)
    )
    rule_lines = [str(rule).strip() for rule in rules if str(rule).strip()]
    rule_text = ("\n分析规则（必须遵守）：\n" + "\n".join(f"- {r}" for r in rule_lines) + "\n"
                 if rule_lines else "")
    return f"""你是当前商品素材的视觉分析器。现在处理第 {batch_index}/{batch_count} 个抽帧批次。
图片是带编号的 contact sheet，从左到右、从上到下依次是 #1、#2……；每格左下角标着编号和该帧在原素材里的时间。同一个 shot_id 的几帧按时间先后排列，要把它们连起来看成一段视频。只分析图片中确实看见的内容，不能读取或猜测脚本文案，不能把图片里没有的卖点写进 evidence_tags。

各格对应关系：
{mapping}
{rule_text}
直接依据给出的 contact sheet 作答：不要裁剪、放大、重新查看图片，不要使用任何工具，也不要把中间过程写进输出。
    对每个 shot_id 输出一条 JSON。严格只输出 JSON 对象 {{"shots": [...]}}，不要 Markdown，不要额外字段。每条字段必须是：
    shot_id, description, visual_tags, evidence_tags, action_complete, head_waste, tail_waste, evidence_time, evidence_intervals,
    action_segments, text_tiles, confidence,
    action, object, result, role, evidence_strength, action_phase, setup_id, has_subject,
    readable_claims, pointing_to_text, pointing_action, gesture。
- description：按时间顺序客观描述整段画面；镜头里先后有几个动作就都写出来（例如“先把包装挂到挂钩上，再单手抽出一张”），不能只描述某一帧。
- action_segments：按时间顺序列出镜头里每个看得见的动作段，每项 {{"start": 秒, "end": 秒, "action": 动词短语, "result": 看得见的结果或 null}}；时间用格子上标的素材时间。静态陈列给一项 action 为“无动作”的段。
- visual_tags：主体、动作、场景、物体等可见标签。
- evidence_tags：只写从画面直接观察到、能用于后续口播匹配的事实，例如“纸张接触水面”“手部擦拭锅面”“完整展示包装”；不能写“可能”“应该”“看不清”。
- action：画面里主体正在做的动作，必须是**动词短语**（如“倾倒”“按压”“拉伸”“抚摸”“拉开”“撕开再粘贴”“堆叠”“举起”“无动作”）。参考片的匹配单位是动词，不是名词，这一项是整个匹配的关键。
- object：这个动作作用在什么上（如“蓝色液体+巾体”“已吸水巾体”“裤腰”“粘扣”“真棉花球+巾体”）。必须与 action 对应，不能写“产品”这种笼统词。
- result：这个动作产生了什么**在画面里直接看得见**的结果（如“液体被吸入”“按压处无水渗出”“可见弹性形变”“立体护边立起”）。这是证据强度的唯一依据：
  * 有可见结果 → 填结果本身；
  * 动作看得见但结果看不见（例如抚摸面层、拿产品蹭手背、往身上比试——这类只有动作，柔软/不适/合身都是触觉或判断，画面里看不到）→ 必须填 null，不得编造结果。
- role：从这六个里选一个：direct_evidence（有可见结果的证明性动作）、usage_demo（演示用法/形态，结果不可见）、visual_metaphor（道具或装置示意，如真棉花球、玻璃杯）、product_display（陈列产品，无卖点证明）、context（量感/场景/促销）、CTA（引导语镜头）。
- evidence_strength：A / B / C 三选一，只按 result 判：
  * A = result 非 null 且结果在画面内直接可见（倾倒后液面下降、按压后接触面无水、拉伸后可见形变）；
  * B = 动作演示了用法或属性但结果需要推断（拆包取出、产品入包、举着包装对镜头）；
  * C = 仅陈列，或只有动作而结果不可见（抚摸面层、蹭手背、往身上比试），或用道具/装置示意。
  **result 为 null 时不得填 A。**
- action_phase：prep（准备/掏出/撕开）、perform（正在执行该动作）、result（展示动作结果状态）、static（静态陈列，无进行中的动作），四选一。只有动作确实在进行时才填 perform；动作还没开始或已经结束、画面只是静物时填 static 或 result。
- setup_id：机位+构图标识。**同一台机器、同一角度、主体在画面中的位置与占比基本相同**的镜头必须填同一个 setup_id（自拟稳定短码，如“wood_table_front”“handheld_closeup_left”）。换景别、换角度、换主体位置就要换 setup_id。这一项用于防止同机位同构图连续重复。
    - has_subject：画面里是否存在本商品主体（true/false）。**整段都是背景、看不到产品本体时填 false**（空镜）。判断主体是否存在要看整段，不能只看某一帧；白色产品也算主体，不要因为颜色浅就判 false。
    - readable_claims：只有在包装文字/标识实际可读时逐字记录；看不清就填空数组。
    - text_tiles：包装正面或侧面文字正对镜头、最适合放大读字的格子编号（最多 2 个，如 [3, 5]）；画面里看不到包装文字就填空数组。之后会用这些格子的高清原图单独读字。
    - pointing_to_text：指尖附近有一块可读包装文案才为 true。指着包装其他位置、卖点在另一块，必须为 false。普通拿包装、展示包装、手在旁边不算指向。
    - pointing_action/gesture：写下指尖附近那一块的原文，可以是这块里的几条短语。不要把包装其他位置的文字写进来，也不要只写「指向文字」。包装文字只可支持脚本中同一条包装卖点，不能证明真实性或吸收、柔软等功能。
    - 对 CTA、促销、划算、囤货、数量话术，只有多包、成排、整箱、堆叠或清晰数量关系才填写对应量感标签；单包静态特写不得当作 CTA 量感证据。
- action_complete：判断这个镜头里有没有一段可以直接用作口播证据的画面。判据是主体状态，不是画面里有没有人、有没有手：
  * 有人手拿着、举着、托着、指着、按着产品做展示——属于展示，只要产品主体完整可见就为 true；手入镜本身不构成 false 的理由。
  * 画面里没有人物，产品静置摆放（平铺、叠放、散落）——为 true。
  * 演示动作（抽取、拉伸、擦拭、冲淋、挂起等）只要镜头里有一段从动作开始到结果看得见的完整过程，就为 true，并把这段写进 action_segments；镜头开头或结尾多出来的半截动作不影响判断。
  * 只有整段都看不到一个完整动作或稳定展示、或产品主体始终被遮挡/未完整入镜时才为 false。
  * 不确定时按“产品主体是否完整可见、有没有一段完整动作”判断，不要因为有人手出现就判 false。
- head_waste/tail_waste：镜头开头/结尾属于无效画面的比例，0 到 1。无效指等待、空镜、动作尚未开始或已结束后的余量、机位调整、遮挡，也包括：手刚伸进画面或正在离开画面、停止录制前的定格或去拿手机的动作、调整机位/对焦/曝光造成的晃动（例：整段都是有效展示填 0.0；开头约三成在等动作开始填 0.3；最后一帧里手正在撤出画面时 tail_waste 至少填 0.2）。只填确实观察到的废料比例，确认没有废料才填 0.0，不要用 0.0 表示“不确定”。
- evidence_time：最能证明 evidence_tags 的那一帧的素材时间（秒，取格子上标的时间）。
- evidence_intervals：最能证明 evidence_tags 的一段画面，只给一项 [{{"start": 秒, "end": 秒}}]，长度不超过 {EVIDENCE_MAX_S:g} 秒，必须落在该镜头时间范围内。
- confidence：0 到 1。任何不确定都降低置信度并减少 evidence_tags。

{mapping}
"""


def _text_prompt(shot_id: str, items: list[dict[str, Any]]) -> str:
    frames = "、".join(f"#{index} 是素材 {item['timestamp']:.2f}s 的画面"
                      for index, item in enumerate(items, 1))
    return f"""你只做一件事：逐字抄录图中产品包装上清晰可读的文字。图里是同一个镜头 shot_id={shot_id} 的高清画面（{frames}）。
- 抄录品名、卖点短语、规格数字、图标旁边的文字，每条一个短语，保持原文用字，不翻译、不改写。
- 只写确实看清的字；看不清、被遮挡或反光的部分不要猜，也不要用字形相近的词替代。
- 指尖附近那一块文案写进 pointed_text，可以是这块里的几条短语。包装其他位置的文字只放 readable_claims；没有指到一块可读文案就让 pointed_text 为空数组。
如果没有包装或完全读不到，两个字段都返回空数组 []。shot_id 必须原样照抄。不得返回 null、字符串或嵌套对象。不要裁剪、放大或使用任何工具，严格只输出 JSON 对象：{{"shot_id": "{shot_id}", "readable_claims": ["..."], "pointed_text": ["..."]}}
"""


def _action_segments(raw: Any, shot: dict[str, Any]) -> list[dict[str, Any]]:
    start = _number(shot.get("source_start"))
    end = max(start, _number(shot.get("source_end"), start))
    segments: list[dict[str, Any]] = []
    for value in raw if isinstance(raw, list) else []:
        if not isinstance(value, dict):
            continue
        left = max(start, _number(value.get("start"), start))
        right = min(end, _number(value.get("end"), end))
        action = str(value.get("action") or "").strip()
        if right <= left or not action:
            continue
        result = value.get("result")
        result = str(result).strip() if result is not None else ""
        segments.append({"start": round(left, 3), "end": round(right, 3),
                         "action": action, "result": result or None})
    return segments[:SAMPLE_MAX * 2]


_UNFINISHED_WORDS = ("进行中", "未完成", "没完成", "尚未", "还没", "中途", "未结束")


def segment_completed(segment: dict[str, Any] | None) -> bool:
    """模型给这段动作写了看得见的结果，且没说它没做完。"""
    if not isinstance(segment, dict):
        return False
    result = str(segment.get("result") or "").strip()
    text = f"{segment.get('action') or ''}{result}"
    return bool(result) and not any(word in text for word in _UNFINISHED_WORDS)


def _certified_segment(row: dict[str, Any]) -> dict[str, Any] | None:
    """审核帧落在其中、且模型认证做完了的那段动作。"""
    intervals = [i for i in row.get("evidence_intervals") or [] if isinstance(i, dict)]
    if not intervals:
        return None
    frame_time = _number(intervals[0].get("frame_time"),
                         (_number(intervals[0].get("start")) + _number(intervals[0].get("end"))) / 2.0)
    for segment in row.get("action_segments") or []:
        if (segment_completed(segment)
                and _number(segment.get("start")) <= frame_time <= _number(segment.get("end"))):
            return segment
    return None


def _nearest_frame(frames: list[dict[str, Any]], timestamp: float) -> dict[str, Any] | None:
    return min(frames, key=lambda f: abs(_number(f.get("timestamp")) - timestamp)) if frames else None


def _primary_interval(raw: dict[str, Any], row: dict[str, Any],
                      frames: list[dict[str, Any]], frame: dict[str, Any] | None,
                      *, evidence: bool) -> tuple[list[dict[str, Any]], bool]:
    """One evidence window of at most ``EVIDENCE_MAX_S``; True when the model supplied it.

    Downstream cuts must cover the whole interval, so a long or multi-part
    window would reject a shot that holds the action.
    """
    model = _evidence_intervals(raw.get("evidence_intervals"), row, None, evidence=evidence)
    if not model:
        return _evidence_intervals(None, row, frame, evidence=evidence), False
    left, right = model[0]["start"], model[0]["end"]
    anchor = _number(raw.get("evidence_time"), (left + right) / 2.0)
    if not left <= anchor <= right:
        anchor = (left + right) / 2.0
    if right - left > EVIDENCE_MAX_S:
        half = EVIDENCE_MAX_S / 2.0
        center = min(max(anchor, left + half), right - half)
        left, right = center - half, center + half
    inside = [f for f in frames if left - 1e-6 <= _number(f.get("timestamp")) <= right + 1e-6]
    chosen = _nearest_frame(inside, anchor) or _nearest_frame(frames, anchor)
    record: dict[str, Any] = {"start": round(left, 3), "end": round(right, 3)}
    if chosen:
        record["frame_path"] = chosen["path"]
        record["frame_time"] = round(_number(chosen.get("timestamp")), 3)
    return [record], True


def enrich_with_vision(manifest: dict[str, Any], analysis: dict[str, Any], report_dir: Path,
                      *, batch_size: int = 12,
                      timeout: int | None = None, ffmpeg: str | None = None) -> dict[str, Any]:
    """One cold producer per product; other tasks re-read its completed shared observations."""
    _vision_transport()
    if not analysis.get("shots"):
        return analysis
    report_dir = Path(report_dir)
    cache_path = _vision_cache_path(report_dir)
    from ..runtime.file_safety import atomic_write_text
    atomic_write_text(report_dir / "vision_progress.json", json.dumps({
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "phase": "product_cache_wait", "finished_at": None}))
    waiting = time.monotonic()
    _progress(report_dir, phase="product_cache_wait", cache_path=str(cache_path),
              cache_wait_s=0.0, finished_at=None)
    with file_lock(_product_cache_lock(manifest, analysis, cache_path),
                   timeout=env_float("JY_VISION_CACHE_WAIT_TIMEOUT", 7200.0)):
        waited = round(time.monotonic() - waiting, 3)
        _progress(report_dir, cache_wait_s=waited)
        _seed_legacy_vision_cache(manifest, analysis, report_dir, cache_path)
        result = _enrich_with_vision(manifest, analysis, report_dir,
                                    batch_size=batch_size, timeout=timeout, ffmpeg=ffmpeg)
        from . import evidence_store
        current_sources = {}
        for row in result.get("shots", []):
            expected = {row[k] for k in ("sampled_source_sha256", "source_sha256", "prepared_source_sha256") if row.get(k)}
            if not expected:
                continue
            source = row["video"]
            if source not in current_sources:
                try:
                    current_sources[source] = evidence_store.identity(source)
                except OSError:
                    current_sources[source] = None
            if expected != {current_sources[source]}:
                result["ok"] = False
                row.update(status="pending_analysis", analysis_error="MATERIAL_SOURCE_CHANGED_DURING_PREPARATION")
                result.setdefault("pending_items", []).append({"type": "MATERIAL_SOURCE_CHANGED_DURING_PREPARATION",
                                                              "shot_id": row.get("shot_id")})
        result["vision_analysis"]["cache_wait_s"] = waited
        _persist(report_dir, result)
        return result


def _enrich_with_vision(manifest: dict[str, Any], analysis: dict[str, Any], report_dir: Path,
                       *, batch_size: int = 12,
                       timeout: int | None = None, ffmpeg: str | None = None) -> dict[str, Any]:
    """Use the configured image backend to fill and validate temporary shots."""
    from . import material_response, vision_client
    if timeout is None:
        timeout = runtime_policy.load_policy().request_timeout
    shots = [row for row in analysis.get("shots", []) if isinstance(row, dict)]
    if not shots:
        return analysis
    stage_seconds: dict[str, float] = {}
    prior_exclusions = logged_pool_exclusions(analysis)
    prior_exclusion_warnings = {str(w.get("shot_id")): w for w in analysis.get("warnings") or []
        if isinstance(w, dict) and w.get("type") in EXCLUSION_WARNINGS}
    if analysis.get("warnings"):
        analysis["warnings"] = [w for w in analysis["warnings"]
                                if not (isinstance(w, dict) and w.get("type") in EXCLUSION_WARNINGS)]
    cache_path = _vision_cache_path(report_dir)
    cache = _load_vision_cache(cache_path)
    changed_cache_keys: set[str] = set()

    def _flush_cache() -> None:
        if changed_cache_keys and _save_vision_cache(cache_path, cache, changed_keys=changed_cache_keys):
            changed_cache_keys.clear()
    cache_hits = 0
    prior_model_cache_hits = 0
    text_cache_hits = 0
    rejected_cache_hits = 0
    cache_misses = 0
    cache_keys: dict[str, str] = {}
    uncached_shots: list[dict[str, Any]] = []
    text_resume: dict[str, list[dict[str, Any]]] = {}
    text_missing_frames: list[dict[str, Any]] = []
    seeded = 0
    stale = 0
    rechecked = 0
    recheck_reused = 0
    neutral = material_catalog.enabled(manifest)
    if neutral:
        analysis["material_protocol"] = material_catalog.PROTOCOL
    make_prompt = material_catalog.prompt if neutral else _vision_prompt
    checks = _rule_checks(manifest)
    every_rule = _analysis_rules(manifest)
    for shot in shots:
        shot_id = str(shot.get("shot_id") or "")
        shot.pop("sampled_source_sha256", None)
        key = _vision_cache_key(manifest, shot)
        if key:
            cache_keys[shot_id] = key
        # Reusing a product analysis within a batch must not re-ask an already
        # excluded shot for every task. This is a bound negative observation,
        # never a ready candidate or a positive shared-cache entry.
        cached = cache.get(key) if key else None
        from . import evidence_store
        recorded_sha = (prior_exclusion_warnings.get(shot_id) or {}).get("source_sha256")
        prepared_sha = shot.get("prepared_source_sha256")
        if key and (prepared_sha or recorded_sha or shot.get("source_sha256") or (cached or {}).get("source_sha256")):
            current_sha = evidence_store.identity(shot["video"])
            if cached and (prepared_sha or cached.get("source_sha256") or recorded_sha) and cached.get("source_sha256") != current_sha:
                cached = None
            if (prepared_sha or shot.get("source_sha256") or recorded_sha) and shot.get("source_sha256") != current_sha:
                shot.pop("analysis_cache_key", None)
        if key and evidence_store.database():
            if cached is None:
                cached = evidence_store.portable_visual(manifest, shot)
            if cached and _needs_text_backfill(cached):
                text = evidence_store.portable_text(manifest, shot)
                if text:
                    cached = {**cached, **text, "readable_claims":text["text_agreed"],
                              "pointed_claims":text["pointed_agreed"]}
                    if text["pointed_agreed"]:
                        cached["pointing_to_text"] = True
                    cache[key] = cached
                    changed_cache_keys.add(key)
                    evidence_store.record(manifest, "evidence_hit", {"shot":shot_id,"basis":"readable_label"})
        if (shot_id in prior_exclusions and len(prior_exclusions) <= _reask_max_shots(len(shots))
                and _retain_exclusion(shot, prior_exclusion_warnings[shot_id], cached, key)):
            analysis.setdefault("warnings", []).append(prior_exclusion_warnings[shot_id])
            continue
        for field in ("excluded_from_pool", "exclusion_reason", "exclusion_cache_key"):
            shot.pop(field, None)
        prior_origin = None
        cached_key = key
        # An explicitly named prior backend may supply its original observation.
        # Never re-key it as Qwen: provenance and model-specific text stay intact.
        prior_model = os.environ.get("JY_REUSE_VISION_MODEL", "").strip()
        prior_transport = os.environ.get("JY_REUSE_VISION_TRANSPORT", "").strip().lower()
        if (cached is None and _vision_transport() == "qwen" and prior_model
                and prior_transport == "volc_glm" and shot.get("frame_exists") is not False):
            prior_key = _vision_cache_key(manifest, shot, transport_override=prior_transport,
                                          model_override=prior_model)
            prior = cache.get(prior_key) if prior_key else None
            if prior and prepared_sha and prior.get("source_sha256") != prepared_sha:
                prior = None
            checked, prior_recheck = _resolve_recheck(prior, checks)
            if (prior_recheck == "keep" and isinstance(checked, dict)
                    and _reusable_visual_observation(checked) and not _needs_text_backfill(checked)):
                cached = checked
                cached_key = prior_key
                prior_origin = {"transport": prior_transport, "model": prior_model}
        if not prior_origin and key and checks and set((cached or {}).get("rule_checks") or []) != set(checks):
            # 分析要求曾经整份进缓存键时，按全部要求看过的观察存在另一个键下。
            full = _vision_cache_key(manifest, shot, every_rule)
            if (full != key and isinstance(cache.get(full), dict)
                    and (not prepared_sha or cache[full].get("source_sha256") == prepared_sha)
                    and cache[full].get("status") == "ready_for_matching"):
                cached = cache[key] = {**cache[full], "rule_checks": sorted(checks)}
                changed_cache_keys.add(key)
                seeded += 1
        cached, cached_recheck = _resolve_recheck(cached, checks)
        if cached_recheck == "redo":
            rechecked += 1
        elif cached_recheck == "stamp":
            recheck_reused += 1
            if key and isinstance(cached, dict):
                cache[key] = cached
                changed_cache_keys.add(key)
        if (isinstance(cached, dict)
                and _reusable_visual_observation(cached)
                and shot.get("frame_exists") is not False):
            _apply_cached_visual(shot, cached, cached_key)
            if prior_origin:
                shot["analysis_cache_origin"] = prior_origin
                prior_model_cache_hits += 1
            if (shot.get("action_complete_source") == "evidence_interval"
                    and not _certified_segment(shot)):
                shot.update({"action_complete": False, "status": "pending_analysis",
                             "action_complete_source": "model",
                             "analysis_error": "action_complete=false：模型判定该镜头动作未完成，"
                                               "定位到的动作段没有看得见的结果，未进入匹配池"})
            elif not neutral:
                try:
                    from .. import rulepack as _rp
                    _rp.annotate_shot_labels(shot, _rp.for_manifest(manifest))
                except Exception:
                    pass
            cache_hits += 1
            text_cache_hits += int(cached.get("text_pass") == "hires")
            rejected_cache_hits += int(cached.get("action_complete") is False)
            if _needs_text_backfill(shot):
                items = _resume_text_items(shot) or _shot_frames(shot)
                if items:
                    _hold_text(shot, items[:2])
                    text_resume[shot_id] = items[:2]
                else:
                    text_missing_frames.append(shot)
            continue
        # 本任务候选文件里做完的观察：只有产生它的输入签名（商品、素材、窗口、
        # 规则、分析版本）与当前一致才保留并回种全局缓存；对不上就整条重做。
        local = (_reusable_visual_observation(shot)
                 and bool(shot.get("description"))
                 and shot.get("frame_exists") is not False)
        _, local_recheck = _resolve_recheck(shot if local else None, checks)
        if local and key and shot.get("analysis_cache_key") == key and local_recheck != "redo":
            if local_recheck == "stamp":
                recheck_reused += 1
                shot["rule_checks"] = sorted(checks)
            if not _needs_text_backfill(shot):
                shot["analysis_cache_hit"] = True
                projection = _cache_projection(shot)
                if projection is not None and (key not in cache or local_recheck == "stamp"):
                    cache[key] = projection
                    changed_cache_keys.add(key)
                    seeded += 1
                cache_hits += 1
                continue
            items = _resume_text_items(shot) or _shot_frames(shot)
            if items:
                # 动作已认证，只补没做完的文字复核。
                shot["analysis_cache_hit"] = True
                _hold_text(shot, items)
                text_resume[shot_id] = items
                cache_hits += 1
                continue
            # A lost local image is a preparation miss, never a reason to
            # repeat a successful visual model call.
            shot["analysis_cache_hit"] = True
            text_missing_frames.append(shot)
            cache_hits += 1
            continue
        if local and local_recheck == "redo":
            rechecked += 1
        if local:
            stale += 1
        if shot.get("status") == "ready_for_matching":
            shot.update({"status": "pending_analysis", "readable_claims": [],
                         "pointed_claims": [],
                         "analysis_error": "旧观察与当前输入签名不一致或复核帧缺失，重新分析"})
            for field in ("text_pass", "text_agreed", "pointed_agreed", "text_reads", "ocr_protocol",
                          "text_request_frames", "text_frames", "vision_frames"):
                shot.pop(field, None)
        shot["analysis_cache_hit"] = False
        if key:
            shot["analysis_cache_key"] = key
        cache_misses += 1
        uncached_shots.append(shot)
    shots_to_analyze = uncached_shots
    from . import material_cache
    from ..media import frame_quality
    frame_protocol = json.dumps({"samples": [SAMPLE_STEP_S, env_int("JY_VISION_SAMPLE_MAX", SAMPLE_MAX, minimum=2)],
                                 "quality": [frame_quality.FRAME_QUALITY_VERSION, frame_quality.enabled()]})

    def _shared_frames(shot):
        return material_cache.cached_frames(shot, report_dir,
            lambda directory: _sample_frames(shot, directory, ffmpeg), protocol=frame_protocol)

    # Only missing text images are prepared here; visual facts remain cached.
    prepared_text_frames = _prepare_indexed(list(enumerate(text_missing_frames)),
        lambda job: (job[0], _shared_frames(job[1])))
    for index, shot in enumerate(text_missing_frames):
        items = prepared_text_frames[index][:2]
        _hold_text(shot, items)
        text_resume[str(shot["shot_id"])] = items
    _flush_cache()

    def _set_cache_summary(summary: dict[str, Any], *, partial: bool = False) -> None:
        summary.update({
            "analysis_version": VISION_ANALYSIS_VERSION,
            "cache_hits": cache_hits,
            "prior_model_cache_hits": prior_model_cache_hits,
            "text_cache_hits": text_cache_hits,
            "rejected_cache_hits": rejected_cache_hits,
            "cache_scope": "shared_product",
            "cache_misses": cache_misses,
            "stale_local": stale,
            "rule_rechecked": rechecked,
            "rule_recheck_reused": recheck_reused,
            "text_resumed": len(text_resume),
            "cache_path": str(cache_path),
            "partial": partial,
            "stage_seconds": dict(stage_seconds),
        })
        analysis["vision_analysis"] = summary

    if not shots_to_analyze and not text_resume:
        _annotate_shot_labels(manifest, shots)
        apply_cross_shot_text(shots)
        _set_cache_summary(_vision_summary([], [], [], partial=False))
        analysis["pending_items"] = list(analysis.get("pending_items", []))
        excluded = logged_pool_exclusions(analysis)
        analysis["ok"] = (usable_pool(shots, excluded) and not analysis["pending_items"]
                          and not any(needs_vision(row) for row in shots
                                      if str(row.get("shot_id")) not in excluded))
        _persist(report_dir, analysis)
        _progress(report_dir, phase="done", vision_left=0, text_left=0)
        return analysis
    report_dir.mkdir(parents=True, exist_ok=True)
    frame_dir = report_dir / "vision_frames"
    groups: list[list[dict[str, Any]]] = []
    shot_frames: dict[str, list[dict[str, Any]]] = {}
    _progress(report_dir, phase="frame_prepare", prepare_done=0,
              prepare_total=len(shots_to_analyze), batch_workers=0,
              requests_finished=0, finished_at=None)
    stage_started = time.monotonic()

    def _prepare_frames(job):
        index, shot = job
        return index, _shared_frames(shot)

    sampled = _prepare_indexed(list(enumerate(shots_to_analyze)), _prepare_frames,
        on_done=lambda done, total: _progress(report_dir, prepare_done=done, prepare_total=total))
    stage_seconds["frame_prepare"] = round(time.monotonic() - stage_started, 3)
    for index, shot in enumerate(shots_to_analyze):
        frames = sampled[index]
        if not frames:
            shot.setdefault("status", "pending_analysis")
            shot.setdefault("analysis_error", "no readable frame")
            continue
        orientation = _orientation(frames[0]["path"])
        group = [{**frame, "shot_id": shot["shot_id"], "orientation": orientation,
                  "source_start": _number(shot.get("source_start")),
                  "source_end": _number(shot.get("source_end"))} for frame in frames]
        shot_frames[str(shot["shot_id"])] = group
        groups.append(group)
    tile_limit = env_int("JY_VISION_SHEET_TILES", SHEET_TILES, minimum=2)
    # A shot is never split across sheets, so one response sees its whole timeline.
    batches = _pack_batches(groups, max(tile_limit, max((len(g) for g in groups), default=0)))
    analysis_rules = _analysis_rules(manifest)
    by_id = {str(row.get("shot_id")): row for row in shots}
    vision_errors: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = []
    text_requests: dict[str, list[dict[str, Any]]] = dict(text_resume)
    text_errors: list[dict[str, Any]] = []
    reasked_ids: set[str] = set()

    def exclude_format_failure(shot_ids, phase, message):
        code = vision_client.EXHAUSTED_FORMAT_ERRORS.get(message)
        if not code or not _reask_limit() or not all(cache_keys.get(sid) for sid in shot_ids):
            return False
        excluded = logged_pool_exclusions(analysis) | shot_ids
        if len(excluded) >= len(shots) or len(excluded | reasked_ids) > _reask_max_shots(len(shots)):
            return False
        for sid in sorted(shot_ids):
            by_id[sid].update(status="pending_analysis", excluded_from_pool=True, exclusion_reason=code,
                              exclusion_cache_key=cache_keys[sid], analysis_error=message,
                              readable_claims=[], pointed_claims=[], text_agreed=[], pointed_agreed=[])
            source_sha = (by_id[sid].get("sampled_source_sha256") or by_id[sid].get("source_sha256")
                          or evidence_store.identity(by_id[sid]["video"]))
            warning = {"type": FORMAT_WARNING, "shot_id": sid, "phase": phase, "error_code": code,
                       "attempts": 2, "blocking": False, "source_sha256": source_sha}
            if phase == "text":
                warning["ocr_protocol"] = _ocr_protocol()
            analysis.setdefault("warnings", []).append(warning)
        return True

    def _remember(shot_id: str) -> None:
        cache_key = cache_keys.get(shot_id, "")
        if checks:
            by_id[shot_id]["rule_checks"] = sorted(checks)
        projection = _cache_projection(by_id[shot_id])
        if cache_key and projection is not None:
            cache[cache_key] = projection
            changed_cache_keys.add(cache_key)

    def _apply_text(shot_id: str, items: list[dict[str, Any]],
                    payloads: list[dict[str, Any]], text: str) -> None:
        row = by_id[shot_id]
        if not payloads:
            # Low-resolution readings were the reason for this pass, so
            # they are dropped rather than kept as package evidence.
            row.update({"readable_claims": [], "pointed_claims": [], "text_agreed": [],
                        "pointed_agreed": [], "text_pass": "failed"})
            text_errors.append({"type": "VISION_TEXT_PASS_FAILED", "shot_id": shot_id,
                                "message": str(text)[-1000:]})
            if neutral:
                row["text_pass"] = "unconfirmed"
                row["status"] = "ready_for_matching"
            _remember(shot_id)
            _flush_cache()
            if not neutral:
                exclude_format_failure({shot_id}, "text", text)
            return
        row["text_agreed"] = agreed_text(
            [_as_list(p.get("readable_claims")) for p in payloads])
        row["readable_claims"] = list(row["text_agreed"])
        row["text_reads"] = [_as_list(p.get("readable_claims")) for p in payloads]
        pointed = agreed_text([_as_list(p.get("pointed_text")) for p in payloads])
        row["pointed_agreed"] = pointed
        if pointed:
            row["pointing_to_text"] = True
        row["text_pass"] = "hires"
        row["ocr_protocol"] = _ocr_protocol()
        row["text_frames"] = [{"path": item["path"], "timestamp": item["timestamp"]}
                              for item in items]
        _remember(shot_id)
        _flush_cache()

    def _attempts(phase: str, index: int, total: int, shot_ids: list[str]):
        started = time.time()

        def note(attempt: int, attempts: int, last_error: str) -> None:
            _progress(report_dir, phase=phase, index=index, total=total, shot_ids=shot_ids,
                      attempt=attempt, attempts=attempts, last_error=last_error or None,
                      request_started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                      step_elapsed_s=round(time.time() - started, 1))
        return note

    def _checkpoint() -> None:
        # A partial file must not claim the previous attempt's batch count,
        # and must never claim ok.
        _set_cache_summary(
            _vision_summary(batches, responses, vision_errors, partial=True),
            partial=True)
        analysis["ok"] = False
        _persist(report_dir, analysis)

    _progress(report_dir, phase="sheet_prepare", index=0, total=len(batches),
              prepare_done=0, prepare_total=len(batches),
              vision_left=len(batches), text_left=len(text_requests), started_at=
              time.strftime("%Y-%m-%dT%H:%M:%S%z"), finished_at=None)
    with private_temp_dir(prefix="jy_vision_", dir=report_dir) as temp:
        temp_dir = Path(temp)

        def _prepared_requests(jobs, prepare, request, workers, *, prep_stage, api_stage, combined_stage):
            started = time.monotonic()
            first_ready = None
            stage_seconds[prep_stage] = 0.0

            def on_prepared(done, total):
                nonlocal first_ready
                now = time.monotonic()
                if first_ready is None:
                    first_ready = now
                if done == total:
                    stage_seconds[prep_stage] = round(now - started, 3)
                _progress(report_dir, prepare_done=done, prepare_total=total)

            yield from _iter_prepared_requests(jobs, prepare, request, workers, on_prepared=on_prepared)
            finished = time.monotonic()
            stage_seconds[api_stage] = round(finished - first_ready, 3) if first_ready is not None else 0.0
            stage_seconds[combined_stage] = round(finished - started, 3)

        def _call_path(prompt: str, sheet: Path, prefix: str) -> Path:
            # This identity survives task/report-directory changes. The client
            # ledger retains the logical call's two-attempt budget on recovery.
            route = ""
            if _vision_transport() == "qwen":
                cfg = _qwen_settings()
                route = "\n" + cfg["base_url"] + "\n" + cfg["model"]
            if prefix.startswith("text_read"):
                route += "\n" + _ocr_protocol()
            identity = hashlib.sha256((prompt + "\n" + str(sheet) + route).encode("utf-8")).hexdigest()
            return cache_path.parent / "calls" / f"{prefix}_{identity}.txt"

        def _batch_validator(batch: list[dict[str, Any]]):
            return material_response.object_validator(material_response.validate_shots,
                expected={str(item["shot_id"]) for item in batch}, observations_only=neutral)

        def _call_batch(job):
            batch_index, batch, sheet, response_file = job
            if sheet is None:
                return batch_index, batch, None
            validate = _batch_validator(batch)
            result = _run_vision_with_retry(
                sheet,
                make_prompt(batch, batch_index, len(batches), analysis_rules),
                response_file,
                timeout=timeout,
                validator=validate,
                on_attempt=_attempts("vision", batch_index, len(batches),
                                     sorted({str(item["shot_id"]) for item in batch})),
            )
            return batch_index, batch, result

        def _prepare_batch(job):
            batch_index, batch = job
            tiles = [{**item, "label": f"#{n} {item['timestamp']:.1f}s"}
                     for n, item in enumerate(batch, 1)]
            parameters = {"fit": True, "font_size": 22, **_sheet_geometry(batch)}
            sheet = material_cache.cached_sheet(tiles, report_dir, prefix="sheet",
                parameters=parameters, prepare=lambda target: _write_sheet(tiles, target,
                    ffmpeg=ffmpeg, **parameters))
            return batch_index, (batch_index, batch, sheet,
                _call_path(make_prompt(batch, batch_index, len(batches), analysis_rules), sheet, "vision")
                if sheet is not None else None)

        jobs = list(enumerate(batches, 1))
        workers = _batch_workers(len(batches))
        _progress(report_dir, batch_workers=workers, transport=_vision_transport(),
                  requests_finished=0, vision_left=len(batches))
        _checkpoint()

        def _ingest_rows(rows: list[Any], batch: list[dict[str, Any]]) -> list[str]:
            """Apply one validated response; return shot ids whose answer was unauditable."""
            flagged: list[str] = []
            tile_map = {n: item for n, item in enumerate(batch, 1)}
            batch_shots = {str(item["shot_id"]) for item in batch}
            seen: set[str] = set()
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                shot_id = str(raw.get("shot_id") or raw.get("shot_label") or "").strip()
                if shot_id not in batch_shots or shot_id not in by_id or shot_id in seen:
                    continue
                seen.add(shot_id)
                row = by_id[shot_id]
                description = str(raw.get("description") or "").strip()
                visual_tags = _as_list(raw.get("visual_tags"))
                evidence_tags = _as_list(raw.get("evidence_tags"))
                action_complete = raw.get("action_complete") is True
                confidence = max(0.0, min(1.0, _number(raw.get("confidence"), 0.0)))
                # A model can explicitly reject an empty scene with no visible
                # selling point. Preserve that observation as unusable instead
                # of repeatedly treating the absence of evidence as an error.
                empty_rejection = raw.get("action_complete") is False and raw.get("evidence_tags") == []
                if not description or not visual_tags or (not neutral and not evidence_tags and not empty_rejection) or confidence <= 0:
                    row["status"] = "pending_analysis"
                    row["analysis_error"] = UNAUDITABLE_ERROR
                    flagged.append(shot_id)
                    continue
                row.pop("excluded_from_pool", None)
                row.pop("exclusion_reason", None)
                row.pop("exclusion_cache_key", None)
                if neutral:
                    for field in _VISION_CACHE_FIELDS:
                        row.pop(field, None)
                row.update({
                    "description": description,
                    "visual_description": description,
                    "visual_tags": visual_tags,
                    "evidence_tags": evidence_tags,
                    "action_complete": action_complete,
                    "head_waste": max(0.0, min(1.0, _number(raw.get("head_waste")))),
                    "tail_waste": max(0.0, min(1.0, _number(raw.get("tail_waste")))),
                    "analysis_confidence": confidence,
                    "analysis_source": _contact_sheet_source(),
                    "visual_observation_complete": True,
                    "status": "ready_for_matching" if action_complete else "pending_analysis",
                    # DEMO_ACTIONS V0.2 素材侧字段。缺失时**不写键**（而不是写
                    # None）—— demo_actions.judge() 靠「键不存在」区分「旧分析结果」
                    # 与「模型明确说了没有动作/没有主体」，写 None 会把后者也当成
                    # 未覆盖而放行。
                    **_demo_action_fields(raw),
                })
                if neutral:
                    row.update(material_protocol=material_catalog.PROTOCOL, status="ready_for_matching")
                else:
                    _annotate_shot_labels(manifest, [row])
                frames = shot_frames.get(shot_id) or _shot_frames(row)
                row["vision_frames"] = []
                for f in frames:
                    entry = {"path": f["path"], "timestamp": f["timestamp"]}
                    if f.get("quality"):
                        entry["quality"] = f["quality"]
                    if f.get("replaced"):
                        entry["replaced"] = True
                    row["vision_frames"].append(entry)
                if cache_keys.get(shot_id):
                    row["source_sha256"] = row.get("sampled_source_sha256") or evidence_store.identity(row["video"])
                row["action_segments"] = _action_segments(raw.get("action_segments"), row)
                if isinstance(raw.get("evidence_time"), (int, float)):
                    frame = _nearest_frame(frames, float(raw["evidence_time"]))
                else:
                    picked = tile_map.get(_label_number(raw.get("evidence_frame")))
                    frame = picked if picked and picked["shot_id"] == shot_id else None
                    frame = frame or next(iter(frames), None)
                row["evidence_intervals"], from_model = _primary_interval(
                    raw, row, frames, frame, evidence=bool(evidence_tags))
                if (not action_complete and evidence_tags and from_model and _certified_segment(row)
                        and row.get("has_subject") is not False
                        and row.get("evidence_strength") in ("A", "B")):
                    # 模型整条判未完成，但审核帧落在一段写明了结果的动作里；
                    # 切的就是这段。进行中、没有结果的段不能顶替完成。
                    action_complete = True
                    row.update({"action_complete": True, "status": "ready_for_matching",
                                "action_complete_source": "evidence_interval"})
                else:
                    row["action_complete_source"] = "model"
                if neutral:
                    for field in ("action_complete", "action_complete_source", "head_waste", "tail_waste",
                                  "role", "evidence_strength", "evidence_intervals", "evidence_tags"):
                        row.pop(field, None)
                    row.pop("analysis_error", None)
                elif not action_complete:
                    # 视觉结果本身已通过校验（description/tags/confidence 齐全），
                    # 这里只是动作状态不达标。必须显式写明原因，否则会被下面的
                    # setdefault 盖上 "no validated vision result" —— 那行字会让人
                    # 误以为视觉分析失败，实际不是。
                    row["analysis_error"] = (
                        "action_complete=false：模型判定该镜头动作未完成或画面非稳定展示状态，未进入匹配池")
                else:
                    row.pop("analysis_error", None)
                wanted = [tile_map[n] for n in (_label_number(v) for v in _as_list(raw.get("text_tiles")))
                          if n in tile_map and tile_map[n]["shot_id"] == shot_id]
                if not wanted and (row.get("pointing_to_text") or row.get("readable_claims")
                                   or row.get("role") in ("product_display", "CTA")):
                    wanted = [frame] if frame else []
                if wanted and (neutral or action_complete) and _text_pass_enabled():
                    text_requests[shot_id] = wanted[:2]
                    _hold_text(row, wanted[:2])
                else:
                    row["text_pass"] = "not_applicable" if _text_pass_enabled() else "disabled"
                # Store visual success independently, even if OCR later fails.
                _remember(shot_id)
            return flagged

        unauditable: list[str] = []
        results = _prepared_requests(jobs, _prepare_batch, _call_batch, workers,
                                     prep_stage="sheet_prepare", api_stage="vision_api_and_checkpoint",
                                     combined_stage="sheet_and_vision")
        requests_finished = 0
        for done, (batch_index, batch, response) in enumerate(results, 1):
            requests_finished += int(response is not None)
            _progress(report_dir, requests_finished=requests_finished, vision_left=len(batches) - done)
            if response is None:
                vision_errors.append({"type": "VISION_SHEET_FAILED", "batch": batch_index})
                _checkpoint()
                continue
            ok, text = response
            if not ok:
                if exclude_format_failure({str(item["shot_id"]) for item in batch}, "vision", text):
                    _checkpoint()
                    continue
                vision_errors.append({"type": "VISION_CALL_FAILED", "batch": batch_index,
                                      "message": text[-4000:]})
                _checkpoint()
                continue
            try:
                payload = _json_from_text(text)
                rows = payload if isinstance(payload, list) else payload.get("shots", [])
                if not isinstance(rows, list):
                    raise ValueError("response JSON is not a shot array")
            except (ValueError, TypeError, AttributeError) as exc:
                vision_errors.append({"type": "VISION_JSON_INVALID", "batch": batch_index,
                                      "message": str(exc), "response": text[-2000:]})
                _checkpoint()
                continue
            responses.append({"batch": batch_index, "shot_count": len(rows)})
            unauditable.extend(_ingest_rows(rows, batch))
            # Persist after every completed vision batch so a later timeout
            # does not discard the understanding work that already finished.
            _flush_cache()
            _checkpoint()
        # Fix 2026-11-10: an answer without auditable description/tags/confidence
        # is never accepted. Re-ask that shot alone on its own sheet (new call
        # identity, sequential = low concurrency), at most _reask_limit() times.
        # If every answer stays unauditable, the shot leaves the candidate pool
        # with a logged warning; a transport failure keeps it blocking.
        reask_log: list[dict[str, Any]] = []
        targets = [sid for sid in dict.fromkeys(unauditable)
                   if by_id[sid].get("analysis_error") == UNAUDITABLE_ERROR and shot_frames.get(sid)]
        retained_exclusions = len(logged_pool_exclusions(analysis))
        budget = max(0, _reask_max_shots(len(shots)) - retained_exclusions)
        limit = _reask_limit()
        stage_started = time.monotonic()
        for shot_id in (targets[:budget] if limit else []):
            reasked_ids.add(shot_id)
            group = list(shot_frames[shot_id])
            entry: dict[str, Any] = {"shot_id": shot_id, "attempts": [], "outcome": "unauditable"}
            for attempt in range(1, limit + 1):
                tiles = [{**item, "label": f"#{n} {item['timestamp']:.1f}s"}
                         for n, item in enumerate(group, 1)]
                parameters = {"fit": True, "font_size": 22, **_sheet_geometry(group)}
                sheet = material_cache.cached_sheet(tiles, report_dir, prefix="sheet",
                    parameters=parameters, prepare=lambda target: _write_sheet(tiles, target,
                        ffmpeg=ffmpeg, **parameters))
                if sheet is None:
                    entry["attempts"].append({"attempt": attempt, "result": "sheet_failed"})
                    entry["outcome"] = "call_failed"
                    break
                prompt = (make_prompt(group, 1, 1, analysis_rules)
                          + f"\n单独复核（第 {attempt} 次）：本图只有 shot_id={shot_id} 这一个镜头的 "
                            f"#1-#{len(group)} 格，编号格子都是该镜头的真实素材帧。逐格核对后按上面的字段完整作答，"
                            "visual_tags 与 confidence 必须依据实际看见的画面填写。\n")
                ok, text = _run_vision_with_retry(
                    sheet, prompt, _call_path(prompt, sheet, f"vision_reask{attempt}"),
                    timeout=timeout, validator=_batch_validator(group),
                    on_attempt=_attempts(f"vision_reask_{attempt}", 1, 1, [shot_id]))
                if not ok:
                    entry["attempts"].append({"attempt": attempt, "result": "call_failed",
                                              "message": str(text)[-300:]})
                    entry["outcome"] = "call_failed"
                    if exclude_format_failure({shot_id}, "vision", text):
                        entry["outcome"] = "excluded_invalid_format"
                    break
                try:
                    payload = _json_from_text(text)
                    rows = payload if isinstance(payload, list) else payload.get("shots", [])
                    if not isinstance(rows, list):
                        raise ValueError("response JSON is not a shot array")
                except (ValueError, TypeError, AttributeError) as exc:
                    entry["attempts"].append({"attempt": attempt, "result": "json_invalid",
                                              "message": str(exc)[-300:]})
                    entry["outcome"] = "call_failed"
                    break
                responses.append({"batch": f"reask:{shot_id}:{attempt}", "shot_count": len(rows)})
                still = _ingest_rows(rows, group)
                if shot_id not in still:
                    entry["attempts"].append({"attempt": attempt, "result": "auditable"})
                    entry["outcome"] = "recovered"
                    break
                entry["attempts"].append({"attempt": attempt, "result": "unauditable"})
            row = by_id[shot_id]
            if entry["outcome"] == "unauditable" and row.get("analysis_error") == UNAUDITABLE_ERROR:
                row.update({"status": "pending_analysis", "excluded_from_pool": True,
                            "exclusion_reason": "VISION_UNAUDITABLE_AFTER_REASK",
                            "exclusion_cache_key": cache_keys.get(shot_id),
                            "analysis_error": UNAUDITABLE_ERROR + f"（单独重问 {limit} 次仍不可审计，已移出候选池）"})
                analysis.setdefault("warnings", []).append({
                    "type": UNAUDITABLE_WARNING, "shot_id": shot_id, "video": row.get("video"),
                    "blocking": False, "reasks": limit,
                    "message": "vision answer stayed unauditable after single-shot re-asks; shot left out of the candidate pool"})
            reask_log.append(entry)
            _flush_cache()
            _checkpoint()
        for shot_id in targets[budget:] if limit else targets:
            reask_log.append({"shot_id": shot_id, "attempts": [], "outcome": "not_reasked_over_budget"
                              if limit else "reask_disabled"})
        if reask_log:
            analysis["vision_reask"] = {"limit": limit, "max_shots": _reask_max_shots(len(shots)),
                                        "available_shots": budget, "retained_exclusions": retained_exclusions,
                                        "shots": reask_log}
            stage_seconds["vision_reask"] = round(time.monotonic() - stage_started, 3)
        if batches:
            _checkpoint()
        text_total = len(text_requests)
        if vision_errors:
            # A failed visual batch blocks the formal analysis. Save completed
            # observations now and defer text calls until the failed visual
            # evidence can be recovered, rather than spending calls on a run
            # that cannot reach matching.
            analysis["text_pass"] = {"requested": text_total, "failed": 0,
                                     "errors": [], "status": "DEFERRED_VISUAL_ERRORS"}
            analysis["pending_items"] = list(analysis.get("pending_items", [])) + vision_errors
            analysis["ok"] = False
            _set_cache_summary(_vision_summary(batches, responses,
                                               vision_errors, partial=True), partial=True)
            _persist(report_dir, analysis)
            _progress(report_dir, phase="blocked_vision", vision_left=len(vision_errors),
                      text_left=text_total, finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            return analysis
        _progress(report_dir, phase="text_prepare", vision_left=0, text_left=text_total,
                  prepare_done=0, prepare_total=text_total, batch_workers=0)

        def _prepare_text(job):
            text_index, (shot_id, items) = job
            tiles = [{**item, "label": f"#{n} {item['timestamp']:.1f}s"}
                     for n, item in enumerate(items, 1)]
            parameters = {"fit": True, "font_size": 26, **_sheet_geometry(items, text=True)}
            sheet = material_cache.cached_sheet(tiles, report_dir, prefix="text",
                parameters=parameters, prepare=lambda target: _write_sheet(tiles, target,
                    ffmpeg=ffmpeg, **parameters)) if items else None
            return text_index, (text_index, shot_id, items, sheet)

        def _read_text(job):
            text_index, shot_id, items, sheet = job
            text = "VISION_TEXT_SHEET_FAILED"
            payloads: list[dict[str, Any]] = []
            if sheet is not None:
                validate_text = material_response.object_validator(material_response.validate_text, shot_id=shot_id)
                for read in range(2):
                    prompt = _text_prompt(shot_id, items)
                    output = _call_path(prompt, sheet, f"text_read_{read + 1}")
                    note = _attempts(f"text_read_{read + 1}", text_index, text_total, [shot_id])
                    override = _qwen_ocr_override()
                    if override:
                        note(1, 2, "")
                        ok, text = _run_compatible_chat(override, sheet, prompt, output, timeout=timeout,
                                                       validator=validate_text)
                    elif (_vision_transport() != "qwen" and _text_settings()
                            and os.environ.get("JY_VISION_TEXT_DISABLE", "").strip() != "1"):
                        note(1, 2, "")
                        ok, text = _run_text_chat(
                            sheet, prompt, output, timeout=timeout, validator=validate_text)
                    else:
                        ok, text = _run_vision_with_retry(
                            sheet, prompt, output, timeout=timeout,
                            validator=validate_text, on_attempt=note)
                    payload: Any = None
                    if ok:
                        try:
                            payload = _json_from_text(text)
                        except (ValueError, TypeError):
                            payload = None
                        if isinstance(payload, list):
                            payload = next((p for p in payload if isinstance(p, dict)), None)
                    if not isinstance(payload, dict):
                        payloads = []
                        break
                    payloads.append(payload)
            return text_index, (shot_id, items, payloads, text)

        # 每个镜头的复核互不依赖，并发读；总并发仍受跨进程 vision 槽位约束。
        # 结果只在主线程落到行上、写缓存与断点，避免多线程同时改同一份分析。
        workers = min(env_int("JY_VISION_TEXT_WORKERS", _requested_batch_workers(), minimum=1),
                      _requested_batch_workers(), max(1, text_total))
        _progress(report_dir, batch_workers=workers, requests_finished=0)
        text_jobs = list(enumerate(text_requests.items(), 1))
        results = _prepared_requests(text_jobs, _prepare_text, _read_text, workers,
                                     prep_stage="text_prepare", api_stage="text_api_and_checkpoint",
                                     combined_stage="text_prepare_and_api")
        for done, (_, value) in enumerate(results, 1):
            _apply_text(*value)
            _progress(report_dir, text_left=text_total - done, requests_finished=done)
            _checkpoint()
    _annotate_shot_labels(manifest, shots)
    apply_cross_shot_text(shots)
    analysis["text_pass"] = {"requested": len(text_requests),
                             "failed": len(text_errors), "errors": text_errors}
    # Do not silently retain the placeholder output produced by the old flow.
    for row in shots:
        if row.get("status") != "ready_for_matching":
            row["status"] = "pending_analysis"
            row.setdefault("analysis_error", "no validated vision result")
    analysis["shots"] = shots
    _set_cache_summary(_vision_summary(batches, responses,
                                       vision_errors, partial=False), partial=False)
    analysis["pending_items"] = list(analysis.get("pending_items", [])) + vision_errors
    excluded = logged_pool_exclusions(analysis)
    analysis["ok"] = (usable_pool(shots, excluded) and not analysis["pending_items"]
                      and not any(needs_vision(row) for row in shots
                                  if str(row.get("shot_id")) not in excluded))
    _persist(report_dir, analysis)
    _progress(report_dir, phase="done", vision_left=0, text_left=0,
              finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    return analysis


def _segments_text(shot: dict[str, Any]) -> str:
    return "；".join(
        f"{_number(seg.get('start')):.1f}-{_number(seg.get('end')):.1f}s {seg.get('action')}"
        + (f"→{seg['result']}" if seg.get("result") else "")
        for seg in shot.get("action_segments") or [] if isinstance(seg, dict))


def match_sentences(manifest: dict[str, Any], analysis: dict[str, Any], report_dir: Path,
                     *, timeout: int | None = None) -> dict[str, Any]:
    """Use the same observed shot descriptions to rank each spoken sentence."""
    _vision_transport()
    if timeout is None:
        timeout = env_int("JY_VISION_TIMEOUT", 600, minimum=60)
    from ..selection import timing_contract
    sentence_rows = timing_contract.split_sentences(manifest)
    claims = [{"index": i, "text": timing_contract.sentence_text(row)}
              for i, row in enumerate(sentence_rows, 1)]
    shots = [s for s in analysis.get("shots", []) if s.get("status") == "ready_for_matching"]
    if not claims or not shots:
        analysis["semantic_matches"] = []
        return analysis
    catalog = "\n".join(
        f"{s['shot_id']} | {s.get('source_start', 0):.3f}-{s.get('source_end', 0):.3f}s | "
        f"描述:{s.get('description','')} | 画面标签:{'、'.join(_as_list(s.get('visual_tags')))} | "
        f"证据:{'、'.join(_as_list(s.get('evidence_tags')))} | action_complete={s.get('action_complete')} | "
        f"action_phase={s.get('action_phase') or ''} | "
        f"角色:{s.get('role') or ''} | 证据强度:{s.get('evidence_strength') or ''} | "
        f"观察置信度:{s.get('analysis_confidence', '')} | 可见结果:{s.get('result') or ''} | "
        f"动作分段:{_segments_text(s)} | 包装可读文字:{'、'.join(_as_list(s.get('readable_claims')))} | "
        f"头尾废料={_number(s.get('head_waste')):.2f}/{_number(s.get('tail_waste')):.2f}"
        for s in shots
    )
    from ..policy import demo_actions
    from .. import rulepack
    from ..selection import shot_notes
    segments = sentence_rows
    category = str(manifest.get("category") or "")
    claim_lines = []
    for c in claims:
        seg = segments[c["index"] - 1] if 0 < c["index"] <= len(segments) else None
        note = shot_notes.note_for(manifest, c["index"], seg)
        claim_text = str((seg or {}).get("claim_text") or "")
        proves = "；".join(
            req.name + (f"——{req.object}，{req.result}" if req.result else "")
            for req in demo_actions.requirements_for(c["text"], claim_text, category)
            if req.evidence_required)
        contract = demo_actions.sentence_contract(c["text"], claim_text, category=category,
                                                   product=str(manifest.get("product") or ""))
        context = " / ".join(row["text"] for row in claims[max(0, c["index"] - 2):c["index"] + 1])
        claim_lines.append(f"{c['index']}. {c['text']}"
                           + (f"（卖点：{proves}）" if proves else "")
                           + (f"（画面要求：{note}）" if note else "")
                           + f"\n   句子合同：{contract['kind']}；上下文：{context}")
    claim_text = "\n".join(claim_lines)
    rules = rulepack.prompt_rules(manifest, "match")
    rules += [f"整条视频的画面要求：{g}" for g in manifest.get("shot_notes_general") or []]
    rule_text = ("\n剪辑规则（必须遵守）：\n" + "\n".join(f"- {r}" for r in rules) + "\n") if rules else ""
    prompt = f"""你是剪映脚本到镜头的匹配器。只使用下面已经由视觉模型观察到的镜头描述，不得编造描述或选择列表以外的 shot_id。
每句口播必须匹配真实画面：画面在展示什么，口播就应讲什么。对没有直接证据的句子返回空 top3，不要用产品无关空镜凑数。输出严格 JSON 数组：
[{{"index":1,"top3":[{{"shot_id":"...","score":0,"matched_claims":["..."],"reason":"..."}}]}}]
score 0-100；只有明确匹配并且证据足够才给 70 以上；`matched_claims` 必须写观察到的画面事实，不要把口播原文复制成证据。
先通读完整口播，再结合前后句给每句打分；不要只拿这句里的一个词检索整条素材。
90-100：画面直接展示该句要求的动作、部位或可读标称，过程与结果足够；70-89：同主题且满足这句的证据要求；不足70：缺少关键动作/结果、只有关联、观察不确定或无关。分数不能替代证据。
无功能卖点的开场、共鸣和衔接句可以正常配同商品的手持入画、拆包或本体展示；这类展示不证明相邻功能句。价格/囤货仍要求量感画面。
荧光、透气、吸收等实验可由相邻且语义兼容的多句共同承担，接同一素材的后续过程，不能每句从头重播；独立的侧漏、面层、品牌或价格句要换到对应画面。
逐句比较所有合格候选，再让重复/机位变化在同等证据且分数接近的候选中决定顺序。包装文字不能冒充功能实验；检测仪本身不证明已出现有效读数。
每个候选的 reason 写明可见事实、未满足内容及建议用哪段动作；若有反证请返回 contradictions 数组并给低于70分，不得为填满Top3虚构事实。
句子后面括号里的「卖点」是这句要用画面证明的事，按卖点选镜，不要按口播字面词去对画面。
句子后面括号里的「画面要求」是运营写的备注，候选镜头要尽量满足它，满足不了的在 reason 里写明。
{rule_text}
口播句：
{claim_text}

已分析镜头：
{catalog}
"""
    report_dir.mkdir(parents=True, exist_ok=True)
    transport = _vision_transport()
    response = report_dir / "vision_calls" / (
        "match_" + hashlib.sha256(prompt.encode("utf-8")).hexdigest() + ".txt")
    caller = _run_qwen_chat if transport == "qwen" else _run_volc_chat
    ok, raw_text = caller(None, prompt, response, timeout=timeout,
        validator=lambda data: isinstance(data, list) or
        (isinstance(data, dict) and isinstance(data.get("matches"), list)))
    failure = ""
    matches = []
    if not ok:
        failure = "match call " + str(raw_text)
    elif is_blank(raw_text):
        failure = f"match call {EMPTY_RESPONSE}"
    else:
        try:
            payload = _json_from_text(raw_text)
            matches = payload if isinstance(payload, list) else payload.get("matches", [])
            if (len(claims) > 1 and isinstance(matches, list)
                    and not any(isinstance(m, dict) and m.get("top3") for m in matches)):
                failure = f"match call {EMPTY_RESPONSE}: every sentence has no candidate"
        except (ValueError, TypeError, AttributeError) as exc:
            failure = f"match response invalid: {exc}"
    analysis["semantic_matches"] = [] if failure else matches
    if failure:
        analysis["semantic_match_error"] = failure
    else:
        analysis.pop("semantic_match_error", None)
    (report_dir / "shot_match_ai.json").write_text(
        json.dumps({"claims": claims, "matches": analysis["semantic_matches"],
                    "error": analysis.get("semantic_match_error"), "attempts": 1},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return analysis
