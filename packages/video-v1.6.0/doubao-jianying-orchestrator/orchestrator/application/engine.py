from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import subprocess
import time
import contextlib
import threading
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from ..audio import audio_loudness
from ..audio import bgm_selector
from ..runtime import capacity
from ..quality import draft_safety
from ..media import gpu_runtime
from ..policy import script_polish
from ..policy import semantic_gate
from ..media import stability
from ..selection import timing_contract
from ..audio import voice_tts
from ..quality import visual_match
from ..runtime.platform_env import bootstrap_path, environment_report, find_drafts_root, find_ffmpeg, find_jianying_editor_root
from ..runtime.resource_profile import FRIENDLY_PROFILES, apply_process_priority, choose_profile
from .. import rulepack
from ..audio.voice_request import select_voice_tempo
from ..media.video_encode import run_h264_encode
from ..audio.voice_catalog import recommend_voices, resolve_voice
from ..audio.subtitle_units import text_units, MAX_SUBTITLE_CHARS, SUBTITLE_HARD_CHARS
from ..selection.timing_contract import frame_speed

US = 1_000_000
TAIL_PAD = 0.12

PROBE_KIND = "material_us_v2_two_writers"

MIN_SUPPORTED_PACKAGE_VERSION = "v1.3.13"


def _version_key(value) -> tuple:
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(value or "").strip())
    return tuple(int(x) for x in m.groups()) if m else ()


def to_us(seconds: float) -> int:
    return int(round(float(seconds) * US))


DEGRADED_MARK_TEXT = "【素材待补】"
DEGRADED_MARK_TRACK = "Degraded_Marks"
DEGRADED_MARK_FONT_SIZE = 6.0
DEGRADED_MARK_COLOR = (1.0, 0.85, 0.0)
DEGRADED_MARK_Y = 700.0

UNCERTIFIED_MARK_TEXT = "【本批未认证】"
UNCERTIFIED_MARK_TRACK = "Uncertified_Marks"
UNCERTIFIED_MARK_FONT_SIZE = 6.0
UNCERTIFIED_MARK_COLOR = (1.0, 0.35, 0.35)
UNCERTIFIED_MARK_Y = -520.0

BRIGHTNESS_KEYFRAME_VALUE = 0.08
BRIGHTNESS_MIN = -1.0
BRIGHTNESS_MAX = 1.0


def narration_playback_path(clip: Any, overrides: dict[str, str]) -> Optional[str]:
    narration = clip.tts_path if getattr(clip, "audio_mode", "tts") == "tts" else (
        clip.audio if getattr(clip, "audio_mode", "") == "file" else None)
    if not narration:
        return None
    return overrides.get(str(Path(narration)), str(Path(narration)))


def _parent_id(clip: Any, default: int = -1) -> int:
    value = getattr(clip, "parent_index", None)
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


from ..domain.clips import Clip


class OrchestrationEngine:
    def __init__(self, manifest: dict, base_dir: Path, report_dir: Path, *,
                 editor_root: Optional[Path] = None, strict_script: bool = False,
                 logger=None, capacity_guard: bool = True):
        normalized = dict(manifest)
        voice = normalized.get("voice")
        if voice is None or (isinstance(voice, str) and not voice.strip()):
            env_voice = os.environ.get("JY_OPERATOR_VOICE", "").strip()
            if env_voice:
                normalized["voice"] = env_voice
        voice_rules = rulepack.for_manifest(normalized)
        normalized["voice_tempo"], _, _ = select_voice_tempo(
            normalized.get("voice"),
            voice_tempo=normalized.get("voice_tempo"),
            category_tempo=(voice_rules.get("voice") or {}).get("tempo", 1.0))
        self.m = normalized
        self.base_dir = base_dir
        self.report_dir = report_dir
        self.editor_root = editor_root or find_jianying_editor_root()
        self.strict_script = strict_script
        self.logger = logger
        self.capacity_guard = capacity_guard
        self.profile = choose_profile(self.m)
        self.priority_applied = apply_process_priority(self.profile)
        self._resource_degraded = False
        self._probe_cache: dict[str, dict] = {}
        self._probe_cache_lock = threading.Lock()
        self._probe_inflight: dict[str, threading.Event] = {}
        self._probe_disk_path = self.report_dir / ".cache" / "media_probe.json"
        self._load_probe_cache()
        self.ffmpeg, self.ffprobe = find_ffmpeg()
        bootstrap_path(self.ffmpeg.parent if self.ffmpeg else None)
        self.warnings: list[dict] = []
        self.pending: list[dict] = []
        self.sync_issues: list[dict] = []
        self.delivery_mode = self._resolve_delivery_mode(manifest)
        self.preview_uncertified_reasons: list[str] = []

    @staticmethod
    def _resolve_delivery_mode(manifest: dict) -> str:
        raw = str(manifest.get("delivery_mode") or "").strip().lower()
        return "preview" if raw in {"preview", "preview_only", "预览"} else "formal"

    def _event(self, name: str, **fields) -> None:
        if self.logger:
            self.logger.event(name, **fields)

    def intelligent_mode_authorized(self) -> bool:
        if str(self.m.get("mode", "")).lower() != "intelligent":
            return False
        phrase = str(self.m.get("trigger_phrase", "")).strip()
        return phrase in {"智能编排", "智能生成", "开启智能模式"} or bool(
            self.m.get("mode_user_confirmed") is True)

    def mode_confirmation_gate(self) -> Optional[dict]:
        mode = str(self.m.get("mode", "")).lower()
        if mode == "intelligent" and not self.intelligent_mode_authorized():
            return {
                "status": "MODE_CONFIRMATION_REQUIRED",
                "message": "智能模式只能由用户明确输入“智能编排”“智能生成”或“开启智能模式”触发；Agent 不得自行切换。",
                "guidance": "未收到明确触发时将按普通模式处理；如确需智能模式，请由用户明确发送触发词后重新提交。",
            }
        return None

    def _timed(self, name: str, fn, *args, **kwargs):
        cm = self.logger.phase(name) if self.logger else contextlib.nullcontext()
        with cm:
            return fn(*args, **kwargs)

    def _background_pressure(self, stage: str) -> Optional[dict]:
        if self.profile.name in FRIENDLY_PROFILES:
            time.sleep(0.12)
        sample = capacity.resource_snapshot(self._drafts_root)
        available = int(sample.get("memory_available_bytes") or 0)
        issue = capacity.memory_pressure(self._drafts_root)
        if issue:
            self._event("resource_pause", stage=stage, policy="critical_memory",
                        sample=issue.get("sample", sample))
            return issue
        if self.profile.name in FRIENDLY_PROFILES and available and available < capacity.SOFT_MEMORY_LIMIT:
            if not self._resource_degraded:
                self.profile = type(self.profile)(
                    self.profile.name, 1, 1, 1, "below_normal")
                self._resource_degraded = True
                self._event("resource_degraded", stage=stage,
                            policy="minimum_concurrency", available_memory_bytes=available,
                            soft_limit_bytes=capacity.SOFT_MEMORY_LIMIT,
                            message="可用内存偏低，已降为最低并发并继续生成。")
            sample["policy"] = "minimum_concurrency"
        if self.profile.name in FRIENDLY_PROFILES or self._resource_degraded:
            self._event("resource_yield", stage=stage, sample=sample,
                        action="continue" if not issue else "pause")
        return None

    def resolve(self, value: str) -> Path:
        p = Path(str(value)).expanduser()
        return (p if p.is_absolute() else self.base_dir / p).resolve()

    def _load_probe_cache(self) -> None:
        try:
            payload = json.loads(self._probe_disk_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                self._probe_cache = payload
        except (OSError, ValueError, TypeError):
            self._probe_cache = {}

    def _persist_probe_cache(self) -> None:
        try:
            self._probe_disk_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._probe_disk_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._probe_cache, ensure_ascii=False,
                                       separators=(",", ":")), encoding="utf-8")
            tmp.replace(self._probe_disk_path)
        except OSError:
            pass

    @staticmethod
    def _file_signature(path: Path) -> tuple[int, int]:
        st = path.stat()
        return int(st.st_size), int(st.st_mtime_ns)

    def probe(self, path: str | Path) -> dict:
        resolved = Path(path).resolve()
        key = str(resolved)
        from ..audio.narration_probe import AUDIO_EXTENSIONS, PROBE_KIND as AUDIO_PROBE_KIND, probe_audio
        audio_only = resolved.suffix.lower() in AUDIO_EXTENSIONS
        probe_kind = AUDIO_PROBE_KIND if audio_only else PROBE_KIND
        try:
            signature = (key, *self._file_signature(resolved), probe_kind)
        except OSError:
            signature = (key, 0, 0, probe_kind)
        with self._probe_cache_lock:
            cached = self._probe_cache.get(key)
            if cached and tuple(cached.get("signature", ())) == signature \
                    and cached.get("probe_kind") == probe_kind:
                return cached
            waiter = self._probe_inflight.get(key)
            if waiter is None:
                waiter = threading.Event()
                self._probe_inflight[key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            waiter.wait()
            with self._probe_cache_lock:
                cached = self._probe_cache.get(key)
                if cached and tuple(cached.get("signature", ())) == signature \
                        and cached.get("probe_kind") == probe_kind:
                    return cached
            raise RuntimeError(f"媒体探测失败：{key}")
        try:
            meta = None
            if audio_only and self.ffprobe:
                meta = probe_audio(key, ffprobe=str(self.ffprobe))
                meta.update(path=key, signature=list(signature), probe_kind=probe_kind)
            if meta is None and self.ffprobe:
                try:
                    probe_res = timing_contract.probe_material_duration_us(
                        key, ffprobe=self.ffprobe, ffmpeg=self.ffmpeg)
                    dur_us = int(probe_res.get("duration_us") or 0)
                    if dur_us > 0:
                        meta = {"duration": dur_us / US, "path": key,
                                "signature": list(signature),
                                "probe_kind": probe_kind,
                                "duration_source": str(
                                    probe_res.get("source") or "probe_failed"),
                                "duration_confidence": str(
                                    probe_res.get("confidence") or "LOW")}
                except Exception:
                    pass
            if meta is None:
                meta = self._probe_via_ffmpeg(key)
                meta["signature"] = list(signature)
                meta["probe_kind"] = probe_kind
                meta.setdefault("duration_source", "ffmpeg_container")
                meta.setdefault("duration_confidence", "LOW")
            with self._probe_cache_lock:
                self._probe_cache[key] = meta
            self._persist_probe_cache()
            return meta
        finally:
            with self._probe_cache_lock:
                event = self._probe_inflight.pop(key, None)
                if event:
                    event.set()

    def _probe_via_ffmpeg(self, path: str) -> dict:
        ff = str(self.ffmpeg) if self.ffmpeg else "ffmpeg"
        r = subprocess.run([ff, "-nostdin", "-i", str(path)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        txt = (r.stderr or "") + (r.stdout or "")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if not m:
            raise RuntimeError(f"无法解析媒体时长（ffmpeg/ffprobe 均失败）：{path}")
        h, mi, s = m.groups()
        return {"duration": int(h) * 3600 + int(mi) * 60 + float(s), "path": path}

    def _probe_material(self, c: Clip) -> float:
        meta = self.probe(c.video)
        if str(meta.get("duration_confidence") or "").upper() == "LOW" \
                and not getattr(c, "_low_conf_material_flagged", False):
            c._low_conf_material_flagged = True
            name = Path(c.video).name
            self._warn("material_duration_low_confidence",
                       f"{name} 的素材时长只有容器级来源"
                       f"（{meta.get('duration_source')}），已标记低置信度："
                       f"本批不得按「已认证」出稿。", video=name)
            self._event("material_duration_low_confidence",
                        video=name, source=meta.get("duration_source"),
                        message="素材时长为容器降级值（LOW），已整批打未认证标注。")
            self.preview_uncertified_reasons.append(
                f"LOW_CONF_MATERIAL_DURATION@{name}")
        return meta["duration"]

    def _warn(self, kind: str, msg: str, **extra):
        rec = {"type": kind, "message": msg, **extra}
        self.warnings.append(rec)

    def self_check(self) -> Optional[dict]:
        rep = environment_report()
        problems = []
        if not rep["wrapper_available"]:
            problems.append("未找到 jianying-editor skill（两个 skill 需同级部署，或设 JY_SKILL_ROOT 指向它）")
        if not rep.get("pyjianyingdraft_vendor"):
            problems.append("jianying-editor 缺少 scripts/vendor/pyJianYingDraft（打包时需带上整个 jianying-editor）")
        if not rep["ffmpeg"]:
            problems.append(
                "未找到 ffmpeg。公司禁装时改用免安装方式：把绿色版 ffmpeg.exe/ffprobe.exe 放到本 skill 的 "
                "bin/ 目录，或设 FFMPEG_BIN/FFPROBE_BIN 环境变量，引擎也会自动复用剪映自带 ffmpeg；详见 README_Windows.md")
        missing = rep.get("python_deps", {}).get("missing_required", [])
        if missing:
            problems.append(
                "缺少必需 Python 依赖，请在包根或 JY_PIPE_ROOT 执行："
                "uv sync（或 uv add " + " ".join(missing) + "）。不要用 pip install。")
        self._dep_hints = rep.get("python_deps", {}).get("missing_recommended", [])
        if self._dep_hints:
            print("[i] 建议用 UV 安装以获得 TTS 兜底/云曲库能力："
                  "uv sync（缺包时 uv add " + " ".join(self._dep_hints) + "）")
        if not rep["drafts_root_exists"]:
            problems.append(f"剪映草稿输出目录不存在：{rep['drafts_root']}（请检查配置并创建目录）")
        else:
            problems.extend(rep.get("drafts_root_access_issues", []))
        package = rep.get("active_package", {})
        pkg_version = package.get("version")
        pkg_key = _version_key(pkg_version)
        if not package.get("active_external_package", False):
            problems.append(
                "当前不是完整的外部交付包或包校验失败，请从标准豆包 Skills 目录重新部署 "
                f"{MIN_SUPPORTED_PACKAGE_VERSION} 或更高版本")
        elif package.get("location") == "private_internal":
            problems.append(
                "当前使用的是随应用内置的 Skill，禁止使用；请部署外部交付包并放入 Skills 标准目录。")
        elif not pkg_key or pkg_key < _version_key(MIN_SUPPORTED_PACKAGE_VERSION):
            problems.append(
                f"当前 Skill 版本 {pkg_version or '未知'} 低于最低支持版本 "
                f"{MIN_SUPPORTED_PACKAGE_VERSION}；请先执行更新，不得回退到内置或旧版 Skill。")
        if problems:
            return {"status": "ENV_ERROR", "problems": problems, "report": rep}
        from ..runtime.headless import preflight as draft_preflight
        try:
            rep['draft_backend'] = draft_preflight(self.m)
        except (OSError, ValueError, RuntimeError, ImportError) as exc:
            return {'status': 'ENV_ERROR', 'reason': str(exc), 'report': rep}
        self.env = rep
        return None

    def build_clips(self) -> list[Clip]:
        clips: list[Clip] = []
        raw_segments = self.m.get("segments")
        if raw_segments:
            self._raw_segments = raw_segments
            for i, it in enumerate(raw_segments, 1):
                visual_missing = bool(it.get("visual_missing"))
                if not it.get("video") and not visual_missing:
                    self.pending.append({"index": i, "reason": "missing video"})
                    continue
                mode = str(it.get("audio_mode", "tts")).lower()
                if it.get("audio"):
                    mode = "file"
                video = (self._ensure_visual_missing_placeholder(
                    max(float(it.get("duration", 1.0) or 1.0), 1.0))
                         if visual_missing else self.resolve(it["video"]))
                clip = Clip(
                    video=str(video),
                    source_start=float(it.get("source_start", it.get("in", 0.0))),
                    duration=float(it.get("duration", 0.0)),
                    text=str(it.get("text", it.get("caption", ""))),
                    claim_text=str(it.get("claim_text", "") or ""),
                    temporary_shot_id=it.get("temporary_shot_id"),
                    audio=str(self.resolve(it["audio"])) if it.get("audio") else None,
                    audio_mode=mode, voice=it.get("voice"),
                    visual_requirements=it.get("visual_requirements", it.get("required_visuals")),
                    evidence_tags=it.get("evidence_tags"), visual_tags=it.get("visual_tags"),
                    evidence_intervals=it.get("evidence_intervals"),
                    rationale=str(it.get("rationale", "")),
                    action_complete=it.get("action_complete"),
                    head_waste=float(it.get("head_waste", 0.0) or 0.0),
                    tail_waste=float(it.get("tail_waste", 0.0) or 0.0),
                    degraded=bool(it.get("degraded_no_match")),
                    visual_missing=visual_missing,
                    visual_missing_note=str(it.get("operator_note") or
                                            it.get("visual_missing_reason") or "").strip(),
                    source_end=float(it.get("source_end", 0.0) or 0.0),
                    audio_duration_us=int(it.get("audio_duration_us", 0) or 0),
                    timing_certainty=str(it.get("timing_certainty", "") or ""),
                    video_speed=float(it.get("video_speed", 1.0) or 1.0),
                    window_solution=it.get("window_solution"),
                    window_reason=str(it.get("window_reason", "") or ""),
                    visual_role=str(it.get("visual_role", "") or "").strip(),
                    time_sensitive=bool(it.get("time_sensitive")),
                    speed_range_override=it.get("speed_range_override"),
                    preferred_speed=it.get("preferred_speed", 1.0),
                    playback_observation=it.get("playback_observation"),
                    continuity_group=it.get("continuity_group"),
                    guard_override=it.get("guard_override"),
                    raw_index=i - 1,
                )
                clips.append(clip)
        else:
            self._raw_segments = []
            videos = [str(self.resolve(v)) for v in self.m.get("videos", [])]
            audios = [str(self.resolve(a)) for a in self.m.get("audios", [])]
            caps = self.m.get("captions", [])
            for i, v in enumerate(videos):
                a = audios[i] if i < len(audios) else None
                clips.append(Clip(
                    video=v, source_start=0.0, duration=0.0,
                    text=caps[i] if i < len(caps) else "",
                    audio=a, audio_mode="file" if a else "tts", raw_index=i))
                self._raw_segments.append({"video": v, "text": clips[-1].text})
        self._autofill_script_voiceover(clips)
        return self._expand_spans(clips)

    def _ensure_visual_missing_placeholder(self, requested_s: float) -> Path:
        requested_s = max(1.0, float(requested_s or 1.0))
        duration_s = max(30.0, requested_s + 5.0)
        path = self.report_dir / "visual_missing_placeholder.mp4"
        cached = float(getattr(self, "_visual_missing_placeholder_s", 0.0) or 0.0)
        if path.is_file() and cached + 0.02 >= duration_s:
            return path
        self.report_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg = str(self.ffmpeg) if self.ffmpeg else "ffmpeg"
        try:
            codec_name, _generated = run_h264_encode(
                ffmpeg,
                ["-y", "-f", "lavfi", "-i",
                 f"color=c=black:s=1080x1920:r={self._fps():g}",
                 "-t", f"{duration_s:.3f}", "-an"],
                path,
                timeout=180,
            )
        except RuntimeError as exc:
            raise RuntimeError(f"无法生成缺画面黑色视频占位：{exc}") from exc
        self._event("visual_missing_placeholder_encoder", encoder=codec_name)
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError("无法生成缺画面黑色视频占位：输出文件为空")
        self._visual_missing_placeholder_s = duration_s
        self._event("visual_missing_placeholder_created",
                    path=str(path), duration_s=round(duration_s, 3))
        return path

    def _expand_spans(self, clips: list[Clip]) -> list[Clip]:
        expanded: list[Clip] = []
        parents: list[dict] = []
        for parent_index, c in enumerate(clips):
            raw = self._raw_segment_for(c)
            parts = self._span_part_clips(parent_index, c, raw)
            if parts is None:
                c.parent_index = parent_index
                c.audio_clip_index = parent_index
                c.audio_clip_start_us = 0
                expanded.append(c)
                parents.append(raw or {"video": c.video, "text": c.text,
                                       "temporary_shot_id": c.temporary_shot_id})
                continue
            for part_index, p in enumerate(parts):
                sub = self._span_clip(parent_index, part_index, c, p, raw)
                sub.audio_clip_index = parent_index
                expanded.append(sub)
            parents.append(raw or {"video": c.video, "text": c.text,
                                   "temporary_shot_id": c.temporary_shot_id})
            self._event("span_assembled", index=parent_index + 1, parts=len(parts),
                        timeline_us=sum(to_us(p.duration) for p in parts),
                        slots=[{"video": Path(p.video).name,
                                "source_start_us": to_us(p.source_start),
                                "source_end_us": to_us(p.source_end),
                                "speed": p.video_speed, "segment_us": to_us(p.duration)}
                               for p in parts])
        self._span_parents = parents
        return expanded

    def _parent_segments(self) -> list[dict]:
        parents = getattr(self, "_span_parents", None)
        return list(parents) if parents else list(self._raw_segments)

    def _parent_clips(self, clips: list[Clip]) -> list[Clip]:
        out: list[Clip] = []
        seen: set[int] = set()
        for index, c in enumerate(clips):
            pid = _parent_id(c)
            if pid < 0:
                pid = index
            if pid in seen:
                continue
            seen.add(pid)
            out.append(c)
        return out

    def _script_segment_length_gate(self, clips: list[Clip]) -> Optional[dict]:
        offenders = []
        for index, clip in enumerate(self._parent_clips(clips), 1):
            text = re.sub(r"\s+", "", str(getattr(clip, "text", "") or ""))
            units = text_units(text)
            if text and units > SUBTITLE_HARD_CHARS:
                offenders.append({
                    "index": index,
                    "text": text,
                    "chars": units,
                    "raw_chars": len(text),
                    "max_chars": SUBTITLE_HARD_CHARS,
                    "soft_chars": MAX_SUBTITLE_CHARS,
                    "reason": "口播远超 15 字软目标且没有按词拆开",
                })
        if not offenders:
            return None
        self._event("script_segment_length_blocked",
                    max_chars=SUBTITLE_HARD_CHARS, offenders=offenders)
        return {
            "status": "SCRIPT_SEGMENT_TOO_LONG",
            "message": (
                f"存在 {len(offenders)} 个分镜超过 {SUBTITLE_HARD_CHARS} 字，"
                f"没有按词靠近 {MAX_SUBTITLE_CHARS} 字拆开，未开始上传素材或生成配音。"
            ),
            "max_chars": SUBTITLE_HARD_CHARS,
            "soft_chars": MAX_SUBTITLE_CHARS,
            "segments": offenders,
            "guidance": "保留原文，按词和标点拆开，尽量靠近 15 字；不要从词中间切开，也不要缩写。",
        }

    def _visual_duplicate_gate(self, clips: list[Clip]) -> Optional[dict]:
        if self.m.get("selection_mode") == "ai_editor":
            return None
        parents = self._parent_clips(clips)
        records = []

        def tokens(value: Any) -> set[str]:
            return set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}",
                                  str(value or "").lower()))

        def role_group(role: str, text: str) -> str:
            value = f"{role} {text}".lower()
            groups = {
                "packaging_quantity": ("包装", "多包", "囤", "福利", "促销", "品牌", "packag", "promotion", "quantity", "stocking", "cta"),
                "absorption": ("吸收", "瞬吸", "液体", "absorb"),
                "breathability_structure": ("透气", "底膜", "闷热", "breath", "film"),
                "surface_handfeel": ("柔软", "面层", "纯棉", "surface", "soft", "cotton"),
                "dryness_result": ("干爽", "dry"),
            }
            for group, keys in groups.items():
                if any(key in value for key in keys):
                    return group
            return "generic"

        fps = float(self._fps() or 30.0)

        def planned_spans(raw: dict) -> list[tuple[float, float]]:
            parts = raw.get("span_parts") if raw.get("multi_shot") else None
            if parts:
                return [(float(p.get("source_start") or 0.0), float(p.get("source_end") or 0.0))
                        for p in parts if isinstance(p, dict)]
            solution = raw.get("window_solution") or {}
            if solution.get("ok"):
                return [(float(solution.get("source_start") or 0.0),
                         float(solution.get("source_end") or 0.0))]
            return []

        def experiment_key(raw: dict) -> Optional[tuple]:
            rule = raw.get("scene_rule") or {}
            if (rule.get("status") not in ("applied", "partial") or not rule.get("group")
                    or rule.get("group_order") is None):
                return None
            return (str(rule.get("id") or ""), str(rule.get("shot_id") or ""),
                    tuple(int(x) for x in rule["group"]))

        def same_experiment(current: dict, previous: dict) -> bool:
            if not current["experiment"] or current["experiment"] != previous["experiment"]:
                return False
            if current["order"] == previous["order"] or not current["spans"] or not previous["spans"]:
                return False
            tolerance = 1.0 / fps
            return all(a_end <= b_start + tolerance or b_end <= a_start + tolerance
                       for a_start, a_end in current["spans"]
                       for b_start, b_end in previous["spans"])

        for index, clip in enumerate(parents):
            raw = self._raw_segment_for(clip)
            if getattr(clip, "visual_missing", False) or raw.get("visual_missing") or "placeholder" in Path(str(raw.get("video") or clip.video or "")).name.casefold():
                continue
            if self.delivery_mode == "preview" and "REUSE" in str(raw.get("substitute_reason") or ""):
                continue
            role = str(raw.get("visual_role") or clip.visual_role or "")
            visual_tokens = " ".join(str(raw.get(key) or "") for key in (
                "visual_description", "visual_requirements", "visual_tags",
                "evidence_tags", "text", "claim_text"))
            records.append({
                "index": index + 1,
                "source": Path(str(raw.get("video") or clip.video or "")).name.casefold(),
                "source_start": float(raw.get("source_start", clip.source_start) or 0.0),
                "duration": float(raw.get("duration", clip.duration) or 0.0),
                "signature": str(raw.get("visual_signature") or "").strip().casefold(),
                "group": role_group(role, ""),
                "tokens": tokens(visual_tokens),
                "text": str(raw.get("text") or clip.text or "").strip(),
                "experiment": experiment_key(raw),
                "order": (raw.get("scene_rule") or {}).get("group_order"),
                "spans": planned_spans(raw),
            })

        duplicates = []
        for current_index, current in enumerate(records):
            for previous_index in range(0, current_index):
                previous = records[previous_index]
                same_signature = bool(current["signature"] and current["signature"] == previous["signature"])
                distinct_audited_signatures = bool(
                    current["signature"] and previous["signature"] and
                    current["signature"] != previous["signature"])
                same_source_window = bool(
                    current["source"] and current["source"] == previous["source"] and
                    abs(current["source_start"] - previous["source_start"]) < 1e-6 and
                    abs(current["duration"] - previous["duration"]) < 1e-6)
                same_source_group = bool(current["source"] and current["source"] == previous["source"] and current["group"] == previous["group"])
                token_overlap = len(current["tokens"] & previous["tokens"]) >= 2
                if not (same_signature or same_source_window or
                        (same_source_group and token_overlap and not distinct_audited_signatures)):
                    continue
                if same_experiment(current, previous):
                    continue
                duplicates.append({
                    "current_index": current["index"], "previous_index": previous["index"],
                    "current_text": current["text"], "previous_text": previous["text"],
                    "current_source": current["source"], "previous_source": previous["source"],
                    "visual_group": current["group"],
                    "reason": "同一草稿复用同一视觉签名或同源同构图",
                })
                break
        if not duplicates:
            return None
        report = {
            "status": "DUPLICATE_VISUAL_SHOT",
            "message": "检测到同一草稿复用同一视觉画面，已阻止写入草稿。",
            "duplicates": duplicates,
            "guidance": "重新从候选池选择不同动作/构图；只换源时间窗或把重复镜头隔开不算修复。",
        }
        self.pending.extend({"type": "DUPLICATE_VISUAL_SHOT", **item} for item in duplicates)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        (self.report_dir / "visual_duplicate_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self._event("visual_duplicate_shot_blocked", duplicates=duplicates,
                    report=str(self.report_dir / "visual_duplicate_report.json"))
        return report

    def _span_part_clips(self, parent_index: int, c: Clip, raw: dict):
        if not raw.get("multi_shot"):
            return None
        parts = raw.get("span_parts") or []
        if len(parts) < 2:
            return None
        out: list[Clip] = []
        for part in parts:
            if not isinstance(part, dict):
                return None
            video = part.get("video") or raw.get("video")
            if not video:
                return None
            role = str(part.get("visual_role") or raw.get("visual_role") or "").strip()
            solution = dict(part)
            segment_s = part.get("segment_s")
            if segment_s is None:
                segment_s = part.get("duration") or 0.0
            sub = Clip(
                video=str(self.resolve(str(video))),
                source_start=float(part.get("source_start") or 0.0),
                duration=float(segment_s or 0.0),
                text=str(raw.get("text", "") or ""),
                claim_text=str(raw.get("claim_text", "") or ""),
                temporary_shot_id=part.get("shot_id") or raw.get("temporary_shot_id"),
                audio_mode=c.audio_mode,
                evidence_intervals=part.get("evidence_intervals") or raw.get("evidence_intervals"),
                rationale=str(raw.get("rationale", "") or ""),
                action_complete=raw.get("action_complete"),
                degraded=bool(raw.get("degraded_no_match")),
                source_end=float(part.get("source_end") or 0.0),
                audio_duration_us=int(raw.get("audio_duration_us", 0) or 0),
                timing_certainty=str(raw.get("timing_certainty", "") or ""),
                video_speed=float(part.get("video_speed", part.get("speed", 1.0)) or 1.0),
                window_solution=solution,
                solved_window=solution,
                window_reason="",
                visual_role=role,
                time_sensitive=bool(part.get("time_sensitive", raw.get("time_sensitive"))),
                speed_range_override=(part.get("speed_range_override")
                                      or raw.get("speed_range_override")),
                preferred_speed=part.get("preferred_speed", raw.get("preferred_speed", 1.0)),
                playback_observation=part.get("playback_observation"),
                continuity_group=part.get("continuity_group"),
                guard_override=part.get("guard_override"),
                raw_index=c.raw_index,
            )
            if sub.audio_mode == "file":
                sub.audio = c.audio
            out.append(sub)
        return out

    def _span_clip(self, parent_index: int, part_index: int, parent: Clip,
                   part: Clip, raw: dict) -> Clip:
        part.parent_index = parent_index
        part.span_index = part_index
        part.span_total = len(raw.get("span_parts") or [])
        part.multi_shot = True
        part.voice = parent.voice
        part.track_name = parent.track_name
        return part

    def _autofill_script_voiceover(self, clips: list[Clip]) -> None:
        full_script = str(self.m.get("full_script", "") or self.m.get("script", ""))
        assessment = script_polish.assess_voiceover_eligibility(full_script)
        self.script_assessment = assessment
        if not full_script:
            return
        self._event("script_voiceover_assessed", **assessment)
        targets = [c for c in clips if c.audio_mode == "tts" and not c.text.strip()]
        explicit_text = any(c.audio_mode == "tts" and c.text.strip() for c in clips)
        if explicit_text or not targets:
            return
        if assessment.get("usable"):
            chunks = script_polish.distribute_voiceover(assessment["text"], len(targets))
            for clip, chunk in zip(targets, chunks):
                clip.text = chunk
            self._event("script_voiceover_autofilled", source=assessment["status"],
                        clips=len(chunks), chars=sum(len(x) for x in chunks))
        else:
            self._warn("script_not_direct_voiceover", assessment.get("reason", "输入脚本不能直接作为口播"),
                       assessment=assessment)

    def voiceover_gate(self, clips: list[Clip]) -> Optional[dict]:
        has_voice = any((c.audio_mode in ("tts",) and c.text) or
                        c.audio_mode == "native" or c.audio_mode == "file"
                        for c in clips)
        if has_voice or self.m.get("allow_silent"):
            return None
        return {
            "status": "NEED_VOICEOVER",
            "message": "脚本没有任何口播内容（无 TTS 文案、无现场原声、无配音文件）。",
            "guidance": [
                "请确认视频口播内容：1) 提供整稿/逐分镜文案，由 TTS 配音；",
                "2) 若分镜本身带现场口播，把对应段 audio_mode 设为 native 保留原声；",
                "3) 若确为纯 BGM/字幕无旁白片，在 manifest 设 allow_silent=true。",
            ],
            "script_assessment": getattr(self, "script_assessment", None),
            "segments": [{"video": Path(c.video).name, "text": c.text} for c in clips],
        }

    def audio_selection_gate(self, clips: list[Clip]) -> Optional[dict]:
        if self.intelligent_mode_authorized():
            return None
        missing = []
        voice_spec = os.environ.get("JY_OPERATOR_VOICE", "").strip() or self.m.get("voice")
        if voice_spec is None or (isinstance(voice_spec, str) and not voice_spec.strip()):
            missing.append("voice")
        from ..audio.bgm_request import normalize
        self.m["bgm"] = normalize(self.m.get("bgm"))
        confirmed = self.m.get("audio_selection_confirmed") is True
        if not confirmed and not missing:
            missing = ["voice"]
        if confirmed and not missing:
            return None
        full = str(self.m.get("full_script", "") or self.m.get("script", ""))
        text = full + " " + " ".join(c.text for c in clips)
        voices = recommend_voices(text, topk=4)
        voice_auditions = []
        try:
            audition_dir = self.report_dir / "audio_selection" / "voice_auditions"
            voice_auditions = voice_tts.generate_audition(
                script=text, out_dir=audition_dir, topn=min(4, len(voices)))
            voice_auditions = [a for a in voice_auditions
                               if a.get("preview_file") or a.get("file")]
            for idx, audition in enumerate(voice_auditions, 1):
                audition.setdefault("preview_file", audition.get("file", ""))
                audition["order"] = idx
        except Exception as exc:
            self._warn("voice_audition_unavailable", str(exc))
        bgms, bgm_auditions = [], []
        self._event("audio_selection_required", missing=missing,
                    confirmation_required=not confirmed,
                    voice_candidates=voices, bgm_candidates=bgms)
        reply_parts = []
        if "voice" in missing:
            reply_parts.append("音色 <序号>")
        if "bgm" in missing:
            reply_parts.append("BGM <序号>")
        return {
            "status": "AUDIO_SELECTION_REQUIRED",
            "missing": missing,
            "voice_candidates": voices,
            "voice_auditions": voice_auditions,
            "bgm_candidates": bgms,
            "bgm_preview_available": bool(bgms),
            "bgm_auditions": bgm_auditions,
            "reply_format": "，".join(reply_parts),
        }

    def script_review(self, clips: list[Clip]) -> dict:
        full = str(self.m.get("full_script", ""))
        texts = [c.text for c in self._parent_clips(clips)
                 if c.audio_mode in ("tts", "native", "file")]
        review = script_polish.review_voiceover_script(full, texts)
        if not review["ok"]:
            for iss in review["issues"]:
                self._warn("script_" + iss.get("type", "issue"), iss["message"],
                           suggestion=iss.get("suggestion"))
            if self.strict_script:
                raise RuntimeError("口播文案校验未通过（strict）：" +
                                   json.dumps(review["issues"], ensure_ascii=False))
        return review

    def visual_evidence_gate(self, clips: list[Clip]) -> Optional[dict]:
        raw = getattr(self, "_raw_segments", [])
        if not raw:
            raw = [{
                "video": c.video,
                    "text": c.text,
                "claim_text": c.claim_text,
                "visual_requirements": c.visual_requirements,
                "evidence_tags": c.evidence_tags,
                "visual_tags": c.visual_tags,
                "evidence_intervals": c.evidence_intervals,
                "rationale": c.rationale,
                "action_complete": c.action_complete,
                "head_waste": c.head_waste,
                "tail_waste": c.tail_waste,
            } for c in clips]
        else:
            merged: list[dict] = []
            for index, clip in enumerate(self._parent_clips(clips)):
                item = dict(raw[index]) if index < len(raw) and isinstance(raw[index], dict) else {}
                item.setdefault("video", clip.video)
                if not str(item.get("text", item.get("caption", "")) or "").strip():
                    item["text"] = clip.text
                if not str(item.get("claim_text", "") or "").strip() and clip.claim_text:
                    item["claim_text"] = clip.claim_text
                if item.get("action_complete") is None and clip.action_complete is not None:
                    item["action_complete"] = clip.action_complete
                if not item.get("evidence_intervals") and clip.evidence_intervals:
                    item["evidence_intervals"] = clip.evidence_intervals
                merged.append(item)
            raw = merged
        require_explicit = bool(self.m.get("visual_evidence_required", True))
        report = semantic_gate.evaluate_segments(
            raw, require_explicit=require_explicit,
            category=str(self.m.get("category") or ""))
        if self.m.get("selection_mode") == "ai_editor":
            from .. import ai_editor_contract
            for index, item in enumerate(raw, 1):
                check = ai_editor_contract.validate_segment_receipt(item, index=index, verify_source=True, manifest=self.m)
                if not check["ok"]:
                    report["ok"] = False
                    report.setdefault("issues", []).append({"index": index,
                        "type": "AI_SELECTION_SOURCE_UNCERTIFIED", "reasons": check["reasons"]})
        source_items = []
        for item in raw:
            item = dict(item)
            if item.get("video"):
                item["video"] = str(self.resolve(str(item["video"])))
            source_items.append(item)
        source = visual_match.validate_source_intervals(
            source_items, probe=lambda path: self.probe(path), report_dir=self.report_dir,
            ffmpeg=str(self.ffmpeg) if self.ffmpeg else None,
            require_intervals=require_explicit)
        self._visual_source_records = source.get("records", [])
        report = visual_match.write_report(
            self.report_dir / "visual_evidence_report.json",
            semantic=report,
            source=source,
            final={"ok": None, "issues": [], "coverage": [],
                   "message": "等待稳定切片和配音定长后的最终窗口复核"})
        self.report_dir.mkdir(parents=True, exist_ok=True)
        report_path = self.report_dir / "visual_evidence_report.json"
        report["report_path"] = str(report_path)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self._visual_evidence_report = report
        self._event("visual_evidence_checked", ok=report["ok"],
                    issue_count=report["issue_count"], coverage=report["coverage"],
                    report=str(report_path))
        if report.get("semantic", {}).get("ok") and report.get("source", {}).get("ok"):
            return None
        issues = list(report["pending_items"])
        self.pending.extend(issues)
        if self.delivery_mode == "preview":
            known = set(self.preview_uncertified_reasons)
            for item in issues:
                video = str(item.get("video") or "").replace("\\", "/").rsplit("/", 1)[-1]
                text = str(item.get("text") or item.get("claim_text") or "").strip()[:36]
                miss = "；".join(str(m) for m in (item.get("missing") or [])) \
                    or str(item.get("reason") or item.get("type") or "缺口")
                line = f"VISUAL_EVIDENCE@{video}: 剧本「{text}」缺画面证据[{miss}]"
                if line not in known:
                    self.preview_uncertified_reasons.append(line)
                    known.add(line)
            self._event("visual_evidence_preview_tolerated",
                        delivery_mode=self.delivery_mode, issue_count=len(issues),
                        message="preview：视觉证据缺口已计入未认证理由，继续出稿。")
            return None
        return {
            "status": "VISUAL_EVIDENCE_REQUIRED",
            "message": "口播卖点缺少对应画面证据或镜头动作未完成，已阻止写入草稿。",
            "pending_items": issues,
            "coverage": report["coverage"],
            "report": str(self.report_dir / "visual_evidence_report.json"),
        }

    def final_visual_evidence_gate(self, clips: list[Clip]) -> Optional[dict]:
        report = getattr(self, "_visual_evidence_report", {}) or {}
        semantic = report.get("semantic", {})
        source = report.get("source", {})
        records = source.get("records", getattr(self, "_visual_source_records", []))
        by_parent = {}
        for rec in records or []:
            try:
                by_parent[int(rec.get("index"))] = rec
            except (TypeError, ValueError):
                continue
        final_items, final_records = [], []
        for index, c in enumerate(clips, 1):
            pid = _parent_id(c)
            rec = dict(by_parent.get(pid + 1 if pid >= 0 else index, {"evidence_intervals": []}))
            if getattr(c, "multi_shot", False):
                rec["evidence_intervals"] = [dict(x) for x in (c.evidence_intervals or [])
                                             if isinstance(x, dict)]
                rec.pop("scene_source_start", None)
                rec.pop("scene_source_end", None)
            rec["index"] = index
            final_records.append(rec)
            solved = c.solved_window if isinstance(c.solved_window, dict) else {}
            source_end = solved.get("source_end")
            if source_end is None:
                source_end = c.source_start + c.duration * float(c.video_speed or 1.0)
            final_items.append({
                "video": c.video,
                "source_start": c.source_start,
                "source_end": float(source_end),
                "duration": c.duration,
                "temporary_shot_id": c.temporary_shot_id,
                "visual_missing": bool(c.visual_missing),
                "operator_note": c.visual_missing_note,
            })
        final = visual_match.validate_final_windows(final_items, final_records)
        report = visual_match.write_report(
            self.report_dir / "visual_evidence_report.json",
            semantic=semantic, source=source, final=final)
        report["report_path"] = str(self.report_dir / "visual_evidence_report.json")
        (self.report_dir / "visual_evidence_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self._visual_evidence_report = report
        self._event("visual_evidence_final_checked", ok=report["ok"],
                    issue_count=report["issue_count"], final_coverage=final.get("coverage", []),
                    report=str(self.report_dir / "visual_evidence_report.json"))
        if report["ok"]:
            return None
        issues = list(final.get("issues", []))
        self.pending.extend(issues)
        if self.delivery_mode == "preview":
            known = set(self.preview_uncertified_reasons)
            for idx, issue in enumerate(issues):
                video = str(issue.get("video") or "").replace("\\", "/").rsplit("/", 1)[-1]
                reason = str(issue.get("reason") or issue.get("type")
                             or f"该段最终切片未覆盖卖点证据 (index {issue.get('index', idx)})")
                line = f"FINAL_VISUAL_EVIDENCE@{video}: {reason[:90]}"
                if line not in known:
                    self.preview_uncertified_reasons.append(line)
                    known.add(line)
            self._event("visual_evidence_final_preview_tolerated",
                        delivery_mode=self.delivery_mode, issue_count=len(issues),
                        message="preview：最终证据缺口已计入未认证理由，继续出稿。")
            return None
        return {
            "status": "VISUAL_EVIDENCE_REQUIRED",
            "message": "最终稳定切片未覆盖全部口播卖点证据，已阻止写入草稿。",
            "pending_items": issues,
            "report": str(self.report_dir / "visual_evidence_report.json"),
        }

    DEFAULT_VOICE_KEY = "male_energetic"

    def decide_voice(self):
        v = self.m.get("voice")
        intelligent = self.intelligent_mode_authorized()
        if intelligent and v is None:
            full = self.m.get("full_script", "") + " " + " ".join(c.text for c in self._clips)
            rec = recommend_voices(full, topk=4)
            if rec:
                self._event("voice_selected", mode="intelligent", selected=rec[0], candidates=rec)
                return rec[0]["key"], rec
        if v is None or (isinstance(v, str) and v.strip().lower() in ("default", "默认")):
            return self.DEFAULT_VOICE_KEY, None
        if isinstance(v, dict) and v.get("auto"):
            full = self.m.get("full_script", "") + " " + " ".join(c.text for c in self._clips)
            rec = recommend_voices(full, style=str(v.get("style", "")),
                                   persona=str(v.get("persona", "")), topk=4)
            return rec[0]["key"], rec
        return resolve_voice(v), None

    def stabilize(self, clips: list[Clip]):
        if not self.m.get("stabilize", True):
            return
        def analyze(c: Clip) -> tuple[Clip, object]:
            c.video_duration = self._probe_material(c)
            if c.visual_missing:
                return c, None
            want = c.duration if c.duration > 0 else 2.0
            span = 0.12 if c.audio_mode == "native" else 0.8
            w = stability.find_stable_window(
                c.video, want, requested_start=c.source_start,
                video_duration=c.video_duration, search_span=span,
                ffmpeg=str(self.ffmpeg) if self.ffmpeg else None,
                head_trim=0.0 if c.audio_mode == "native" else float(
                    self.m.get("head_trim_s", 0.3)),
                tail_trim=0.0 if c.audio_mode == "native" else float(
                    self.m.get("tail_trim_s", 0.2)))
            return c, w

        with ThreadPoolExecutor(max_workers=self.profile.analysis_workers) as ex:
            analyzed = list(ex.map(analyze, clips))
        for c, w in analyzed:
            if c.visual_missing:
                c.stable_start = 0.0
                c.stability = {
                    "status": "VISUAL_MISSING",
                    "reason": c.visual_missing_note or "没有可审计画面",
                }
                self._event("visual_missing_stability_skipped",
                            video=Path(c.video).name,
                            note=c.visual_missing_note)
                continue
            original_start = c.source_start
            c.stable_start = w.source_start
            trim_head = 0.0 if c.audio_mode == "native" else float(self.m.get("head_trim_s", 0.3))
            trim_tail = 0.0 if c.audio_mode == "native" else float(self.m.get("tail_trim_s", 0.2))
            self._event("shot_window_cleaned", video=Path(c.video).name,
                        requested_start=original_start, stable_start=w.source_start,
                        duration=w.duration, head_trim_s=trim_head, tail_trim_s=trim_tail,
                        head_waste=c.head_waste, tail_waste=c.tail_waste,
                        reason=w.reason)
            if c.head_waste > 0.0 or c.tail_waste > 0.0:
                self._warn("shot_window_cleaned", f"{Path(c.video).name}: 已应用首尾废料保护区",
                           head_waste=c.head_waste, tail_waste=c.tail_waste)
            c.stability = w.to_dict()
            if "微晃" in w.reason:
                self._warn("shaky_shot", f"{Path(c.video).name}: {w.reason}")
        self._event("stability_completed", clips=len(clips), workers=self.profile.analysis_workers)

    def score_storyboard(self, clips: list[Clip]) -> None:
        scores = []
        previous = None
        for index, clip in enumerate(self._parent_clips(clips)):
            duration = clip.duration or min(max(clip.video_duration, 0.0), 2.0)
            score = script_polish.score_storyboard_shot(
                clip.text, duration_s=duration, video_name=Path(clip.video).name,
                previous=previous)
            score["index"] = index
            score["video"] = Path(clip.video).name
            if score["score"] < 0.5:
                if (clip.audio_mode == "mute" and not clip.text
                        and not getattr(clip, "multi_shot", False)):
                    old_duration = clip.duration
                    clip.duration = min(old_duration or 2.0, 1.5)
                    score["adjustment_applied"] = "silent_duration_cap"
                    score["duration_before"] = old_duration or 2.0
                    score["duration_after"] = clip.duration
                else:
                    score["adjustment_applied"] = "warning_only_audio_preserved"
                self._warn("storyboard_low_confidence",
                           f"{Path(clip.video).name}: 分镜理解置信度较低",
                           score=score)
            else:
                score["adjustment_applied"] = "none"
            self._event("storyboard_scored", **score)
            scores.append(score)
            previous = score.get("fields") or {}
        self._storyboard_scores = scores

    def synthesize(self, clips: list[Clip], global_voice):
        from .. import rulepack
        if rulepack.for_manifest(self.m).get("category") == "zhipin" and self.m.get("narration_timing_file"):
            from . import recovery_audio
            from ..audio.narration_preparation import NarrationError
            try:
                bound = recovery_audio.bind(self.m)
                for clip in clips:
                    if clip.audio_mode != "tts" or not clip.text:
                        continue
                    index = _parent_id(clip)
                    index = index if index >= 0 else clip.raw_index
                    segment = bound["segments"][index]
                    if index < 0 or segment.get("text") != clip.text:
                        raise ValueError("FROZEN_NARRATION_SENTENCE_CHANGED")
                    clip.audio, clip.audio_mode, clip.tts_path = segment["audio"], "file", None
                self.m = bound
                self._event("tts_reused_frozen", clips=len(clips))
                return None
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                raise NarrationError("FROZEN_NARRATION_BINDING_REQUIRED:" + str(exc)) from exc
        groups: dict[str, dict] = {}
        seen_parents: set[int] = set()
        operator_voice = self.m.get("voice")
        for n, c in enumerate(clips):
            if c.audio_mode != "tts" or not c.text:
                continue
            pid = _parent_id(c)
            if pid >= 0:
                if pid in seen_parents:
                    continue
                seen_parents.add(pid)
            key = f"k{n}"
            voice = global_voice if operator_voice else (c.voice if c.voice is not None else global_voice)
            group_key = json.dumps(voice, ensure_ascii=False, sort_keys=True, default=str)
            groups.setdefault(group_key, {"voice": voice, "items": [], "clips": {}})
            groups[group_key]["items"].append({"key": key, "text": c.text})
            targets = [c] if pid < 0 else [
                other for other in clips
                if _parent_id(other) == pid
                and other.audio_mode == "tts" and other.text]
            groups[group_key]["clips"][key] = targets
        if not groups:
            return None
        tts_dir = self.report_dir / "tts"
        presets = []
        for group in groups.values():
            try:
                preset, paths = voice_tts.generate_batch(
                    group["items"], tts_dir, voice_spec=group["voice"],
                    concurrency=min(int(self.m.get("tts_concurrency", self.profile.tts_concurrency)),
                                   self.profile.tts_concurrency),
                    tempo=self.m.get("voice_tempo"),
                    edge_trim=bool(self.m.get("voice_edge_trim", True)),
                    **({"final_narration": self.m.get("narration_loudness") or {}}
                       if rulepack.for_manifest(self.m).get("category") == "zhipin" else {}))
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if rulepack.for_manifest(self.m).get("category") != "zhipin":
                    raise
                from ..audio.narration_preparation import NarrationError
                raise NarrationError("NARRATION_PREPARATION_FAILED:" + str(exc),
                    status="NARRATION_PREPARATION_FAILED") from exc
            presets.append(preset)
            for key, c in group["clips"].items():
                for target in (c if isinstance(c, list) else [c]):
                    target.tts_path = paths[key]
        self._event("tts_completed", groups=len(groups), clips=sum(len(g["items"]) for g in groups.values()))
        return presets[0] if presets else None

    def _evidence_span(self, clip: Clip) -> Optional[tuple[float, float]]:
        spans: list[tuple[float, float]] = []
        for interval in clip.evidence_intervals or []:
            if not isinstance(interval, dict):
                continue
            start = max(0.0, float(interval.get("start", 0.0) or 0.0))
            end = float(interval.get("end", 0.0) or 0.0)
            if end > start:
                spans.append((start, end))
        if not spans:
            return None
        return min(s for s, _ in spans), max(e for _, e in spans)

    def _window_covering_evidence(self, clip: Clip, target: float,
                                  head_trim: float, tail_trim: float) -> float:
        span = self._evidence_span(clip)
        if span is None:
            return clip.source_start
        span_start, span_end = span
        earliest = head_trim
        latest_end = clip.video_duration - tail_trim
        if latest_end - earliest < target:
            return clip.source_start
        if span_end - span_start >= target:
            start = span_start
        else:
            start = span_start - (target - (span_end - span_start)) / 2.0
        return max(earliest, min(start, latest_end - target))

    def _reviewed_experiment_phase(self, clip: Clip) -> bool:
        from .. import ai_editor_contract
        return ai_editor_contract.reviewed_experiment_phase(
            self.m, getattr(clip, "continuity_group", None), getattr(clip, "playback_observation", None))

    def _task_speed_cap_for_clip(self, clip: Clip) -> float | None:
        from .. import ai_editor_contract
        if self._reviewed_experiment_phase(clip):
            return None
        raw = self._raw_segment_for(clip)
        if (ai_editor_contract.selection_mode(self.m) == "ai_editor" or raw.get("selection_mode") == "ai_editor"
                or isinstance(raw.get("ai_selection"), dict)):
            return timing_contract.playback.task_absorb_speed_cap(self.m)
        return None

    def _timing_request(self, clip: Clip, sound_us: int) -> timing_contract.WindowRequest:
        frm = int(self.m.get("fps", 0) or 0) or int(timing_contract.DEFAULT_FPS)
        head_guard = timing_contract.us_of(self.m.get("head_trim_s"), 300_000)
        tail_guard = timing_contract.us_of(self.m.get("tail_trim_s"), 200_000)
        guards = getattr(clip, "guard_override", None)
        if isinstance(guards, (list, tuple)) and len(guards) == 2:
            head_guard = timing_contract.us_of(guards[0], head_guard)
            tail_guard = timing_contract.us_of(guards[1], tail_guard)
        tail_pad = timing_contract.us_of(self.m.get("tail_pad_s"), 120_000)
        span = self._evidence_span(clip)
        speed_min, speed_max = timing_contract.effective_speed_range(
            self._clip_role(clip),
            time_sensitive=bool(getattr(clip, "time_sensitive", False)),
            override=getattr(clip, "speed_range_override", None),
            playback_observation=getattr(clip, "playback_observation", None))
        speed_min, speed_max = timing_contract.playback.capped_range(
            (speed_min, speed_max), self._task_speed_cap_for_clip(clip))
        source_in = float(clip.source_start)
        scene_end = float(clip.source_end or 0.0)
        source_out = scene_end if scene_end > source_in else float(clip.video_duration)
        raw = self._raw_segment_for(clip)
        receipt = raw.get("ai_selection")
        selected_catalog_window = False
        if isinstance(receipt, dict) and receipt.get("basis") == "catalog_window" and self.m.get("catalog_id"):
            reference = receipt.get("catalog_reference")
            selected_catalog_window = (isinstance(reference, dict) and reference.get("catalog_id") == self.m["catalog_id"]
                and receipt.get("window_us") == {"start": to_us(source_in), "end": to_us(source_out)})
        if selected_catalog_window:
            # The catalog already solved this cut, including any applicable trim.
            head_guard = tail_guard = 0
        elif isinstance(receipt, dict) and not isinstance(guards, (list, tuple)):
            try:
                scene_in = float(raw["scene_source_start"])
                scene_out = float(raw["scene_source_end"])
                original_in = float(raw.get("guard_source_start", scene_in))
                original_out = float(raw.get("guard_source_end", scene_out))
                if (math.isfinite(original_in) and math.isfinite(original_out)
                        and 0 <= original_in <= scene_in <= source_in < source_out <= scene_out <= original_out):
                    head_guard = max(0, head_guard - int(round((source_in - original_in) * US)))
                    tail_guard = max(0, tail_guard - int(round((original_out - source_out) * US)))
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        stable = getattr(clip, "stable_start", None)
        preferred_us = None
        if stable is not None:
            candidate = int(round(float(stable) * US))
            if source_in * US <= candidate <= source_out * US:
                preferred_us = candidate
        from ..policy import continuity
        paired = continuity.is_experiment(clip.continuity_group)
        if paired:
            span = (min(source_in, span[0]), max(source_out, span[1])) if span else (source_in, source_out)
        phase = timing_contract.presentation.get(raw.get('presentation_observation'))
        if phase:
            head_guard = tail_guard = 0
            preferred_us = phase['start_us']
        return timing_contract.WindowRequest(
            source_in_us=int(round(source_in * US)),
            source_out_us=int(round(source_out * US)),
            audio_duration_us=int(sound_us),
            tail_pad_us=tail_pad, head_guard_us=head_guard, tail_guard_us=tail_guard,
            transition_in_handle_us=int(getattr(clip, "transition_in_handle_us", 0) or 0),
            transition_out_handle_us=int(getattr(clip, "transition_out_handle_us", 0) or 0),
            evidence_start_us=None if span is None else int(round(span[0] * US)),
            evidence_end_us=None if span is None else int(round(span[1] * US)),
            speed_min=speed_min, speed_max=speed_max,
            preferred_speed=clip.preferred_speed,
            preferred_start_us=preferred_us,
            video_duration_us=int(round(float(clip.video_duration) * US)), fps=frm,
            exact_source_timing=bool(phase) or paired or selected_catalog_window,
            allow_experiment_phase_speedup=self._reviewed_experiment_phase(clip))

    def _clip_role(self, clip: Clip) -> str:
        if str(clip.visual_role or "").strip():
            return str(clip.visual_role).strip()
        raw = self._raw_segment_for(clip)
        return str(raw.get("visual_role") or raw.get("role") or "").strip()

    def _raw_segment_for(self, clip: Clip) -> dict:
        raws = getattr(self, "_raw_segments", None) or []
        index = getattr(clip, "raw_index", -1)
        if isinstance(index, int) and 0 <= index < len(raws) and isinstance(raws[index], dict):
            return raws[index]
        for item in raws:
            if str(item.get("temporary_shot_id") or "") and \
                    str(item.get("temporary_shot_id")) == str(clip.temporary_shot_id or ""):
                return item
        return {}

    def _context_evidence_gate(self, clips: list[Clip] | None = None) -> Optional[dict]:
        from .. import ai_editor_contract
        from ..vision import window_catalog
        segments = self.m.get("segments") or []
        if not ai_editor_contract.has_context_evidence(segments):
            return None
        path = self.report_dir / window_catalog.FILENAME
        if not path.is_file() and self.m.get("recovery_stage") != "draft_write":
            source = self.m.get("material_catalog_file")
            if source:
                path = self.resolve(str(source))
        try:
            table = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            return {"status": "CONTEXT_EVIDENCE_INVALID", "failure_class": "semantic",
                    "resume_stage": "semantic_match", "formal_delivery_allowed": False,
                    "reasons": ["CONTEXT_EVIDENCE_CATALOG_REQUIRED"]}
        actual = None
        if clips is not None:
            actual = {}
            for clip in clips:
                raw_index = getattr(clip, "raw_index", -1)
                if type(raw_index) is not int or raw_index < 0 or clip.visual_missing:
                    continue
                start = to_us(clip.source_start)
                end = start + round(to_us(clip.duration) * float(clip.video_speed or 1.0))
                actual.setdefault(raw_index + 1, []).append({"shot_id": clip.temporary_shot_id,
                    "video": clip.video, "start_us": start, "end_us": end})
        check = ai_editor_contract.validate_context_evidence(segments, table, manifest=self.m, placed_cuts=actual)
        if check["ok"]:
            return None
        return {"status": "CONTEXT_EVIDENCE_INVALID", "failure_class": "semantic",
                "resume_stage": "semantic_match", "formal_delivery_allowed": False,
                "reasons": check["reasons"]}

    def _audio_slice_us(self, clip: Clip) -> int:
        if not getattr(clip, "multi_shot", False):
            return 0
        return max(0, int(clip.start_us) - int(
            getattr(clip, "audio_clip_start_us", 0) or 0))

    def _tail_pad_us(self) -> int:
        return timing_contract.us_of(self.m.get("tail_pad_s"),
                                     timing_contract.DEFAULT_TAIL_PAD_US)

    def _mark_audio_origin(self, clip: Clip, cursor: int) -> int:
        pid = _parent_id(clip)
        starts = getattr(self, "_span_audio_starts", None)
        if starts is None:
            starts = self._span_audio_starts = {}
        origin = int(starts[pid]) if pid >= 0 and pid in starts else int(cursor)
        clip.audio_clip_start_us = origin
        if pid >= 0:
            starts[pid] = origin
        return origin

    def _align_span_clip(self, clip: Clip, cursor: int, whole_audio_us: int = 0) -> bool:
        index = self._span_index_in(clip, self._clips or [])
        total = max(1, int(getattr(clip, "span_total", 1) or 1))
        is_last = index >= total
        pad_us = self._tail_pad_us() if is_last else 0
        audio_origin_us = self._mark_audio_origin(clip, cursor)
        slice_audio_us = max(0, int(cursor) - int(audio_origin_us))
        solved = clip.solved_window if isinstance(clip.solved_window, dict) else {}
        source_end = solved.get("source_end")
        material_us = (to_us(float(source_end)) - to_us(clip.source_start)
                       if source_end is not None
                       else to_us(clip.duration * float(clip.video_speed or 1.0)))
        video_us = to_us(clip.video_duration)
        if to_us(clip.source_start) + material_us > video_us + 1000:
            self._timing_issue(clip, timing_contract.REASON_SOURCE_TOO_SHORT,
                               sound_us=to_us(clip.duration),
                               avail_us=max(0, video_us - to_us(clip.source_start)),
                               detail={"scope": "span_part", "span_index": index,
                                       "material_us": material_us,
                                       "source_start_us": to_us(clip.source_start),
                                       "video_duration_us": video_us})
            return False
        avail_us = max(0, int(whole_audio_us) - slice_audio_us) + pad_us
        if to_us(clip.duration) > avail_us + 1000:
            self._timing_issue(
                clip, "SPAN_SLICE_OVERFLOW", sound_us=to_us(clip.duration),
                avail_us=avail_us,
                detail={"scope": "span_part", "span_index": index,
                        "slice_us": slice_audio_us, "tail_pad_us": pad_us,
                        "span_index_is_last": is_last})
            return False
        if is_last and whole_audio_us > 0:
            expected_end_us = int(audio_origin_us) + int(whole_audio_us) + pad_us
            tol_us = timing_contract.frame_us(self._fps())
            actual_end_us = int(cursor) + to_us(clip.duration)
            if abs(actual_end_us - expected_end_us) > tol_us:
                self._timing_issue(
                    clip, "SPAN_TIMELINE_MISMATCH",
                    sound_us=int(whole_audio_us),
                    avail_us=expected_end_us - int(audio_origin_us),
                    detail={"scope": "span_last_part", "span_index": index,
                            "audio_origin_us": int(audio_origin_us),
                            "whole_audio_us": int(whole_audio_us),
                            "tail_pad_us": pad_us,
                            "expected_end_us": expected_end_us,
                            "actual_end_us": actual_end_us,
                            "delta_us": actual_end_us - expected_end_us,
                            "tolerance_us": tol_us})
                return False
        clip.start_us = cursor
        clip.runtime_audio_us = max(0, int(clip.duration * US) - pad_us)
        self._event("timing_span_aligned", video=Path(clip.video).name,
                    span_index=index, start_us=clip.start_us,
                    segment_us=to_us(clip.duration), audio_slice_us=slice_audio_us,
                    runtime_audio_us=clip.runtime_audio_us,
                    audio_clip_start_us=clip.audio_clip_start_us,
                    speed=clip.video_speed)
        return True

    def align_audio_video(self, clips: list[Clip]):
        cursor = 0
        for c in clips:
            if not c.video_duration:
                c.video_duration = self._probe_material(c)
            sound_dur = 0.0
            if c.audio_mode == "tts" and c.tts_path:
                sound_dur = self.probe(c.tts_path)["duration"]
            elif c.audio_mode in ("file",) and c.audio:
                sound_dur = self.probe(c.audio)["duration"]
            elif c.audio_mode == "native":
                sound_dur = c.duration
            if sound_dur > 0 and c.audio_mode in ("tts", "file"):
                c.runtime_audio_us = int(round(sound_dur * US))
            if sound_dur > 0:
                if c.audio_mode == "native":
                    boundary = c.video_duration
                    avail = boundary - c.source_start
                    if avail + 1e-3 < sound_dur:
                        self._timing_issue(c, timing_contract.REASON_SOURCE_TOO_SHORT,
                                           sound_us=int(round(sound_dur * US)),
                                           avail_us=int(round(avail * US)))
                        if self.delivery_mode == "preview":
                            c.duration = float(max(avail, 0.0))
                    else:
                        c.duration = float(sound_dur)
                else:
                    if bool(getattr(c, "multi_shot", False)):
                        if not self._align_span_clip(
                                c, cursor, int(round(sound_dur * US))):
                            if self.delivery_mode == "preview":
                                avail_s = float(max(
                                    c.video_duration - float(c.source_start), 0.0))
                                c.duration = float(
                                    max(min(avail_s, c.duration or 1.0), 0.0))
                                if c.duration <= 0.0:
                                    c.duration = 0.2
                                c.start_us = cursor
                                cursor += to_us(c.duration)
                                self.preview_uncertified_reasons.append(
                                    f"多镜子段无解:{Path(c.video).name} "
                                    f"按素材余量出占位 {c.duration:.2f}s")
                                self._event(
                                    "span_preview_placeholder",
                                    video=Path(c.video).name,
                                    start_us=c.start_us,
                                    duration_us=to_us(c.duration),
                                    reason="span_align_failed")
                            continue
                        cursor = c.start_us + to_us(c.duration)
                        continue
                    req = self._timing_request(c, int(round(sound_dur * US)))
                    solution = timing_contract.solve_window_waste_aware(
                        req, c.head_waste, c.tail_waste)
                    waste = solution.detail.get("waste_trim") if solution.ok else None
                    if waste and waste.get("status") == timing_contract.WASTE_TRIM_RELAXED:
                        self._warn("waste_trim_relaxed",
                                   f"{Path(c.video).name}: 按头尾废料裁切后放不下这句，已退回基础保护区",
                                   head_waste=c.head_waste, tail_waste=c.tail_waste,
                                   trimmed_reason=waste.get("trimmed_reason"))
                    if not solution.ok:
                        self._timing_issue(c, solution.reason, sound_us=req.audio_duration_us,
                                           detail=solution.detail)
                        if self.delivery_mode == "preview":
                            c.duration = float(max(
                                min(req.usable_us, req.timeline_us) / US, 0.0))
                    else:
                        c.solved_window = solution.to_dict()
                        c.source_start = solution.source_start_us / US
                        c.video_speed = solution.speed if req.exact_source_timing else frame_speed(
                            solution.speed, req.speed_min, req.speed_max,
                            fps=req.fps)
                        c.duration = solution.segment_us / US
                        c.start_us = cursor
                        cursor += int(solution.segment_us)
                        self._event(
                            "timing_window_solved", video=Path(c.video).name,
                            audio_duration_us=req.audio_duration_us,
                            source_start_us=solution.source_start_us,
                            source_end_us=solution.source_end_us,
                            speed=c.video_speed, segment_us=solution.segment_us,
                            handle_room_us=solution.handle_room_us)
                        continue
            elif c.audio_mode == "mute":
                boundary = c.video_duration - max(0.0, float(self.m.get("tail_trim_s", 0.2) or 0.0))
                c.duration = min(c.duration or 2.0, max(boundary - c.source_start, 0.1))
            else:
                boundary = c.video_duration - max(0.0, float(self.m.get("tail_trim_s", 0.2) or 0.0))
                avail = max(boundary - c.source_start, 0.0)
                c.duration = c.duration or avail
            c.start_us = cursor
            cursor += to_us(c.duration)
        self.total_us = cursor

    def _timing_issue(self, clip: Clip, reason: str, *, sound_us: int,
                      avail_us: int = 0, detail: dict | None = None) -> None:
        issue = {
            "video": Path(clip.video).name,
            "temporary_shot_id": clip.temporary_shot_id,
            "reason": reason,
            "audio_duration_us": int(sound_us),
            "available_us": int(avail_us),
            "detail": detail or {},
            "message": "该段配音时长在素材允许的窗口内无解（含保护区、转场把手、"
                       "变速范围与证据覆盖约束）；需重规划换镜/拼多镜/报缺口，"
                       "不得截断音频或拉长画面",
        }
        self.sync_issues.append(issue)
        self._event("timing_infeasible", **issue)

    def _uncertified_coverage(self) -> Optional[dict]:
        coverage = self.m.get("claim_gate_coverage")
        if not isinstance(coverage, dict) or not coverage:
            return None
        cert = str(coverage.get("certification") or "").strip().upper()
        reasons = [str(r) for r in (coverage.get("uncertified_reasons") or []) if str(r)]
        if cert == "CERTIFIED" and not reasons:
            return None
        return coverage

    def _coverage_report(self) -> Optional[dict]:
        coverage = self._uncertified_coverage()
        reasons = list(coverage.get("uncertified_reasons") or []) if coverage else []
        if self.delivery_mode == "preview":
            reasons = list(reasons) + list(self.preview_uncertified_reasons)
        if not coverage and not self.preview_uncertified_reasons:
            if self.delivery_mode == "formal":
                return None
            coverage = {}
        report = dict(coverage or {})
        report["delivery_mode"] = self.delivery_mode
        report["formal_delivery_allowed"] = (
            self.delivery_mode == "formal" and not self.preview_uncertified_reasons)
        if reasons:
            report["uncertified_reasons"] = reasons
            report["certification"] = str(report.get("certification") or "UNCERTIFIED")
        return report

    def _fps(self) -> float:
        try:
            value = float(self.m.get("fps", 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        return value if value > 0 else float(timing_contract.DEFAULT_FPS)

    def _invariant_items(self, clips: list[Clip], built: list[dict]) -> list[dict]:
        by_index: dict[int, dict] = {}
        for row in built or []:
            if isinstance(row, dict) and "index" in row:
                by_index[int(row["index"])] = row
        items: list[dict] = []
        for index, c in enumerate(clips):
            span = self._evidence_span(c)
            row = by_index.get(index, {})
            speed_min, speed_max = timing_contract.effective_speed_range(
                self._clip_role(c), time_sensitive=bool(c.time_sensitive),
                override=getattr(c, "speed_range_override", None),
                playback_observation=getattr(c, "playback_observation", None))
            speed_min, speed_max = timing_contract.playback.capped_range(
                (speed_min, speed_max), self._task_speed_cap_for_clip(c))
            speed = float(c.video_speed or 1.0)
            solved = c.solved_window if isinstance(c.solved_window, dict) else {}
            source_end_us = solved.get("source_end")
            source_end_us = (to_us(float(source_end_us)) if source_end_us is not None
                             else to_us(c.source_start + c.duration * speed))
            if getattr(c, "multi_shot", False):
                span_total = max(1, int(getattr(c, "span_total", 1) or 1))
                tail_pad_us = (self._tail_pad_us()
                               if self._span_index_in(c, clips) >= span_total else 0)
            else:
                tail_pad_us = self._tail_pad_us()
            items.append({
                "index": index,
                "video": Path(c.video).name,
                "audio_mode": c.audio_mode,
                "source_start_us": to_us(c.source_start),
                "source_end_us": source_end_us,
                "segment_us": to_us(c.duration),
                "audio_duration_us": (int(c.runtime_audio_us) or to_us(c.duration)),
                "tail_pad_us": tail_pad_us,
                "video_duration_us": to_us(c.video_duration),
                "material_duration_us": to_us(c.video_duration),
                "video_speed": speed,
                "speed_range": [speed_min, speed_max],
                "allow_experiment_phase_speedup": self._reviewed_experiment_phase(c),
                "evidence_start_us": None if span is None else to_us(span[0]),
                "evidence_end_us": None if span is None else to_us(span[1]),
                "actual_video_us": (int(row["duration_us"]) if row.get("duration_us")
                                    else None),
            })
        return items

    _CONTRADICTORY_CODES = (
        timing_contract.INV_WINDOW_OUT_OF_BOUNDS,
        timing_contract.INV_APERTURE_MISMATCH,
        timing_contract.INV_SPEED_OUT_OF_RANGE,
    )

    def _invariant_gate(self, clips: list[Clip], *, stage: str,
                        built: Optional[list[dict]] = None) -> Optional[dict]:
        violations = timing_contract.check_invariants(
            self._invariant_items(clips, built or []), fps=self._fps())
        if not violations:
            return None
        contradictory = [v for v in violations
                         if str(v.get("code", "")) in self._CONTRADICTORY_CODES]
        if self.delivery_mode == "preview" and not contradictory:
            known = set(self.preview_uncertified_reasons)
            self.preview_uncertified_reasons.extend(
                m for m in (f"PREVIEW_{v.get('code')}@{v.get('index')}"
                            for v in violations) if m not in known)
            self._event("preview_invariants_tolerated", stage=stage,
                        violation_count=len(violations),
                        codes=sorted({str(v.get("code")) for v in violations}),
                        message="预览稿存在未解出的占位段，已如实记账不阻断。")
            return None
        if contradictory:
            if self.delivery_mode == "preview":
                return {
                    "status": "PREVIEW_BLOCKED_BY_INVARIANTS",
                    "draft_path": None,
                    "delivery_mode": "preview", "stage": stage,
                    "violations": contradictory,
                    "reason": "时间轴自相矛盾（窗口越界/窗口倒挂/切片与解不一致/"
                              "变速越界），本次未生成草稿。预览放宽的是「未解出的"
                              "段落先出占位图」，不是「解错了也照发」。",
                    "formal_delivery_allowed": False,
                }
            return {
                "status": "TIMING_INVARIANT_VIOLATION",
                "draft_path": None, "stage": stage,
                "violations": violations,
                "reason": f"时序不变量校验未通过（{stage}），已阻止生成草稿，"
                          "请重规划换镜或拼多。",
            }
        return {
            "status": "TIMING_INVARIANT_VIOLATION",
            "draft_path": None, "stage": stage, "violations": violations,
            "reason": f"写入前时序不变量校验未通过（{stage}），已阻止生成草稿，"
                      "请重规划换镜或拼多镜。",
        }

    def validate_audio_video_sync(self, clips: list[Clip]) -> Optional[dict]:
        if self.sync_issues:
            infeasible = [i for i in self.sync_issues if i.get("detail") is not None
                          or str(i.get("reason", "")).startswith(
                              ("SOURCE_", "EVIDENCE_", "SPEED_", "SPAN_", "NO_"))]
            if infeasible:
                if self.delivery_mode == "preview":
                    return self._preview_tolerated("TIMING_INFEASIBLE", self.sync_issues,
                                                   "存在无解段落，预览稿按素材可用长度出占位画面，仅供参考。")
                return {"status": "TIMING_INFEASIBLE", "issues": self.sync_issues,
                        "message": "存在无解段落：配音时长在素材允许窗口内装不下，"
                                   "已阻止写入草稿，交编排层重规划。"}
            if self.delivery_mode == "preview":
                return self._preview_tolerated("AUDIO_VIDEO_MISMATCH", self.sync_issues,
                                               "存在音画时长错位，预览稿仍出图，仅供参考。")
            return {"status": "AUDIO_VIDEO_MISMATCH", "issues": self.sync_issues,
                    "message": "音频时长超过可用画面，已阻止写入草稿。"}
        total = self.total_us / US
        if total < 0:
            return {"status": "AUDIO_VIDEO_MISMATCH", "issues": [{"reason": "负时间轴长度"}]}
        return None

    def _preview_tolerated(self, status: str, issues: list, message: str) -> None:
        self.preview_uncertified_reasons.append(
            f"PREVIEW_{status}: {len(issues)} 段时序问题未解决")
        self._event("preview_tolerated", status=status, issue_count=len(issues),
                    delivery_mode=self.delivery_mode, message=message)
        return None

    def _parent_clip_of(self, clip: Clip):
        pid = _parent_id(clip)
        if pid < 0:
            return clip
        for other in (getattr(self, "_clips", None) or []):
            if _parent_id(other) == pid:
                return other
        return clip

    def _same_span(self, prev: Clip, cur: Clip) -> bool:
        if not getattr(cur, "multi_shot", False) and not getattr(prev, "multi_shot", False):
            return False
        a = _parent_id(prev, -2)
        b = _parent_id(cur, -2)
        return a >= 0 and a == b

    def _span_index_in(self, clip: Clip, clips: list[Clip]) -> int:
        pid = _parent_id(clip)
        if pid < 0:
            return 1
        position = 0
        for other in clips:
            if _parent_id(other) == pid:
                position += 1
                if other is clip:
                    return position
        return int(getattr(clip, "span_index", 0) or 0) + 1

    def _clip_speed(self, clip: Clip) -> float:
        return float(getattr(clip, "video_speed", 1.0) or 1.0)

    def _transition_for(self, prev: Clip, cur: Clip, *, cut_inside_span: bool = False):
        prev_speed = self._clip_speed(prev)
        cur_speed = self._clip_speed(cur)
        prev_end = prev.source_start + prev.duration * prev_speed
        peak = (cur.stability or {}).get("peak_motion")
        if cut_inside_span or prev.continuity_group or cur.continuity_group:
            prev.transition_out_handle_us = 0
            cur.transition_in_handle_us = 0
            cur.transition = None
            return None
        t = stability.recommend_transition(prev.video, cur.video,
                                           prev_source_end=prev_end,
                                           cur_source_start=cur.source_start,
                                           cur_peak_motion=peak)
        cur.transition = t
        if not t:
            return None
        same_source = (Path(prev.video).resolve() == Path(cur.video).resolve())
        half_us = int(round(to_us(t.get("duration", 0.0)) * 0.5))
        if same_source and half_us > 0:
            prev.transition_out_handle_us = half_us
            cur.transition_in_handle_us = half_us
        else:
            cur.transition_in_handle_us = 0
        if cur_speed != prev_speed:
            self._event("transition_speed_note", index=0,
                        prev_speed=prev_speed, cur_speed=cur_speed)
        return t

    def plan_transitions(self, clips: list[Clip]):
        from .. import rulepack
        if rulepack.detect_category(self.m)[0] == "zhipin":
            for clip in clips:
                clip.transition = None
                clip.transition_in_handle_us = clip.transition_out_handle_us = 0
            return
        if not self.m.get("auto_transition", False):
            return
        for i in range(1, len(clips)):
            prev, cur = clips[i - 1], clips[i]
            self._transition_for(prev, cur, cut_inside_span=self._same_span(prev, cur))

    def prepare_bgm(self) -> Optional[str]:
        from ..audio.bgm_request import normalize
        from ..audio.final_bgm import prepare_task_bgm
        import uuid
        spec = normalize(self.m.get("bgm"))
        if spec.get("path"):
            spec["path"] = str(self.resolve(spec["path"]))
        script = str(self.m.get("full_script") or "".join(
            str(row.get("text") or "") for row in self.m.get("segments", [])))
        state = self.resolve(self.m["bgm_state_dir"]) if self.m.get("bgm_state_dir") else self.report_dir / "bgm_selection"
        try:
            result = prepare_task_bgm(spec, script=script,
                task_id=str(self.m.get("task_id") or self.m.get("record_id") or self.m.get("draft_name") or "draft"),
                batch_id=self.m.get("batch_id") or self.m.get("batch_identity"), state_dir=state,
                output_dir=self.report_dir / "bgm" / ("attempt-" + uuid.uuid4().hex[:10]),
                duration_us=self.total_us, ffmpeg=str(self.ffmpeg or "ffmpeg"), ffprobe=str(self.ffprobe or "ffprobe"))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            self._warn("bgm_prepare_failed", str(exc))
            self._bgm_failure = str(exc)
            return None
        self._bgm_choice = result["selected"]
        self._bgm_receipt = result
        self._event("bgm_prepared", music_id=self._bgm_choice.get("music_id"),
                    title=self._bgm_choice.get("title"), measured_lufs=result["measured_lufs"])
        return result["path"]

    def _normalize_narrations(self, clips: list[Clip]) -> dict[str, str]:
        if hasattr(self, "_paper_audio_overrides"):
            from ..runtime.file_safety import content_identity
            for path, identity in self._paper_audio_signatures.items():
                if content_identity(path) != identity:
                    raise ValueError("NARRATION_CHANGED_AFTER_GAP_GATE")
            return self._paper_audio_overrides
        spec = self.m.get("narration_loudness")
        spec = spec if isinstance(spec, dict) else {}
        if spec.get("enabled") is False:
            self._event("narration_loudness_disabled")
            return {}
        target = float(spec.get("target_lufs", audio_loudness.TARGET_LUFS))
        gain_db = float(spec.get("gain_db", 0.0))
        ffmpeg = str(self.ffmpeg) if self.ffmpeg else "ffmpeg"
        ffprobe = str(self.ffprobe) if self.ffprobe else "ffprobe"
        out_dir = self.report_dir / "loudness"

        retained_tts = {str(Path(p).resolve()) for p in self.m.get("retained_tts_audio", [])}
        wanted: dict[str, str] = {}
        prepared_overrides: dict[str, str] = {}
        from .. import rulepack
        from ..audio import narration_preparation
        paper = rulepack.for_manifest(self.m).get("category") == "zhipin"
        for c in clips:
            raw = c.tts_path if c.audio_mode == "tts" else c.audio if c.audio_mode == "file" else None
            if not raw or (c.audio_mode == "file" and str(Path(raw).resolve()) not in retained_tts):
                continue
            src = Path(raw)
            key = str(src)
            if key in wanted:
                continue
            fixed_record = None
            if paper:
                fixed = self.m.get("_paper_fixed_narrations") or {}
                fixed_record = fixed.get(str(src.resolve())) or next((r for r in fixed.values()
                    if str(Path(r["path"]).resolve()) == str(src.resolve())), None)
            if fixed_record:
                from ..runtime.file_safety import content_identity
                if (str(src.resolve()) == fixed_record["source"]["path"]
                        and content_identity(src)["sha256"] != fixed_record["source"]["sha256"]):
                    raise narration_preparation.NarrationError("FROZEN_NARRATION_SOURCE_CHANGED")
                checked = narration_preparation.prepared(fixed_record["path"], narration_preparation.settings(
                    self.m.get("narration_loudness"), edge_trim=fixed_record["settings"]["edge_trim"]))
                if checked is None or checked["output"]["sha256"] != fixed_record["output"]["sha256"]:
                    raise narration_preparation.NarrationError("FROZEN_NARRATION_ASSET_CHANGED")
                prepared_overrides[key] = checked["path"]
                continue
            if paper and narration_preparation.prepared(src, narration_preparation.settings(
                    self.m.get("narration_loudness"), edge_trim=bool(self.m.get("voice_edge_trim", True)))):
                prepared_overrides[key] = key
                continue
            wanted[key] = str(audio_loudness.normalized_path(src, out_dir, target_lufs=target + gain_db))

        file_mode = [str(c.audio) for c in clips
                     if c.audio_mode == "file" and c.audio and str(Path(c.audio).resolve()) not in retained_tts]
        if file_mode:
            self._event("narration_loudness_file_mode_untouched",
                        count=len(file_mode),
                        message="file 模式配音由操作方指定，未做响度归一。")
        if not wanted:
            return prepared_overrides

        def _one(item: tuple[str, str]) -> tuple[str, str, dict]:
            src_key, dst = item
            detail = audio_loudness.normalize_narration(
                Path(src_key), Path(dst), ffmpeg=ffmpeg, ffprobe=ffprobe,
                target_lufs=target + gain_db)
            if detail.get("skipped") or not Path(dst).is_file():
                raise ValueError("NARRATION_NORMALIZATION_FAILED:" + str(detail.get("skipped")))
            return src_key, dst, detail

        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=self.profile.staging_workers) as ex:
            results = list(ex.map(_one, wanted.items()))
        overrides = {src: dst for src, dst, _ in results}
        details = [d for _, _, d in results]
        done = [d for d in details if d.get("out_lufs") is not None]
        self._event(
            "narration_loudness_normalized", count=len(details),
            normalized=len(done),
            skipped=[d.get("skipped") for d in details if d.get("skipped")],
            target_lufs=target + gain_db, gain_db=gain_db,
            in_spread_lu=(round(max(d["in_lufs"] for d in details) -
                                min(d["in_lufs"] for d in details), 2)
                          if all("in_lufs" in d for d in details) else None),
            out_spread_lu=(round(max(d["out_lufs"] for d in done) -
                                 min(d["out_lufs"] for d in done), 2) if done else None),
            elapsed_s=round(time.perf_counter() - started, 3),
            details=details)
        return {**overrides, **prepared_overrides}

    def _stage(self, source: Path, media_dir: Path) -> str:
        from ..runtime.file_safety import atomic_write_text
        media_dir.mkdir(parents=True, exist_ok=True)
        source = Path(source).resolve()
        before = self._file_signature(source)
        admitted = getattr(self, "_admitted_source_stats", {}).get(str(source))
        if admitted is not None and admitted != before:
            raise ValueError("MATERIAL_SOURCE_CHANGED_AFTER_ADMISSION")
        source_hash = hashlib.sha256(f"{source}|{before[0]}|{before[1]}".encode()).hexdigest()
        dst = media_dir / f"{source.stem}_{source_hash[:16]}{source.suffix}"
        marker = dst.with_name(dst.name + ".stage.json")
        def reusable():
            try:
                saved = json.loads(marker.read_text(encoding="utf-8"))
                return (dst.is_file() and dst.stat().st_size == before[0]
                        and saved.get("source") == source_hash
                        and saved.get("destination_stat") == list(self._file_signature(dst)))
            except (OSError, ValueError, AttributeError):
                return False
        if reusable():
            return str(dst)
        fd, temporary = tempfile.mkstemp(prefix=".stage-", suffix=source.suffix, dir=media_dir)
        os.close(fd)
        temporary = Path(temporary)
        try:
            shutil.copy2(source, temporary)
            if self._file_signature(source) != before or temporary.stat().st_size != before[0]:
                raise ValueError("MATERIAL_SOURCE_CHANGED_DURING_STAGING")
            os.replace(temporary, dst)
            atomic_write_text(marker, json.dumps({"source": source_hash,
                "destination_stat": list(self._file_signature(dst))}))
        finally:
            temporary.unlink(missing_ok=True)
        return str(dst)

    def _upload_videos_and_check_capacity(self, clips: list[Clip]) -> Optional[dict]:
        unique = list(dict.fromkeys(str(Path(c.video).resolve()) for c in clips))
        started = time.perf_counter()
        self._admitted_source_stats = {source: self._file_signature(Path(source)) for source in unique}
        self._uploaded_videos = {source: source for source in unique}
        detail = capacity.summarize_sources([Path(p) for p in unique])
        detail["admission_elapsed_s"] = round(time.perf_counter() - started, 3)
        detail["staging_mode"] = "copy_once_at_draft_write"
        detail["intermediate_copy_bytes"] = 0
        if not self.capacity_guard:
            self._event("capacity_admission_bypassed", reason="calibration_only", sources=detail)
            return None
        blocker, _ = capacity.admission_result(
            [Path(p) for p in unique], storage_path=self._drafts_root)
        self._event("capacity_admission", **detail, blocked=bool(blocker), check_stage="before_staging")
        if blocker:
            limit = blocker.get("safe_source_limit")
            if limit:
                blocker["message"] = f"上传数量单次只支持最多传 {limit} 条，请重新调整后再试～"
            return blocker
        return None

    def _playback_gate(self, clips: list[Clip]) -> Optional[dict]:
        from ..policy import playback
        conflicts = []
        for index, clip in enumerate(clips):
            solved = clip.solved_window if isinstance(clip.solved_window, dict) else {}
            try:
                task_speed_cap = self._task_speed_cap_for_clip(clip)
                start = to_us(clip.source_start)
                target = to_us(clip.duration)
                end = start + round(target * clip.video_speed)
                if "source_end" in solved and abs(to_us(float(solved["source_end"])) - end) > 2:
                    conflicts.append({"code": "PLAYBACK_SOLVED_WINDOW_CHANGED",
                                      "index": clip.raw_index + 1 if clip.raw_index >= 0 else index + 1,
                                      "actual_end_us": end, "solved_end_us": to_us(float(solved["source_end"]))})
            except (ValueError, TypeError, OverflowError) as exc:
                if str(exc) == "SCENE_SPEED_LIMIT_INVALID":
                    return {"status": "ENV_ERROR", "failure_class": "environment",
                            "failure_code": "SCENE_SPEED_LIMIT_INVALID", "retryable": False,
                            "draft_path": None, "formal_delivery_allowed": False}
                start = end = target = None
                task_speed_cap = None
            if playback.experiment_phase_window(clip.playback_observation) and not self._reviewed_experiment_phase(clip):
                conflicts.append({"code": "EXPERIMENT_SPEED_AUTHORIZATION_MISSING", "index": index + 1})
            conflicts.extend(playback.conflicts(start_us=start, end_us=end, target_us=target,
                speed=clip.video_speed, time_sensitive=clip.time_sensitive,
                observation=clip.playback_observation, task_speed_cap=task_speed_cap,
                index=clip.raw_index + 1 if clip.raw_index >= 0 else index + 1))
        if conflicts:
            return {"status": "TIMING_INFEASIBLE", "failure_class": "timing",
                    "failure_code": "PLAYBACK_POLICY_CONFLICT", "retryable": False,
                    "resume_stage": "semantic_match", "draft_path": None,
                    "formal_delivery_allowed": False, "playback_policy_version": playback.VERSION,
                    "conflicts": conflicts}
        return None

    def write_draft(self, clips: list[Clip], bgm_path: Optional[str]) -> dict:
        context_err = self._context_evidence_gate(clips)
        if context_err:
            return context_err
        from ..quality.continuity import runtime_errors
        from .. import ai_editor_contract
        segments = self.m.get("segments", [])
        errors = runtime_errors(clips, segments)
        if not errors and ai_editor_contract.unverified_absorption_indices(self.m, segments):
            errors.append("CONTINUITY_EXPERIMENT_THREE_STAGES_UNVERIFIED")
        if errors:
            return {"status": "TIMING_INFEASIBLE", "failure_code": "CONTINUITY_CONFLICT",
                    "issues": errors, "resume_stage": "semantic_match", "formal_delivery_allowed": False}
        try:
            limit = ai_editor_contract.source_reuse_limit(self.m)
            if limit is not None and ai_editor_contract.selection_mode(self.m) != "legacy":
                preview = self.m.get("delivery_mode") in {"preview", "preview_only", "预览"}
                actual = [{"video": c.video, "continuity_group": c.continuity_group,
                           "_source_reuse_index": c.raw_index + 1 if c.raw_index >= 0 else i + 1}
                          for i, c in enumerate(clips)
                          if not (preview and c.visual_missing)]
                errors = ai_editor_contract.source_reuse_conflict_details(actual, limit)
                if errors:
                    return {"status": "SHOT_MATCH_BLOCKED", "failure_code": "MAX_SOURCE_REUSE_EXCEEDED",
                            "issues": [e[0] for e in errors], "resume_stage": "semantic_match",
                            "draft_path": None, "formal_delivery_allowed": False}
        except ValueError as exc:
            return {"status": "ENV_ERROR", "failure_code": str(exc), "retryable": False,
                    "draft_path": None, "formal_delivery_allowed": False}
        gate = self._playback_gate(clips)
        if gate:
            return gate
        from ..runtime.headless import select_draft_backend
        try:
            backend = select_draft_backend(self.m)
        except ValueError as exc:
            return {"status": "ENV_ERROR", "reason": str(exc), "draft_path": None,
                    "formal_delivery_allowed": False}
        if backend == "headless":
            from .headless_production import write_draft
            from ..media.source_normalization import legacy_rotation_supported
            result = write_draft(self, clips, bgm_path)
            reason = str(result.get("reason") or "")
            if result.get("status") == "HEADLESS_BUILD_BLOCKED" and legacy_rotation_supported(reason):
                import uuid
                original = self.m.get("draft_name")
                self.m["draft_name"] = f"{original or '豆包剪映编排草稿'}-legacy-{uuid.uuid4().hex[:10]}"
                try:
                    fallback = self._write_legacy_draft(clips, bgm_path)
                finally:
                    if original is None:
                        self.m.pop("draft_name", None)
                    else:
                        self.m["draft_name"] = original
                fallback.update(draft_backend="legacy", fallback_reason=reason)
                return fallback
            return result
        if backend == "legacy":
            return {**self._write_legacy_draft(clips, bgm_path), "draft_backend": "legacy"}
        return {"status": "DRAFT_BACKEND_INVALID", "formal_delivery_allowed": False}

    def _write_legacy_draft(self, clips: list[Clip], bgm_path: Optional[str]) -> dict:
        import sys
        sys.path.insert(0, str(self.editor_root / "scripts"))
        from jy_wrapper import JyProject, draft  # type: ignore

        drafts_root = find_drafts_root(self.editor_root)
        name = str(self.m.get("draft_name") or "豆包剪映编排草稿")
        verdict = draft_safety.pre_write_check(
            name, Path(drafts_root), self.editor_root,
            force=bool(self.m.get("force_overwrite")))
        if not verdict.ok:
            return {"status": verdict.status if verdict.status != "BLOCKED" else "BLOCKED",
                    "reason": verdict.message}

        loudness_overrides = self._normalize_narrations(clips)
        caption_source = str(self.m.get("caption_source") or
                             ("audio" if self.m.get("selection_mode") == "ai_editor" else "legacy"))
        if caption_source not in {"audio", "legacy"}:
            return {"status": "CAPTION_CONFIG_INVALID", "reason": "caption_source must be audio or legacy"}
        if caption_source == "legacy" and self.m.get("selection_mode") == "ai_editor":
            return {"status": "CAPTION_CONFIG_INVALID", "reason": "AI editor requires final-audio captions"}
        caption_result = None
        if caption_source == "audio":
            from ..audio import audio_captions
            caption_result = audio_captions.build_captions(self.m, clips, self.report_dir / "captions",
                audio_overrides=loudness_overrides, probe=self.probe)
            if not caption_result.get("ok"):
                return {"status": "CAPTION_TIMING_UNCERTIFIED", "draft_path": None,
                        "formal_delivery_allowed": False, "issues": caption_result.get("issues", []),
                        "caption_report": str(self.report_dir / "captions" / "audio_captions.json")}
        w, h = (1080, 1920) if str(self.m.get("aspect_ratio", "9:16")) == "9:16" else (1920, 1080)
        from ..policy.production_parameters import subtitle_transform
        try:
            subtitle_position = subtitle_transform(self.m, w, h)
        except ValueError as exc:
            return {"status": "SUBTITLE_CONFIGURATION_INVALID", "reason": str(exc)}
        project = JyProject(name, width=w, height=h, drafts_root=str(drafts_root), overwrite=True)
        media_dir = Path(project.draft_dir) / "media"

        sources = []
        for c in clips:
            sources.append(Path(getattr(self, "_uploaded_videos", {}).get(
                str(Path(c.video).resolve()), c.video)))
            narration = narration_playback_path(c, loudness_overrides)
            if narration:
                sources.append(Path(narration))
        if bgm_path:
            sources.append(Path(bgm_path))
        unique_sources = list(dict.fromkeys(str(s) for s in sources))
        pressure = self._background_pressure("before_staging")
        if pressure:
            return pressure
        with ThreadPoolExecutor(max_workers=self.profile.staging_workers) as ex:
            staged = dict(zip(unique_sources,
                              ex.map(lambda s: self._stage(Path(s), media_dir), unique_sources)))
        pressure = self._background_pressure("after_staging")
        if pressure:
            return pressure

        built = []
        prev_seg = None
        narration_windows = []
        uncertified = self._uncertified_coverage()
        if uncertified is None and self.preview_uncertified_reasons:
            uncertified = {"certification": "UNCERTIFIED",
                           "coverage_status": "PREVIEW_UNRESOLVED",
                           "uncertified_reasons": list(self.preview_uncertified_reasons)}
        if uncertified:
            self._event("uncertified_mark_applied",
                        certification=uncertified.get("certification"),
                        coverage_status=uncertified.get("coverage_status"),
                        uncertified_reasons=uncertified.get("uncertified_reasons"),
                        track=UNCERTIFIED_MARK_TRACK,
                        message="本批闸门未认证，已在成片上打常驻标注。")
        pre_write_gate = self._invariant_gate(clips, stage="pre_write")
        if pre_write_gate:
            return pre_write_gate
        brightness_spec = self.m.get("brightness")
        if isinstance(brightness_spec, dict):
            brightness_value = float(brightness_spec.get(
                "value", BRIGHTNESS_KEYFRAME_VALUE))
        elif brightness_spec is None:
            brightness_value = BRIGHTNESS_KEYFRAME_VALUE
        else:
            brightness_value = float(brightness_spec)
        brightness_value = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, brightness_value))
        if brightness_value:
            self._event("brightness_rule_applied", value=brightness_value,
                        target="Video_BRoll",
                        message="通用亮度规则：视频段挂恒定亮度关键帧（端点保持，不过爆）。")
        for c in clips:
            uploaded_video = str(Path(getattr(self, "_uploaded_videos", {}).get(
                str(Path(c.video).resolve()), c.video)))
            vid = project.add_media_safe(
                staged[uploaded_video], start_time=c.start_us,
                duration=to_us(c.duration), track_name="Video_BRoll",
                source_start=to_us(c.source_start),
                speed=(float(c.video_speed) if c.video_speed else None))
            if vid is None:
                raise RuntimeError(f"视频添加失败: {c.video}")
            actual_video_us = int(getattr(getattr(vid, "target_timerange", None),
                                          "duration", to_us(c.duration)))
            vid.volume = 1.0 if c.audio_mode == "native" else 0.0
            if brightness_value:
                vid.add_keyframe(draft.KeyframeProperty.brightness, 0,
                                 brightness_value)
            if c.transition and prev_seg is not None:
                project.add_transition_simple(
                    c.transition["type"], video_segment=prev_seg,
                    duration=to_us(c.transition["duration"]))
            narration = narration_playback_path(c, loudness_overrides)
            if narration:
                a = project.add_audio_safe(
                    staged[str(Path(narration))],
                    start_time=c.start_us,
                    duration=to_us(c.duration),
                    source_start=self._audio_slice_us(c),
                    track_name="Narration")
                if a is None:
                    raise RuntimeError(f"旁白添加失败: {narration}")
                narration_windows.append({"staged_source": staged[str(Path(narration))],
                    "start_us": c.start_us, "duration_us": to_us(c.duration),
                    "source_start_us": self._audio_slice_us(c), "source_duration_us": to_us(c.duration)})
            if c.text and caption_source == "legacy":
                project.add_text_simple(
                    c.text, start_time=c.start_us, duration=to_us(c.duration),
                    track_name="Subtitles", **({"clip_settings": draft.ClipSettings(
                        transform_x=subtitle_position["x"], transform_y=subtitle_position["y"])}
                        if self.m.get("subtitle_position_px") is not None else {}))
            if c.degraded:
                self._event("degraded_segment_reported", start_us=c.start_us,
                            duration_us=to_us(c.duration), text=c.text[:24])
            built.append({"index": len(built), "start_us": c.start_us,
                          "duration_us": actual_video_us,
                          "source_start": c.source_start, "audio_mode": c.audio_mode,
                          "text": c.text, "transition": c.transition,
                          "stability": c.stability,
                          "visual_missing": bool(c.visual_missing),
                          "operator_note": c.visual_missing_note})
            prev_seg = vid

        if caption_result is not None:
            project.add_caption_cues(caption_result["cues"], track_name="Subtitles",
                                     transform_x=subtitle_position["x"],
                                     transform_y=subtitle_position["y"])

        violations = timing_contract.check_invariants(
            self._invariant_items(clips, built), fps=self._fps())
        if violations and self.delivery_mode == "preview":
            contradictory = [v for v in violations
                             if str(v.get("code", "")) in self._CONTRADICTORY_CODES]
            if contradictory:
                return {
                    "status": "PREVIEW_BLOCKED_BY_INVARIANTS",
                    "draft_path": None,
                    "delivery_mode": "preview", "stage": "post_write",
                    "violations": contradictory,
                    "reason": "预览稿的时间轴自相矛盾（窗口越界/切片与解不一致/变速越界），"
                              "本次未生成草稿。预览放宽的是「未解出的段落先出占位图」，"
                              "不是「解错了也照发」。",
                    "formal_delivery_allowed": False,
                }
            known = set(self.preview_uncertified_reasons)
            self.preview_uncertified_reasons.extend(
                m for m in (f"PREVIEW_{v.get('code')}@{v.get('index')}"
                            for v in violations) if m not in known)
            self._event("preview_invariants_tolerated",
                        delivery_mode="preview", violation_count=len(violations),
                        codes=sorted({str(v.get("code")) for v in violations}),
                        message="预览稿存在未解出的占位段，已如实记账不阻断。")
        elif violations:
            return {
                "status": "TIMING_INVARIANT_VIOLATION",
                "draft_path": str(project.draft_dir),
                "violations": violations,
                "reason": "写入前时序不变量校验未通过（段长/窗口/证据覆盖/变速），"
                          "已阻止保存草稿，请重规划换镜或拼多镜。",
            }

        if bgm_path:
            actual_video_end_us = project.get_track_duration("Video_BRoll")
            b = project.add_audio_safe(staged[bgm_path], start_time=0,
                                       duration=min(self.total_us, actual_video_end_us), track_name="BGM")
            if b is None:
                raise RuntimeError("BGM 添加失败")

        project.save()
        draft_dir = Path(project.draft_dir)
        expected_root = Path(drafts_root).resolve()
        try:
            actual_root = draft_dir.resolve().parent
        except OSError:
            actual_root = draft_dir.parent
        if actual_root != expected_root:
            return {"status": "DRAFT_ROOT_MISMATCH", "draft_path": str(draft_dir),
                    "expected_drafts_root": str(expected_root), "actual_drafts_root": str(actual_root),
                    "reason": "底层写入目录与剪映当前草稿库不一致，已停止上报成功。"}
        if not draft_dir.is_dir():
            return {"status": "DRAFT_NOT_CREATED", "draft_path": str(draft_dir),
                    "reason": "保存后未在剪映当前草稿库发现新草稿目录。"}
        if (self.m.get("selection_mode") == "ai_editor"
                or (self.m.get("selection_mode") == "rule_then_ai"
                    and any(isinstance(seg, dict) and seg.get("selection_mode") == "ai_editor"
                            for seg in self.m.get("segments") or []))):
            from .. import ai_editor_contract
            (draft_dir / "ai_selection_identity.json").write_text(json.dumps({
                "schema": "chatcut-ai-draft-v1", "selection_mode": self.m.get("selection_mode"),
                "selection_sha256": ai_editor_contract.digest(self.m.get("segments", [])),
                "policy_version": ai_editor_contract.POLICY_VERSION,
                "editorial_rules": ai_editor_contract.rules_identity(self.m),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        narration_expected = sum(
            1 for c in clips
            if c.tts_path or (c.audio_mode == "file" and c.audio)
        )
        subtitle_expected = (len(caption_result["cues"]) if caption_result is not None else
                             sum(1 for c in clips if c.text.strip()))
        expected_tracks = {
            "video_segments": len(clips),
            "narration_segments": narration_expected,
            "narration_windows": narration_windows,
            "narration_duration_tolerance_us": 1000,
            "subtitle_segments": subtitle_expected,
            "bgm_required": bool(bgm_path),
            "bgm_segments": 1,
            "subtitle_style_required": subtitle_expected > 0,
            "subtitle_font_size": 8.0,
            "subtitle_bold": True,
            "subtitle_transform_x": subtitle_position["x"],
            "subtitle_transform_y": subtitle_position["y"],
            "subtitle_layout": getattr(project, '_subtitle_layouts', None),
            "subtitle_strip_punctuation": True,
            "native_subtitles_required": caption_result is not None,
            "subtitle_cues": caption_result["cues"] if caption_result is not None else None,
        }
        issues = draft_safety.post_write_validate(
            draft_dir, expected_tracks=expected_tracks)
        if issues:
            return {"status": "DRAFT_INVALID", "draft_path": str(draft_dir), "issues": issues}
        if caption_result is not None:
            (draft_dir / "caption_identity.json").write_text(json.dumps({
                "schema": "chatcut-audio-captions-v1", "identity": caption_result["identity"],
                "cue_count": subtitle_expected, "ui_acceptance": "UNKNOWN",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        draft_safety.sync_root_meta(Path(drafts_root), name, duration_us=self.total_us)
        actual_total_us = project.get_track_duration("Video_BRoll") or self.total_us
        return self._draft_result(clips, bgm_path, name, draft_dir, expected_root, built,
                                  caption_source, caption_result, actual_total_us)

    def _draft_result(self, clips, bgm_path, name, draft_dir, expected_root, built,
                      caption_source, caption_result, actual_total_us, *, source_overrides=None):
        from ..quality.continuity import draft_errors
        errors = draft_errors(draft_dir, clips, source_overrides=source_overrides)
        groups = list({str(c.continuity_group["input"]["members"][0]["index"]): c.continuity_group
                       for c in clips if c.continuity_group}.values())
        if groups:
            (Path(draft_dir) / "continuity_review.json").write_text(json.dumps({
                "schema": "sentence-continuity-readback-v1", "groups": groups,
                "status": "PARAMETERS_VERIFIED" if not errors else "READBACK_FAILED", "issues": errors,
                "visual_acceptance": "independent_output_qc_required"}, ensure_ascii=False, indent=2), encoding="utf-8")
        if errors:
            return {"status": "DRAFT_INVALID", "draft_path": str(draft_dir), "issues": errors,
                    "formal_delivery_allowed": False}
        intelligent = self.intelligent_mode_authorized()
        voice_rec = getattr(self, "_voice_rec", None)
        selected_voice = getattr(self, "_global_voice", self.m.get('voice') or self.DEFAULT_VOICE_KEY)
        try:
            selected_preset = resolve_voice(selected_voice)
            selected_data = selected_preset.to_dict()
            voice_used = {
                "input": self.m.get("voice"),
                "normalized_name": selected_data.get("label"),
                "speaker_id": selected_data.get("sami"),
                "display_name": selected_data.get("label"),
                "key": selected_data.get("key"),
            }
            if any(c.tts_path for c in clips):
                voice_used["backend"] = "sami"
        except (TypeError, ValueError):
            voice_used = {"input": self.m.get("voice"), "speaker_id": str(selected_voice)}
        operator_voice_input = self.m.get("voice")
        if voice_rec:
            voice_selection = {
                "mode": "intelligent_recommended" if intelligent else "recommended",
                "selected": voice_rec[0] if isinstance(voice_rec, list) else voice_rec,
                "alternatives": voice_rec[1:] if isinstance(voice_rec, list) else [],
            }
        elif operator_voice_input is not None and str(operator_voice_input).strip():
            voice_selection = {
                "mode": "explicit",
                "selected": voice_used,
                "alternatives": [],
                "hint": "音色来自运营填写值，并已按官方 tts_speakers.csv 解析；试听与正式 TTS 共用该 speaker_id。",
            }
        else:
            voice_selection = {
                "mode": "default",
                "selected": voice_used,
                "alternatives": [],
                "hint": "普通模式未指定 voice，使用默认音色；如需试听/更换，请先运行 recommend-voice 或 audition，再在 manifest 填 voice。",
            }
        bgm_choice = getattr(self, "_bgm_choice", None)
        audio_guidance = {
            "voice": voice_selection,
            "bgm": (bgm_choice if bgm_choice else {
                "mode": "none",
                "selected": None,
                "hint": "BGM 为空时自动选曲；显式曲目保持用户选择。"
            }),
        }
        return {"status": "SUCCESS", "draft_name": name, "draft_path": str(draft_dir),
                "drafts_root": str(expected_root),
                "drafts_root_source": (getattr(self, 'env', None) or {}).get("drafts_root_source"),
                "total_s": round(actual_total_us / US, 3), "segments": built,
                "delivery_mode": self.delivery_mode,
                "execution_profile": self.profile.name,
                "bgm": Path(bgm_path).name if bgm_path else None,
                "warnings": self.warnings, "pending": self.pending,
                "voice_recommendation": getattr(self, "_voice_rec", None),
                "voice_used": voice_used,
                "bgm_choice": bgm_choice,
                "audio_selection": audio_guidance,
                "caption_source": caption_source,
                "caption_identity": caption_result["identity"] if caption_result else None,
                "subtitle_ui_acceptance": "UNKNOWN" if caption_result else None,
                "visual_evidence": getattr(self, "_visual_evidence_report", None),
                "coverage": self._coverage_report(),
                "draft_open_guidance": [
                    f"在剪映中打开草稿列表，找到“{name}”。",
                    "双击打开；若提示格式转换，确认转换即可。",
                    "若列表未刷新，先退出并重启剪映后再查看。",
                ],
                "storyboard_scores": getattr(self, "_storyboard_scores", [])}

    def _narration_gap_gate(self, clips: list[Clip]) -> Optional[dict]:
        from .. import rulepack
        from ..policy.production_parameters import silence_edges, gap_errors, sentence_edges
        from ..audio.narration_preparation import NarrationError
        rules = rulepack.for_manifest(self.m)
        maximum = (rules.get("voice") or {}).get("acceptance_max_gap_frames")
        if rules.get("category") != "zhipin" or maximum is None:
            return None
        rows = []
        try:
            for position, c in enumerate(clips):
                narration = c.tts_path if c.audio_mode == "tts" else (c.audio if c.audio_mode == "file" else None)
                if not narration:
                    raise ValueError("NARRATION_GAP_AUDIO_MISSING")
                edges = silence_edges(narration, start_s=self._audio_slice_us(c) / US,
                    duration_s=c.duration, ffmpeg=str(self.ffmpeg))
                parent = _parent_id(c)
                sentence = parent if parent >= 0 else (c.raw_index if c.raw_index >= 0 else position)
                rows.append({**edges, "path": narration, "sentence": sentence, "start_s": c.start_us / US,
                    "end_s": c.start_us / US + c.duration})
            if not rows:
                raise ValueError("NARRATION_GAP_AUDIO_MISSING")
            if any(row["all_silent"] for row in sentence_edges(rows)):
                raise NarrationError("NARRATION_ALL_SILENT")
            issues = gap_errors(rows, fps=self._fps(), max_frames=int(maximum))
            failure_status = "NARRATION_GAP_EXCEEDED"
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            failure_status = exc.status if isinstance(exc, NarrationError) else "NARRATION_GAP_UNVERIFIED"
            issues = [{"code": failure_status, "reason": str(exc)}]
        report = {"status": "PASS" if not issues else "UNCERTIFIED", "rows": rows,
            "sentence_rows": sentence_edges(rows),
            "max_gap_frames": maximum, "measurement_version": "contiguous-eof-v2", "issues": issues}
        (self.report_dir / "narration_gap_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if issues:
            return {"status": failure_status, "narration_gap": report, "formal_delivery_allowed": False}
        return None

    def run(self) -> dict:
        gpu_runtime.reset_stats()
        task_dir = getattr(self.logger, "task_dir", None)
        if not isinstance(task_dir, (str, Path)):
            task_dir = self.report_dir
        gpu_runtime.set_call_log(Path(task_dir) / "gpu_calls.jsonl" if task_dir else None)
        result = None
        try:
            result = self._run_build()
            return result
        finally:
            try:
                usage = gpu_runtime.snapshot()
                gpu_runtime.set_call_log(None)
                if isinstance(result, dict):
                    result["gpu_usage"] = usage
                self._event("gpu_usage_summary", **usage)
            except Exception:  # noqa: BLE001
                pass

    def _report_unmet_scene_rules(self) -> None:
        for index, raw in enumerate(getattr(self, "_raw_segments", None) or [], 1):
            rule = raw.get("scene_rule") if isinstance(raw, dict) else None
            if not isinstance(rule, dict) or rule.get("status") not in ("unmet", "partial"):
                continue
            marker = (f"SCENE_RULE_UNMET@S{index:02d}: "
                      f"{rule.get('label') or rule.get('id')} {rule.get('reason') or ''}").strip()
            if marker not in self.preview_uncertified_reasons:
                self.preview_uncertified_reasons.append(marker)
            self._event("scene_rule_unmet_reported", index=index,
                        scene=rule.get("id"), reason=rule.get("reason"))

    def _run_build(self) -> dict:
        self._event("profile_selected", profile=self.profile.__dict__, priority_applied=self.priority_applied)
        if self.m.get("trigger_phrase"):
            self._event("intelligent_mode_triggered",
                        trigger_phrase=self.m.get("trigger_phrase"), mode=self.m.get("mode"))
        env_err = self.self_check()
        if env_err:
            return env_err
        mode_err = self.mode_confirmation_gate()
        if mode_err:
            return mode_err
        context_err = self._context_evidence_gate()
        if context_err:
            return context_err
        self._drafts_root = find_drafts_root(self.editor_root)
        self._clips = clips = self.build_clips()
        length_gate = self._script_segment_length_gate(clips)
        if length_gate:
            return length_gate
        for c in clips:
            if c.visual_missing:
                note = c.visual_missing_note or "缺少可审计画面"
                marker = f"VISUAL_MISSING@{Path(c.video).name}: {note}"
                if marker not in self.preview_uncertified_reasons:
                    self.preview_uncertified_reasons.append(marker)
                self._event("visual_missing_reported", note=note,
                            text=c.text[:48])
        self._report_unmet_scene_rules()
        self.m["delivery_mode"] = self.delivery_mode
        if not clips:
            return {"status": "ERROR", "error": "没有可用分镜（检查 videos/segments）"}

        gate = self.voiceover_gate(clips)
        if gate:
            return gate
        selection_gate = self.audio_selection_gate(clips)
        if selection_gate:
            return selection_gate

        try:
            self._resolved_voice, self._resolved_voice_recommendation = self.decide_voice()
        except ValueError as exc:
            detail = getattr(exc, "voice_detail", None)
            detail = detail if isinstance(detail, dict) else {}
            return {
                "status": "VOICE_SELECTION_REQUIRED",
                "message": str(exc),
                "voice_input": detail.get("voice_input", os.environ.get("JY_OPERATOR_VOICE", "").strip() or str(self.m.get("voice", ""))),
                "voice_candidates": detail.get("candidates", []),
            }

        visual_gate = self.visual_evidence_gate(clips)
        if visual_gate:
            return visual_gate
        duplicate_gate = self._visual_duplicate_gate(clips)
        if duplicate_gate:
            return duplicate_gate

        blocker = self._upload_videos_and_check_capacity(clips)
        if blocker:
            return blocker

        pressure = self._background_pressure("before_processing")
        if pressure:
            return pressure
        self._timed("script_review", self.script_review, clips)
        global_voice = self._resolved_voice
        rec = self._resolved_voice_recommendation
        self._global_voice = global_voice
        self._voice_rec = rec
        self._timed("stability", self.stabilize, clips)
        self._timed("storyboard_scoring", self.score_storyboard, clips)
        pressure = self._background_pressure("after_analysis")
        if pressure:
            return pressure
        self._timed("tts", self.synthesize, clips, global_voice)
        pressure = self._background_pressure("after_tts")
        if pressure:
            return pressure
        from .. import rulepack
        if rulepack.for_manifest(self.m).get("category") == "zhipin":
            overrides = self._normalize_narrations(clips)
            self._paper_audio_overrides = overrides
            for clip in clips:
                if clip.tts_path in overrides:
                    clip.tts_path = overrides[clip.tts_path]
                if clip.audio in overrides:
                    clip.audio = overrides[clip.audio]
            from ..runtime.file_safety import content_identity
            self._paper_audio_signatures = {path: content_identity(path) for clip in clips
                for path in [clip.tts_path if clip.audio_mode == "tts" else clip.audio]
                if path}
        self._timed("audio_video_alignment", self.align_audio_video, clips)
        sync_err = self.validate_audio_video_sync(clips)
        if sync_err:
            return sync_err
        gap_err = self._narration_gap_gate(clips)
        if gap_err:
            return gap_err
        plan_gate = self._invariant_gate(clips, stage="plan_complete")
        if plan_gate:
            return plan_gate
        context_err = self._context_evidence_gate(clips)
        if context_err:
            return context_err
        final_visual_gate = self.final_visual_evidence_gate(clips)
        if final_visual_gate:
            return final_visual_gate
        self._timed("transition_planning", self.plan_transitions, clips)
        bgm_path = self._timed("bgm", self.prepare_bgm)
        if not bgm_path:
            return {
                "status": "BGM_REQUIRED",
                "message": "已确认的背景音乐无法下载或处理，未写入草稿。",
                "task_log_hint": "请检查 BGM 直链/本地路径后重新运行。",
            }
        return self._timed("draft_write", self.write_draft, clips, bgm_path)

    def placed_cuts(self):
        cuts = []
        for clip in self._clips:
            if clip.visual_missing:
                continue
            raw = self._raw_segment_for(clip)
            parts = raw.get("span_parts") or []
            part = parts[clip.span_index] if clip.multi_shot and clip.span_index < len(parts) else raw
            start = to_us(clip.source_start)
            end = start + round(to_us(clip.duration) * clip.video_speed)
            cuts.append({"video": part.get("video") or raw.get("video") or clip.video,
                "scene_source_start": part.get("scene_source_start", part.get("source_start", clip.source_start)),
                "source_start": start / US, "source_end": end / US})
        return cuts
