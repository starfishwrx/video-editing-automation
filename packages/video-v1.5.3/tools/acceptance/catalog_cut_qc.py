"""Independent, current-timeline QC for catalog-derived Jianying drafts.

The verdict is visual QC only.  It is not a receipt for adoption, Windows
acceptance, NAS delivery, or a replacement for the normal delivery gate.
Only referenced media is read; no material catalog or source pool is scanned.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_ORCHESTRATOR = _ROOT / "doubao-jianying-orchestrator"
if str(_ORCHESTRATOR) not in sys.path:
    sys.path.insert(0, str(_ORCHESTRATOR))

from orchestrator.runtime import draft_documents
from orchestrator import rulepack
from orchestrator.vision import vision_client

SCHEMA = "catalog-cut-qc-v2"
MODEL = "qwen3.8-flash"
FPS = 10
RENDER_FPS = 30
PHASES = ("pour", "absorb", "press", "lift", "result")
SENTENCE_PROMPT = """你是独立成片质检员。视频只包含该句在当前剪映时间线实际播放的画面；不要相信选镜理由、猜测未出现的动作或根据口播补全画面。
原文：{text}
商品：{product}
先判断原句性质。主观轻薄、柔软、舒适、一般介绍和普通促销或购买号召允许同商品贴切展示，不要求强造实验，也不要求促销/CTA画面展示价格。具体数量、明确性能和数值比较必须有可看清的对应证据，包装可读标称仅支持对应标称，不得从包装推断功能实验；不能从普通画面推断具体倍数或秒数。一个句子包含多个具体卖点时，至少一个具体卖点有实际证据即可通过，其他卖点必须列出未覆盖，绝不能宣称全部已经证明；具体卖点零支持则 fail。单独只有一个明确数量、性能或数值比较时须有对应证据。吸收/反渗实验完整性另由整组核验，不要求本句重复完整实验。
只返回 JSON：{{"verdict":"pass|fail|uncertain","kind":"experience|cta|display|claim|numeric","observed":"具体可见画面","reason":"判断理由","evidence":"display|readable_label|visible_action|none","supported_selling_points":["有实际证据的具体卖点"],"uncovered_selling_points":["本句没有证据的其他具体卖点"]}}。没有卖点时两个数组可为空。画面不清填 uncertain。"""
SENTENCE_PROMPT_LEGACY = SENTENCE_PROMPT
SENTENCE_PROMPT += "\n卫品吸水口播中的‘几秒吸完’及带秒数的瞬吸按吸收快的定性表达处理；真实画面须看到倒液后吸收，具体秒数没有计时证据须列未覆盖，但不以秒数达标作为验收门槛。"
GROUP_PROMPT = """你是独立成片实验质检员。视频是以下相邻句在当前剪映时间线实际播放的合成画面，剪切、顺序和倍速均按实际稿；画面不是原素材全集。原句：{text}
仅依据视频，确认同一片产品、同一次实验依次看到倒液 pour、液体减少并被吸收 absorb、纸巾接触并按压 press、纸巾离开巾体 lift、抬起后纸巾本身是否沾液 result。已染色画面不能推测之前有倒液，手掌不能代替纸巾，巾体液体不能当成纸巾结果。无法确定属于同一次实验时 same_experiment=false。剪接不必然否定，但必须有可见根据。吸收过程可与倒液重叠；按压必须晚于倒液和吸收，提起和结果必须接续。描述实际事实、遮挡和缺失，无法看到的阶段不要编造。
只返回 JSON：{{"verdict":"complete|incomplete|uncertain","same_experiment":true,"observation":"事实及缺口","tissue_outcome":"clean|stained|uncertain","phases":[{{"kind":"pour|absorb|press|lift|result","start_s":0.0,"end_s":0.1,"observation":"具体可见事实"}}]}}。每阶段时间为视频内秒数，缺失阶段从数组省略。"""
FRAME_PROMPT = """按图中编号观察实际成片在时间顺序抽出的各阶段帧。不要参考口播推断图中没有的动作。每一阶段两张图；请独立核验倒液、液体确实减少、纸巾接触按压、纸巾离开产品、提起纸巾本身是否沾液。不能把手掌当纸巾，不能把巾体液体当纸巾液体。编号与阶段：{mapping}。
只返回 JSON：{{"checks":[{{"kind":"pour|absorb|press|lift|result","visible":true,"observation":"两帧中实际可见内容"}}],"tissue_outcome":"clean|stained|uncertain"}}。看不清、阶段不对或不能确认填 false，五个阶段各返回一次。"""
DENSE_PROMPT = """依次查看五张图片，每张是当前剪映组内某阶段附近的实际连续帧，数字是同一输出视频的帧编号，10帧为1秒。各图依次为倒液、吸收、纸巾按压、提起、提起后的纸巾结果。所给位置只是粗定位提示，不等于动作真实发生；只引用实际看见该阶段的帧号。若不确定、遮挡或动作不在该图，frames 留空。吸收须能观察到液体减少或渗入；纸巾按压须看到纸巾接触巾体，提起须看到纸巾离开巾体，结果须看到提起纸巾本身是否沾液；手掌不能代替纸巾。核对五图是否确属同一轮实验，不能仅据同商品下结论。
只输出JSON：{{"same_experiment":true,"tissue_outcome":"clean|stained|uncertain","checks":[{{"kind":"pour|absorb|press|lift|result","frames":[0,1],"observation":"实际帧里所见"}}]}}。每种kind各一项、编号必须来自该kind图示；没有证据填空数组并说明。帧对应：{mapping}"""
ROLE_PROMPT = """只根据完整上下文，标注每句在卫品吸水/反渗实验叙述中的作用。不要看素材，不判断画面，不自行编造文案。吸收或锁水性能、倒液动作、吸收结果为 absorption；反渗回流或纸巾验证为 rewet；与邻接实验直接相连的铺垫、承接及结果总结为 bridge；其余为 other。单纯介绍吸收芯、吸水因子等材料或结构不是独立实验，可根据上下文判为 bridge 或 other；主观体验和促销购买号召不应强造实验。若跨句表达动作，将有关系的相邻铺垫和完整动作一起保留，不能只选铺垫漏掉实际吸收句。
按原编号逐句返回且不得遗漏：{{"roles":[{{"index":1,"role":"absorption|rewet|bridge|other","reason":"按上下文的理由"}}]}}。原句如下：{sentences}"""
PARTIAL_PROMPT = """只观察这些按时间排列的当前单句实际输出帧，不借用前后句，也不要根据口播猜测。原文：{text}。请只判断是否能从前后画面直接看到倒入的液体在产品表面减少或渗入；蓝色本身的扩散、倒液、手部按压、或静态湿面不能单独冒充吸收变化。逐帧对照，给出先后两个实际帧号。数值倍数无法由此证明，必须单独保留未覆盖。
返回 JSON：{{"verdict":"visible|not_visible|uncertain","before_frame":1,"after_frame":2,"observation":"液体前后实际变化或缺口"}}。看不到或不清楚时 verdict 不得为 visible，frame 可填 null。帧号和时间：{frames}"""
STAGE_PROMPT = """只核验图片中这一阶段：{kind}。画面为当前成片连续编号帧，编号越大时间越晚。阶段定义：pour 是液体实际倒到产品；absorb 是液体明显减少或渗入；press 是纸巾接触巾体并按压；lift 是纸巾从巾体提起；result 是提起后的纸巾本身清楚可见。不能把手掌当纸巾，不能用静止蓝色区域冒充吸收变化。只列真正观察到指定阶段的帧号，不确定就返回空数组。
只返回 JSON：{{"kind":"{kind}","frames":[0,1],"observation":"可见事实或缺口","tissue_outcome":"clean|stained|uncertain"}}。不是 result 时 tissue_outcome 填 uncertain。允许的帧号：{indices}"""


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _file_hash(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ValueError("MISSING_OR_UNSAFE_FILE:" + str(path))
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("JSON_OBJECT_REQUIRED")
    return value


def _read_response(path: Path) -> dict:
    # The shared client validates this exact final JSON even when the provider
    # surrounds it with prose and/or Markdown fences; retain the raw response.
    value = vision_client._final_json(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("JSON_OBJECT_REQUIRED")
    return value


def _write(path: Path, value: dict) -> None:
    from orchestrator.runtime.file_safety import atomic_write_text
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _keep_bytes(path: Path, data: bytes) -> None:
    if not data:
        raise ValueError("EMPTY_FRAME_OR_SHEET")
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("EXISTING_EVIDENCE_BYTES_CHANGED")
        return
    with path.open("xb") as stream:
        stream.write(data)


def _proxy_suffix(video: Path) -> str:
    return {"actual-cut.mp4": "", "actual-cut-30.mp4": "-30", "actual-cut-aligned.mp4": "-aligned"}[video.name]


def _norm(value: str) -> str:
    return re.sub(r"[^\w]", "", value.casefold())


def _interval(segment: dict, field: str) -> tuple[int, int]:
    item = segment.get(field) or {}
    a, duration = item.get("start"), item.get("duration")
    if type(a) is not int or type(duration) is not int or a < 0 or duration <= 0:
        raise ValueError("INVALID_" + field.upper())
    return a, a + duration


def _text(material: dict) -> str:
    value = material.get("content")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return str(value.get("text") or "") if isinstance(value, dict) else str(value or "")


def _default_visual(segment: dict, material: dict, speeds: dict) -> None:
    # Unsupported compositing is rejected: observing uncropped input is not
    # equivalent to observing the actual output in those cases.
    if segment.get("reverse") or segment.get("visible") is False or segment.get("common_keyframes") or segment.get("keyframe_refs"):
        raise ValueError("UNSUPPORTED_VIDEO_ANIMATION_OR_REVERSE")
    clip = segment.get("clip") or {}
    if (float(clip.get("alpha", 1)) != 1 or float(clip.get("rotation", 0)) != 0
            or any((clip.get("flip") or {}).values())
            or any(float((clip.get("scale") or {}).get(k, 1)) != 1 for k in ("x", "y"))
            or any(float((clip.get("transform") or {}).get(k, 0)) != 0 for k in ("x", "y"))):
        raise ValueError("UNSUPPORTED_VIDEO_TRANSFORM")
    crop = material.get("crop") or {}
    full = {"upper_left_x": 0, "upper_left_y": 0, "upper_right_x": 1, "upper_right_y": 0,
            "lower_left_x": 0, "lower_left_y": 1, "lower_right_x": 1, "lower_right_y": 1}
    if any(abs(float(crop.get(k, v)) - v) > 1e-6 for k, v in full.items()):
        raise ValueError("UNSUPPORTED_VIDEO_CROP")
    for ref in segment.get("extra_material_refs") or []:
        if ref not in speeds or speeds[ref].get("curve_speed"):
            raise ValueError("UNSUPPORTED_VIDEO_EFFECT_OR_SPEED_CURVE")


def _load_current(draft: Path, task: dict) -> dict:
    script = task.get("script")
    if not isinstance(script, str) or not _norm(script):
        raise ValueError("TASK_SCRIPT_MISSING")
    timeline = draft_documents.timeline(draft)
    tracks = timeline.get("tracks") or []
    videos = [t for t in tracks if t.get("type") == "video" and t.get("segments")]
    texts = [t for t in tracks if t.get("type") == "text" and t.get("segments")]
    audios = [t for t in tracks if t.get("type") == "audio" and t.get("segments")]
    if len(videos) != 1 or len(texts) != 1 or not audios:
        raise ValueError("UNSUPPORTED_TRACK_LAYOUT")
    if any(t.get("segments") and t.get("type") not in {"video", "text", "audio"} for t in tracks):
        raise ValueError("UNSUPPORTED_OVERLAY_TRACK")
    materials = timeline.get("materials") or {}
    by_type = {key: {str(x.get("id")): x for x in materials.get(key) or [] if isinstance(x, dict)}
               for key in ("videos", "texts", "audios", "speeds")}
    sources = {}
    cuts = []
    for segment in videos[0]["segments"]:
        material = by_type["videos"].get(str(segment.get("material_id")))
        if not material:
            raise ValueError("VIDEO_MATERIAL_MISSING")
        _default_visual(segment, material, by_type["speeds"])
        path = Path(str(material.get("path") or material.get("media_path") or ""))
        if not path.is_file():
            raise ValueError("VIDEO_SOURCE_MISSING:" + str(path))
        p = str(path.resolve())
        if p not in sources:
            sources[p] = _file_hash(path)
        start, end = _interval(segment, "target_timerange")
        source_start, source_end = _interval(segment, "source_timerange")
        cuts.append({"start": start, "end": end, "source_start": source_start,
                     "source_end": source_end, "path": p, "sha256": sources[p]})
    cuts.sort(key=lambda x: (x["start"], x["end"]))
    for left, right in zip(cuts, cuts[1:]):
        if abs(right["start"] - left["end"]) > 50_000:
            raise ValueError("VIDEO_GAP_OR_OVERLAP")
    # Bind every audio track's actual reference as well as the entire timeline.
    for track in audios:
        for segment in track["segments"]:
            material = by_type["audios"].get(str(segment.get("material_id")))
            path = Path(str((material or {}).get("path") or ""))
            _interval(segment, "target_timerange")
            if not material or not path.is_file():
                raise ValueError("AUDIO_SOURCE_MISSING")
            p = str(path.resolve())
            if p not in sources:
                sources[p] = _file_hash(path)
    sentences = []
    for segment in texts[0]["segments"]:
        material = by_type["texts"].get(str(segment.get("material_id")))
        start, end = _interval(segment, "target_timerange")
        text = _text(material or {})
        if not _norm(text):
            raise ValueError("SUBTITLE_TEXT_MISSING")
        sentences.append({"start": start, "end": end, "text": text.replace("\n", "")})
    sentences.sort(key=lambda x: (x["start"], x["end"]))
    if _norm("".join(s["text"] for s in sentences)) != _norm(script):
        raise ValueError("DRAFT_SUBTITLES_DIFFER_FROM_SCRIPT")
    for index, sentence in enumerate(sentences, 1):
        sentence["index"] = index
        if index > 1 and sentence["start"] < sentences[index - 2]["end"]:
            raise ValueError("OVERLAPPING_SUBTITLES")
        sentence["windows"] = _windows(cuts, sentence["start"], sentence["end"])
    return {"draft": str(draft.resolve()), "timeline_sha256": _digest(timeline),
            "script_sha256": _digest(script), "sources": sources,
            "sentences": sentences, "cuts": cuts,
            "track_counts": {str(t.get("name") or t.get("type")): len(t.get("segments") or []) for t in tracks}}


def _windows(cuts: list[dict], start: int, end: int) -> list[dict]:
    windows = []
    cursor = start
    for cut in cuts:
        lo, hi = max(start, cut["start"]), min(end, cut["end"])
        if hi <= lo:
            continue
        if lo - cursor > 50_000:
            raise ValueError("SENTENCE_VIDEO_GAP")
        scale = (cut["source_end"] - cut["source_start"]) / (cut["end"] - cut["start"])
        src_lo = round(cut["source_start"] + (lo - cut["start"]) * scale)
        src_hi = round(cut["source_start"] + (hi - cut["start"]) * scale)
        windows.append({"target_start": lo, "target_end": hi, "source_start": src_lo,
                        "source_end": src_hi, "path": cut["path"], "sha256": cut["sha256"]})
        cursor = hi
    if not windows or end - cursor > 50_000:
        raise ValueError("SENTENCE_VIDEO_MISSING")
    return windows


def _lexical_role(text: str) -> str:
    """Conservative backstop for explicit actions, not a group classifier."""
    if _nominal_product_intro(text):
        return "other"
    if re.search(r"反渗|回渗|回流|纸巾.{0,8}(?:按压|擦拭)", text):
        return "rewet"
    if re.search(r"吸收(?!芯|层|因子|晶体)|吸水(?!芯|层|因子)|吸力|锁水|下渗|渗透|一吸到底|瞬吸|秒吸|能吸|吸完|吸得|吸干|倒液|倒水", text):
        return "absorption"
    return "other"


def _nominal_product_intro(text: str) -> bool:
    # A trademark/series followed by a product type is not an experiment;
    # a separate performance predicate still restores the normal group rule.
    return (bool(re.search(r"(?:瞬吸|秒吸)(?:型|款|系列|的)?(?:卫生巾|卫生裤|姨妈巾|安睡裤)", text))
            and not re.search(r"(?:吸收|吸水)(?:很|的|得|速度|能力|力|快|强)|吸得|一吸到底|倒液|倒水|反渗|回流", text))


def _composition_intro(text: str) -> bool:
    # A separate material/structure introduction is not an experimental
    # bridge. A performance predicate in the same sentence remains eligible.
    named = re.search(r"(?:添加|加入|含有|采用|独创)[^，。；;]{0,20}(?:因子|芯片|晶体|吸收芯|吸水芯)", text)
    performance = re.search(r"(?:吸收|吸水)(?:很|的|得|速度|能力|力|快|强)|吸得|能吸|一吸到底|倒液|倒水|反渗|回流", text)
    return bool(named and not performance)


def _groups(sentences: list[dict], roles: list[dict]) -> list[list[int]]:
    result, current = [], []
    for position, (sentence, model_role) in enumerate([*zip(sentences, roles, strict=True), ({}, {"role": "other"})]):
        role = model_role["role"]
        explicit = _lexical_role(sentence.get("text", ""))
        current_windows = sentence.get("windows") or []
        next_windows = sentences[position + 1].get("windows") or [] if position + 1 < len(sentences) else []
        continued = (bool(current_windows and next_windows)
                     and current_windows[-1]["sha256"] == next_windows[0]["sha256"]
                     and abs(current_windows[-1]["source_end"] - next_windows[0]["source_start"]) <= 2_000)
        if (_nominal_product_intro(sentence.get("text", ""))
                or (_composition_intro(sentence.get("text", "")) and not continued)):
            role = "other"
        # A clear functional statement cannot disappear because the text-only
        # classifier called it an introduction; use it as a minimum coverage.
        if explicit in {"absorption", "rewet"}:
            role = explicit
        if role == "other":
            if any(r in {"absorption", "rewet"} for _, r in current):
                result.append([i for i, _ in current])
            current = []
        else:
            # A new absorption after a rewet passage starts another experiment.
            if role == "absorption" and any(r == "rewet" for _, r in current):
                result.append([i for i, _ in current]); current = []
            current.append((sentence["index"], role))
    return result


def _scope(task: dict, current: dict, indices: list[int], kind: str) -> dict:
    sentences = [current["sentences"][i - 1] for i in indices]
    start, end = sentences[0]["start"], sentences[-1]["end"]
    windows = _windows(current["cuts"], start, end)
    # Content and window coordinates bind reuse; unrelated edits do not erase
    # already reviewed sentences or spend another request.
    return {"schema": SCHEMA, "model": MODEL, "kind": kind,
            "script_sha256": current["script_sha256"], "product": str(task.get("product") or ""),
            "indices": indices, "texts": [s["text"] for s in sentences],
            "start": start, "end": end, "windows": windows}


def _render(scope: dict, output: Path) -> None:
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    ffprobe = os.environ.get("JY_FFPROBE") or shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFMPEG_OR_FFPROBE_MISSING")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.stem + ".partial" + output.suffix)
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    filters = []
    for i, item in enumerate(scope["windows"]):
        source_start = item["source_start"] / 1e6
        source_duration = (item["source_end"] - item["source_start"]) / 1e6
        target_duration = (item["target_end"] - item["target_start"]) / 1e6
        if source_duration <= 0 or target_duration <= 0:
            raise ValueError("INVALID_RENDER_WINDOW")
        seek, shift = _source_seek(item, target_duration / source_duration)
        command += ["-ss", f"{seek:.9f}", "-t", f"{item['source_end']/1e6-seek:.9f}", "-i", item["path"]]
        factor = target_duration / source_duration
        filters.append(f"[{i}:v]setpts=(PTS-STARTPTS)*{factor:.9f}-{shift:.9f}/TB,fps={RENDER_FPS}:start_time=0,"
                       f"trim=duration={target_duration:.9f},setpts=PTS-STARTPTS,"
                       f"scale=540:960:force_original_aspect_ratio=decrease,"
                       f"pad=540:960:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}]")
    links = "".join(f"[v{i}]" for i in range(len(scope["windows"])))
    expected = (scope["end"] - scope["start"]) / 1e6
    for globally_aligned in (False, True):
        graph = ([f.replace(f",fps={RENDER_FPS}:start_time=0,", ",") for f in filters] if globally_aligned else list(filters))
        if globally_aligned:
            graph.extend([f"{links}concat=n={len(scope['windows'])}:v=1:a=0[cat]", f"[cat]fps={RENDER_FPS}[out]"])
        else:
            graph.append(f"{links}concat=n={len(scope['windows'])}:v=1:a=0[out]")
        cmd = command + ["-filter_complex", ";".join(graph), "-map", "[out]", "-an", "-c:v", "libx264",
                         "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temporary)]
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
        if proc.returncode or not temporary.is_file() or not temporary.stat().st_size:
            raise ValueError("CUT_RENDER_FAILED:" + proc.stderr.decode("utf-8", "replace")[-400:])
        probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
                                "default=noprint_wrappers=1:nokey=1", str(temporary)], capture_output=True, timeout=30)
        try:
            actual = float(probe.stdout)
        except ValueError:
            raise ValueError("CUT_DURATION_UNREADABLE") from None
        if not probe.returncode and abs(actual - expected) <= 1 / RENDER_FPS + .001:
            break
    else:
        raise ValueError("CUT_DURATION_MISMATCH")
    if temporary.stat().st_size > 20_000_000:
        raise ValueError("CUT_VIDEO_TOO_LARGE")
    temporary.replace(output)


def _probe_video(video: Path) -> dict:
    ffprobe = os.environ.get("JY_FFPROBE") or shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("FFPROBE_MISSING")
    proc = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames",
                           "-show_entries", "stream=nb_read_frames,duration,avg_frame_rate", "-of", "json", str(video)],
                          capture_output=True, timeout=60)
    try:
        stream = json.loads(proc.stdout)["streams"][0]
        frames = int(stream["nb_read_frames"])
        duration = float(stream["duration"])
        rate_num, rate_den = (int(n) for n in stream["avg_frame_rate"].split("/"))
        rate = rate_num / rate_den
        if proc.returncode or frames <= 0 or not any(abs(rate - fps) < .001 for fps in (FPS, RENDER_FPS)):
            raise ValueError
        return {"frames": frames, "duration": duration, "fps": round(rate)}
    except (ValueError, KeyError, TypeError, ZeroDivisionError, IndexError):
        raise ValueError("CUT_VIDEO_PROBE_FAILED") from None


@lru_cache(maxsize=256)
def _source_timing(path: str, sha256: str) -> tuple[float, float]:
    ffprobe = os.environ.get("JY_FFPROBE") or shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("FFPROBE_MISSING")
    proc = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=duration,avg_frame_rate,r_frame_rate,start_time", "-of", "json", path],
                          capture_output=True, timeout=60)
    try:
        stream = json.loads(proc.stdout)["streams"][0]
        rate = float(Fraction(stream["avg_frame_rate"]))
        nominal = float(Fraction(stream["r_frame_rate"]))
        duration = float(stream["duration"])
        if (proc.returncode or rate <= 0 or nominal <= 0 or duration <= 0 or abs(rate - nominal) / nominal > .001
                or abs(float(stream.get("start_time") or 0)) > .001):
            raise ValueError
        return nominal, duration
    except (ValueError, KeyError, TypeError, ZeroDivisionError, IndexError):
        raise ValueError("SOURCE_FRAME_CLOCK_UNSUPPORTED") from None


def _source_seek(item: dict, factor: float) -> tuple[float, float]:
    rate, duration = _source_timing(item["path"], item["sha256"])
    start, end = item["source_start"] / 1e6, item["source_end"] / 1e6
    if not 0 <= start < end <= duration + .001:
        raise ValueError("SOURCE_WINDOW_OUTSIDE_MEDIA")
    # At an arbitrary split, the preceding source frame remains displayed
    # until the next PTS. Seek to that frame, then shift to the real cut start.
    seek = math.floor(start * rate + 1e-7) / rate
    return seek, (start - seek) * factor


def _validate_render(scope: dict, video: Path) -> dict:
    """Decode every referenced window and ensure neither it nor the cut truncates."""
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFMPEG_MISSING")
    output = _probe_video(video)
    render_fps = output["fps"]
    expected_duration = (scope["end"] - scope["start"]) / 1e6
    if (abs(output["duration"] - expected_duration) > 1 / render_fps + .001
            or abs(output["frames"] - expected_duration * render_fps) > 1.01):
        raise ValueError("CUT_FRAME_COVERAGE_INCOMPLETE")
    counts = []
    cursor = scope["start"]
    for item in scope["windows"]:
        if abs(item["target_start"] - cursor) > 2_000:
            raise ValueError("CUT_WINDOW_GAP_OR_OVERLAP")
        source_duration = (item["source_end"] - item["source_start"]) / 1e6
        target_duration = (item["target_end"] - item["target_start"]) / 1e6
        if source_duration <= 0 or target_duration <= 0:
            raise ValueError("CUT_WINDOW_RANGE_INVALID")
        factor = target_duration / source_duration
        seek, shift = _source_seek(item, factor)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{seek:.9f}",
               "-t", f"{item['source_end']/1e6-seek:.9f}", "-i", item["path"], "-vf",
               f"setpts=(PTS-STARTPTS)*{factor:.9f}-{shift:.9f}/TB,fps={render_fps}:start_time=0,trim=duration={target_duration:.9f}",
               "-an", "-progress", "pipe:1", "-f", "null", "-"]
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        frames = re.findall(rb"(?:^|\n)frame=\s*(\d+)", proc.stdout)
        count = int(frames[-1]) if frames else 0
        if proc.returncode or count <= 0 or abs(count - target_duration * render_fps) > 1.01:
            raise ValueError("CUT_SOURCE_WINDOW_FRAME_COVERAGE_INCOMPLETE")
        counts.append(count)
        cursor = item["target_end"]
    if abs(scope["end"] - cursor) > 2_000:
        raise ValueError("CUT_RENDER_WINDOW_FRAME_COUNT_MISMATCH")
    return {"schema": "catalog-render-validation-v1", "scope_sha256": _digest(scope),
            "video_sha256": _file_hash(video), "output": output, "window_frames": counts}


def _ensure_render(scope: dict, directory: Path, video: Path) -> None:
    proof_path = video.with_suffix(".render.json")
    if proof_path.is_file():
        proof = _read(proof_path)
        if _render_proof_valid(scope, video, proof):
            return
        raise ValueError("CUT_RENDER_VALIDATION_CHANGED")
    if video.is_file():
        # Older unproven proxies sought to the next frame at fractional
        # source offsets. Do not certify those as an aligned reconstruction.
        for item in scope["windows"]:
            factor = (item["target_end"] - item["target_start"]) / (item["source_end"] - item["source_start"])
            if abs(_source_seek(item, factor)[1]) > 1e-6:
                raise ValueError("LEGACY_PROXY_FRACTIONAL_SEEK_UNPROVEN")
    else:
        _render(scope, video)
    _write(proof_path, _validate_render(scope, video))


def _render_proof_valid(scope: dict, video: Path, proof: dict) -> bool:
    try:
        output = _probe_video(video)
        counts = proof["window_frames"]
        if (proof.get("schema") != "catalog-render-validation-v1" or proof.get("scope_sha256") != _digest(scope)
                or proof.get("video_sha256") != _file_hash(video) or proof.get("output") != output
                or not isinstance(counts, list) or len(counts) != len(scope["windows"])
                or any(type(x) is not int or x <= 0 for x in counts)
                or abs(output["duration"] - (scope["end"] - scope["start"]) / 1e6) > 1 / output["fps"] + .001):
            return False
        cursor = scope["start"]
        for item, count in zip(scope["windows"], counts, strict=True):
            if (abs(item["target_start"] - cursor) > 2_000
                    or abs(count - (item["target_end"] - item["target_start"]) / 1e6 * output["fps"]) > 1.01):
                return False
            cursor = item["target_end"]
        return abs(scope["end"] - cursor) <= 2_000
    except (KeyError, TypeError, ValueError, OSError):
        return False


def _settings() -> dict:
    transport = os.environ.get("JY_VISION_TRANSPORT", "").strip().lower()
    model = (os.environ.get("JY_QWEN_MODEL") or os.environ.get("JY_VISION_TEXT_MODEL") or "").strip()
    endpoint = (os.environ.get("JY_QWEN_BASE_URL") or os.environ.get("JY_VISION_TEXT_BASE_URL") or "").strip().rstrip("/")
    key = (os.environ.get("JY_QWEN_API_KEY") or os.environ.get("JY_VISION_TEXT_API_KEY") or "").strip()
    if transport not in {"qwen", "qwen_compatible"} or model != MODEL or not endpoint or not key:
        raise ValueError("QWEN_FLASH_CONFIGURATION_REQUIRED")
    return {"endpoint": endpoint, "key": key, "model": model}


def _body(kind: str, prompt: str, media: bytes) -> dict:
    if kind == "text":
        return {"model": MODEL, "enable_thinking": False, "temperature": 0, "max_tokens": 5000,
                "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}
    if kind == "video":
        content = {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + base64.b64encode(media).decode("ascii")}, "fps": FPS}
    else:
        content = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(media).decode("ascii")}}
    return {"model": MODEL, "enable_thinking": False, "temperature": 0, "max_tokens": 5000,
            "messages": [{"role": "user", "content": [content, {"type": "text", "text": prompt}]}]}


def _multi_body(prompt: str, payloads: list[bytes]) -> dict:
    content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(p).decode("ascii")}}
               for p in payloads]
    content.append({"type": "text", "text": prompt})
    return {"model": MODEL, "enable_thinking": False, "temperature": 0, "max_tokens": 5000,
            "messages": [{"role": "user", "content": content}]}


def _call_multi(directory: Path, name: str, media: list[Path], prompt: str, validator) -> dict:
    cfg = _settings()
    payloads = [p.read_bytes() for p in media]
    request = {"model": MODEL, "endpoint": cfg["endpoint"], "kind": "images", "prompt": prompt,
               "media_files": [p.name for p in media], "media_sha256": [hashlib.sha256(p).hexdigest() for p in payloads]}
    request_path = directory / f"{name}.request.json"
    if request_path.is_file() and _read(request_path) != request:
        raise ValueError("EVIDENCE_REQUEST_CHANGED")
    _write(request_path, request)
    response_path = directory / f"{name}.json"
    result = vision_client.post_chat(cfg["endpoint"] + "/chat/completions", cfg["key"], _multi_body(prompt, payloads),
                                     response_path, timeout=180, max_attempts=2, validator=validator)
    if not result.ok:
        raise ValueError("QWEN_REQUEST_FAILED:" + result.error_code)
    if [_file_hash(p) for p in media] != request["media_sha256"]:
        raise ValueError("SENT_MEDIA_CHANGED")
    return _read_response(response_path)


def _call(directory: Path, name: str, media: Path | None, prompt: str, kind: str, validator, *, json_mode: bool = False) -> dict:
    config = _settings()
    media_bytes = media.read_bytes() if media is not None else b""
    request = {"model": MODEL, "endpoint": config["endpoint"], "kind": kind,
               "prompt": prompt, "media_file": media.name if media else None, "media_sha256": hashlib.sha256(media_bytes).hexdigest()}
    if json_mode:
        request["json_mode"] = True
    request_path, response_path = directory / f"{name}.request.json", directory / f"{name}.json"
    if request_path.is_file() and _read(request_path) != request:
        raise ValueError("EVIDENCE_REQUEST_CHANGED")
    _write(request_path, request)
    body = _body(kind, prompt, media_bytes)
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    result = vision_client.post_chat(config["endpoint"] + "/chat/completions", config["key"], body,
                                     response_path, timeout=180, max_attempts=2, validator=validator)
    if not result.ok:
        raise ValueError("QWEN_REQUEST_FAILED:" + result.error_code)
    if media is not None and _file_hash(media) != request["media_sha256"]:
        raise ValueError("SENT_MEDIA_CHANGED")
    return _read_response(response_path)


def _roles_valid(value: Any, sentences: list[dict]) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("roles"), list):
        return False
    rows = value["roles"]
    return (len(rows) == len(sentences) and all(isinstance(r, dict) for r in rows)
            and [r.get("index") for r in rows] == [s["index"] for s in sentences]
            and all(r.get("role") in {"absorption", "rewet", "bridge", "other"}
                    and isinstance(r.get("reason"), str) and r["reason"].strip() for r in rows))


def _role_prompt(sentences: list[dict]) -> str:
    return ROLE_PROMPT.format(sentences=json.dumps([{"index": s["index"], "text": s["text"]}
                                                    for s in sentences], ensure_ascii=False))


def _plan_directory(cache_root: Path, current: dict) -> Path:
    identity = {"schema": SCHEMA, "model": MODEL, "script_sha256": current["script_sha256"],
                "sentences": [{"index": s["index"], "text": s["text"]} for s in current["sentences"]]}
    return cache_root / ("roles-" + _digest(identity))


def _semantic_plan(cache_root: Path, current: dict) -> dict:
    directory = _plan_directory(cache_root, current)
    directory.mkdir(parents=True, exist_ok=True)
    sentences = current["sentences"]
    result = _call(directory, "roles", None, _role_prompt(sentences), "text",
                   lambda value: _roles_valid(value, sentences))
    if not _roles_valid(result, sentences):
        raise ValueError("INVALID_GROUP_ROLE_RESPONSE")
    return {"roles": result["roles"], "groups": _groups(sentences, result["roles"])}


def _uses_weipin_groups(task: dict) -> bool:
    # Paper still needs visible evidence for performance claims at sentence
    # review. The sanitary-pad pour/press/lift protocol does not fit paper.
    return rulepack.detect_category(task)[0] != "zhipin"


def _sentence_valid(value: Any) -> bool:
    return (isinstance(value, dict) and value.get("verdict") in {"pass", "fail", "uncertain"}
            and value.get("kind") in {"experience", "cta", "display", "claim", "numeric"}
            and value.get("evidence") in {"display", "readable_label", "visible_action", "none"}
            and all(isinstance(value.get(k), str) and value[k].strip() for k in ("observed", "reason"))
            and all(isinstance(value.get(k), list) and all(isinstance(v, str) and v.strip() for v in value[k])
                    for k in ("supported_selling_points", "uncovered_selling_points")))


def _partial_applicable(value: dict, scope: dict) -> bool:
    text = "".join(scope["texts"])
    return (value["verdict"] == "fail" and bool(re.search(r"(?:\d+|[一二三四五六七八九十]+)倍", text))
            and bool(re.search(r"能吸|吸得|吸得进|可吸", text))
            and bool(re.search(r"倒|倾倒", value["observed"])))


def _partial_prompt(scope: dict, frames: list[dict]) -> str:
    return PARTIAL_PROMPT.format(text=" / ".join(scope["texts"]), frames=json.dumps(frames, ensure_ascii=False))


def _partial_valid(value: Any, frames: list[dict]) -> bool:
    if (not isinstance(value, dict) or value.get("verdict") not in {"visible", "not_visible", "uncertain"}
            or not isinstance(value.get("observation"), str) or not value["observation"].strip()):
        return False
    if value["verdict"] == "visible":
        before, after = value.get("before_frame"), value.get("after_frame")
        return type(before) is int and type(after) is int and 1 <= before < after <= len(frames)
    return value.get("before_frame") is None and value.get("after_frame") is None


def _sentence_status(value: dict, scope: dict | None = None, partial: dict | None = None) -> str:
    status = {"pass": "PASS", "fail": "FAIL", "uncertain": "UNCERTIFIED"}[value["verdict"]]
    if status == "PASS" and value["kind"] in {"claim", "numeric"}:
        if value["evidence"] in {"none", "display"} or not value["supported_selling_points"]:
            return "FAIL"
    if scope:
        text = "".join(scope["texts"])
        observation = value["observed"]
        if _partial_applicable(value, scope) and isinstance(partial, dict) and partial.get("verdict") == "visible":
            return "PASS"
        # The hygiene contract treats a spoken number of seconds as a
        # qualitative speed expression, not a stopwatch threshold. Reuse the
        # original observation; do not claim that the stated number was proven.
        if (status == "FAIL" and re.search(r"(?:\d+|[一二三四五六七八九十]+)秒.{0,6}(?:瞬吸|秒吸|吸收)", text)
                and re.search(r"倒|倾倒", observation) and re.search(r"吸收|渗入|渗透", observation)
                and not re.search(r"(?:没有|未见|无法|看不出).{0,8}(?:吸收|渗入|渗透)", observation)):
            return "PASS"
        # An abstract performance label cannot prove a specific named
        # structure when the model itself says the structure is uncovered.
        named = [term for term in ("晶体", "芯片", "因子", "吸收芯", "吸水芯") if term in text]
        uncovered = " ".join(value["uncovered_selling_points"])
        generic = all(re.match(r"^(?:吸收|吸水)(?:性能|效果|能力)", p) for p in value["supported_selling_points"])
        if (status == "PASS" and named and generic and all(t in uncovered for t in named)
                and not re.search(r"吸收(?:速度|很快|快|能力)|吸水(?:速度|很快|快|能力)|一吸到底", text)):
            return "FAIL"
    return status


def _rule_adjustment(value: dict, scope: dict, partial: dict | None = None) -> dict | None:
    raw = _sentence_status(value)
    decided = _sentence_status(value, scope, partial)
    if raw == decided:
        text, reason = "".join(scope["texts"]), value["reason"]
        supported = " ".join(value["supported_selling_points"])
        uncovered = list(value["uncovered_selling_points"])
        for term in ("晶体", "芯片", "因子", "吸收芯", "吸水芯"):
            absent = (term in text and term not in supported
                      and re.search(r"(?:无法|不能|未能|未见|看不到|未明确)[^。；;]{0,24}" + re.escape(term)
                                    + r"|" + re.escape(term) + r"[^。；;]{0,18}(?:无法|不能|未能|未见|看不到|未明确)", reason))
            if absent and not any(term in item for item in uncovered):
                uncovered.append(term + "未获画面证实")
        if uncovered != value["uncovered_selling_points"]:
            return {"contract": "shot-selling-point-value:record-uncovered-claims", "raw_verdict": raw,
                    "uncovered_selling_points": uncovered, "observation": value["observed"]}
        return None
    if decided == "PASS":
        if partial is not None:
            return {"contract": "shot-selling-point-value:one-visible-selling-point", "raw_verdict": raw,
                    "supported": "实际帧可见液体吸收", "uncovered": "具体倍数未证明",
                    "observation": partial["observation"], "before_frame": partial["before_frame"],
                    "after_frame": partial["after_frame"]}
        return {"contract": "weipin-experiments:seconds-as-qualitative-speed", "raw_verdict": raw,
                "supported": "倒液后观察到吸收", "uncovered": "具体秒数未证明",
                "observation": value["observed"]}
    return {"contract": "shot-selling-point-value:specific-claim-not-generic-effect", "raw_verdict": raw,
            "unsupported": value["uncovered_selling_points"], "observation": value["observed"]}


def _group_valid(value: Any, duration: float) -> bool:
    if (not isinstance(value, dict) or value.get("verdict") not in {"complete", "incomplete", "uncertain"}
            or type(value.get("same_experiment")) is not bool
            or value.get("tissue_outcome") not in {"clean", "stained", "uncertain"}
            or not isinstance(value.get("observation"), str) or not value["observation"].strip()
            or not isinstance(value.get("phases"), list)):
        return False
    seen = set()
    for row in value["phases"]:
        if not isinstance(row, dict) or row.get("kind") not in PHASES or row["kind"] in seen:
            return False
        lo, hi = row.get("start_s"), row.get("end_s")
        if (type(lo) not in (int, float) or type(hi) not in (int, float)
                or not math.isfinite(lo) or not math.isfinite(hi) or not 0 <= lo <= hi <= duration + .1
                or not isinstance(row.get("observation"), str) or not row["observation"].strip()):
            return False
        seen.add(row["kind"])
    return True


def _phase_pass(value: dict, texts: list[str]) -> bool:
    phases = {p["kind"]: p for p in value["phases"]}
    if value["verdict"] != "complete" or not value["same_experiment"] or set(phases) != set(PHASES):
        return False
    p, a, c, l, r = (phases[k] for k in PHASES)
    if not (p["start_s"] <= a["start_s"] <= c["start_s"] and p["end_s"] <= c["start_s"]
            and a["end_s"] <= c["start_s"] and c["end_s"] <= l["start_s"]
            and l["end_s"] <= r["start_s"] and a["end_s"] - a["start_s"] >= .3
            and r["end_s"] - r["start_s"] >= .5):
        return False
    outcome = value["tissue_outcome"]
    if outcome == "uncertain":
        return False
    if outcome == "stained" and re.search(r"不反渗|不回渗|不回流|干干?净净|干干?爽爽", "".join(texts)):
        return False
    return True


def _phase_candidate(value: dict) -> bool:
    # Video timestamps are only a coarse locator and may overlap; actual
    # event order and duration are decided from the separate dense frames.
    return (value.get("verdict") == "complete" and value.get("same_experiment") is True
            and {p["kind"] for p in value.get("phases", [])} == set(PHASES))


def _dense_indices(value: dict, count: int) -> dict[str, list[int]]:
    phases = {p["kind"]: p for p in value["phases"]}
    result = {}
    for kind in PHASES:
        phase = phases[kind]
        center = min(count - 1, max(0, round((phase["start_s"] + phase["end_s"]) * FPS / 2)))
        result[kind] = list(range(max(0, center - 7), min(count, center + 8)))
    return result


def _dense_sheets(directory: Path, video: Path, value: dict) -> tuple[list[Path], dict]:
    from PIL import Image, ImageDraw
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFMPEG_MISSING")
    output = _probe_video(video)
    suffix = _proxy_suffix(video)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        tempdir = Path(temp)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
               "-vf", f"fps={FPS}", "-start_number", "0", "-q:v", "2", str(tempdir / "frame-%03d.jpg")]
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        decoded = sorted(tempdir.glob("frame-[0-9][0-9][0-9].jpg"))
        if (proc.returncode or not decoded or abs(len(decoded) - output["duration"] * FPS) > 1.01
                or [p.name for p in decoded] != [f"frame-{i:03d}.jpg" for i in range(len(decoded))]):
            raise ValueError("DENSE_FRAME_EXTRACTION_INCOMPLETE")
        indices = _dense_indices(value, len(decoded))
        chosen = sorted({i for group in indices.values() for i in group})
        for index in chosen:
            _keep_bytes(directory / f"dense{suffix}-frame-{index:03d}.jpg", decoded[index].read_bytes())
    mapping = {"frame_count": len(decoded), "fps": FPS, "phases": {}}
    sheets = []
    for kind in PHASES:
        sheet = Image.new("RGB", (1080, 3300), "white")
        draw = ImageDraw.Draw(sheet)
        rows = []
        for position, index in enumerate(indices[kind]):
            path = directory / f"dense{suffix}-frame-{index:03d}.jpg"
            img = Image.open(path).convert("RGB")
            img.thumbnail((360, 640))
            x, y = (position % 3) * 360, (position // 3) * 660
            sheet.paste(img, (x + (360-img.width)//2, y + 20))
            draw.text((x + 4, y + 3), f"{kind} F{index:03d} {index/FPS:.1f}s", fill="black")
            rows.append({"index": index, "time_s": index / FPS, "file": path.name, "sha256": _file_hash(path)})
        mapping["phases"][kind] = rows
        path = directory / f"dense{suffix}-{kind}.jpg"
        buffer = io.BytesIO()
        sheet.save(buffer, format="JPEG", quality=92)
        _keep_bytes(path, buffer.getvalue())
        sheets.append(path)
    return sheets, mapping


def _dense_valid(value: Any, mapping: dict) -> bool:
    if (not isinstance(value, dict) or type(value.get("same_experiment")) is not bool
            or value.get("tissue_outcome") not in {"clean", "stained", "uncertain"}
            or not isinstance(value.get("checks"), list) or len(value["checks"]) != len(PHASES)):
        return False
    seen = set()
    for row in value["checks"]:
        if not isinstance(row, dict) or row.get("kind") not in PHASES or row["kind"] in seen:
            return False
        seen.add(row["kind"])
        allowed = {r["index"] for r in mapping["phases"][row["kind"]]}
        frames = row.get("frames")
        if (not isinstance(frames, list) or any(type(i) is not int or i not in allowed for i in frames)
                or frames != sorted(set(frames)) or not isinstance(row.get("observation"), str)
                or not row["observation"].strip()):
            return False
    return seen == set(PHASES)


def _stage_prompt(kind: str, mapping: dict) -> str:
    return STAGE_PROMPT.format(kind=kind, indices=json.dumps([r["index"] for r in mapping["phases"][kind]]))


def _stage_valid(value: Any, kind: str, mapping: dict) -> bool:
    if (not isinstance(value, dict) or value.get("kind") != kind
            or value.get("tissue_outcome") not in {"clean", "stained", "uncertain"}
            or not isinstance(value.get("observation"), str) or not value["observation"].strip()):
        return False
    frames = value.get("frames")
    allowed = {r["index"] for r in mapping["phases"][kind]}
    return (isinstance(frames, list) and all(type(i) is int and i in allowed for i in frames)
            and frames == sorted(set(frames)))


def _staged_review(directory: Path, video: Path, mapping: dict, previous: dict) -> tuple[dict, list[str]]:
    suffix = _proxy_suffix(video)
    rows, names = [], []
    for kind in PHASES:
        name = f"stage-{kind}{suffix}"
        sheet = directory / f"dense{suffix}-{kind}.jpg"
        row = _call(directory, name, sheet, _stage_prompt(kind, mapping), "image",
                    lambda v, k=kind: _stage_valid(v, k, mapping), json_mode=True)
        rows.append(row); names.append(name)
    return {"same_experiment": previous["same_experiment"],
            "tissue_outcome": rows[-1]["tissue_outcome"], "checks": rows}, names


def _runs(values: list[int], minimum: int) -> list[list[int]]:
    groups = []
    for value in values:
        if not groups or value != groups[-1][-1] + 1:
            groups.append([value])
        else:
            groups[-1].append(value)
    return [g for g in groups if len(g) >= minimum]


def _dense_pass(value: dict, earlier: dict, texts: list[str]) -> bool:
    checks = {row["kind"]: row["frames"] for row in value["checks"]}
    if (not value["same_experiment"] or value["tissue_outcome"] == "uncertain"
            or earlier.get("tissue_outcome") not in {"uncertain", value["tissue_outcome"]}
            or len(checks["pour"]) < 2 or len(checks["press"]) < 2 or len(checks["lift"]) < 2):
        return False
    if value["tissue_outcome"] == "stained" and re.search(r"不反渗|不回渗|不回流|干干?净净|干干?爽爽", "".join(texts)):
        return False
    # Ten sampled frames per second: three adjacent frames cover 300 ms and
    # five adjacent frames cover 500 ms, including the last frame interval.
    for absorb in _runs(checks["absorb"], 3):
        for result in _runs(checks["result"], 5):
            if any(p <= absorb[0] <= press < lift <= result[0]
                   for p in checks["pour"] for press in checks["press"] for lift in checks["lift"]):
                return True
    return False


def _frame_valid(value: Any) -> bool:
    if not isinstance(value, dict) or value.get("tissue_outcome") not in {"clean", "stained", "uncertain"}:
        return False
    rows = value.get("checks")
    return (isinstance(rows, list) and len(rows) == len(PHASES)
            and {r.get("kind") for r in rows if isinstance(r, dict)} == set(PHASES)
            and all(type(r.get("visible")) is bool and isinstance(r.get("observation"), str)
                    and r["observation"].strip() for r in rows if isinstance(r, dict)))


def _frame_sheet(directory: Path, video: Path, phases: list[dict]) -> tuple[Path, list[dict]]:
    from PIL import Image, ImageDraw
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFMPEG_MISSING")
    items = []
    sheet = Image.new("RGB", (5 * 270, 2 * 510), "white")
    draw = ImageDraw.Draw(sheet)
    by_kind = {p["kind"]: p for p in phases}
    for col, kind in enumerate(PHASES):
        row = by_kind[kind]
        for n, frac in enumerate((.2, .8)):
            t = row["start_s"] + (row["end_s"] - row["start_s"]) * frac
            path = directory / f"frame-{kind}-{n + 1}.jpg"
            with tempfile.TemporaryDirectory(dir=directory) as temp:
                fresh = Path(temp) / "frame.jpg"
                cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.6f}",
                       "-i", str(video), "-frames:v", "1", "-q:v", "2", str(fresh)]
                proc = subprocess.run(cmd, capture_output=True, timeout=60)
                if proc.returncode or not fresh.is_file() or not fresh.stat().st_size:
                    raise ValueError("FRAME_EXTRACTION_FAILED")
                _keep_bytes(path, fresh.read_bytes())
            image = Image.open(path).convert("RGB")
            image.thumbnail((270, 480))
            sheet.paste(image, (col * 270 + (270-image.width)//2, n * 510 + 25))
            draw.text((col * 270 + 3, n * 510 + 3), f"{kind} {n+1} {t:.2f}s", fill="black")
            items.append({"kind": kind, "number": n + 1, "time_s": round(t, 6),
                          "file": path.name, "sha256": _file_hash(path)})
    output = directory / "phase-sheet.jpg"
    buffer = io.BytesIO()
    sheet.save(buffer, format="JPEG", quality=92)
    _keep_bytes(output, buffer.getvalue())
    return output, items


def _short_sheet(directory: Path, video: Path, scope: dict) -> tuple[Path, list[dict]]:
    """Present bounded actual frames for clips rejected by video duration limits."""
    from PIL import Image, ImageDraw
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFMPEG_MISSING")
    count = 12 if scope["kind"] == "sentence" else 20
    suffix = _proxy_suffix(video)
    prefix = f"short-frame{suffix}-"
    cols = 4
    rows = (count + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 360, rows * 660), "white")
    draw = ImageDraw.Draw(sheet)
    items = []
    # Decode this already-rendered cut once at its 10 fps. Retain and label
    # its real frame indices; short clips can repeat a frame in the sheet.
    probe = _probe_video(video)
    expected_count = probe["frames"]
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        tempdir = Path(temp)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video), "-fps_mode", "passthrough",
               "-start_number", "0", "-q:v", "2", str(tempdir / (prefix + "%03d.jpg"))]
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        fresh = sorted(tempdir.glob(prefix + "[0-9][0-9][0-9].jpg"))
        if (proc.returncode or len(fresh) != expected_count
                or [p.name for p in fresh] != [f"{prefix}{i:03d}.jpg" for i in range(expected_count)]):
            raise ValueError("SHORT_FRAME_EXTRACTION_FAILED")
        for frame in fresh:
            _keep_bytes(directory / frame.name, frame.read_bytes())
    raw_frames = sorted(directory.glob(prefix + "[0-9][0-9][0-9].jpg"))
    if len(raw_frames) != expected_count:
        raise ValueError("SHORT_FRAME_EXTRACTION_FAILED")
    for i in range(count):
        frame_index = round(i * (len(raw_frames) - 1) / (count - 1))
        t = frame_index / probe["fps"]
        path = raw_frames[frame_index]
        img = Image.open(path).convert("RGB")
        img.thumbnail((360, 640))
        x, y = (i % cols) * 360, (i // cols) * 660
        sheet.paste(img, (x + (360-img.width)//2, y + 20))
        draw.text((x + 4, y + 3), f"F{i+1:02d} {t:.2f}s", fill="black")
        items.append({"number": i+1, "frame_index": frame_index, "frame_count": len(raw_frames),
                      "time_s": round(t, 6), "file": path.name, "sha256": _file_hash(path)})
    output = directory / f"short-sheet{suffix}.jpg"
    buffer = io.BytesIO()
    sheet.save(buffer, format="JPEG", quality=92)
    _keep_bytes(output, buffer.getvalue())
    return output, items


def _short_prompt(scope: dict, frames: list[dict], *, legacy: bool = False) -> str:
    text = " / ".join(scope["texts"])
    if scope["kind"] == "sentence":
        prompt = (SENTENCE_PROMPT_LEGACY if legacy else SENTENCE_PROMPT).format(text=text, product=scope["product"])
        prompt = prompt.replace("视频只包含该句在当前剪映时间线实际播放的画面", "图片按时间顺序展示该句在当前剪映时间线实际播放画面的抽样帧")
    else:
        prompt = GROUP_PROMPT.format(text=text)
        prompt = prompt.replace("视频是以下相邻句在当前剪映时间线实际播放的合成画面", "图片按时间顺序展示以下相邻句在当前剪映时间线实际播放画面的抽样帧")
        prompt = prompt.replace("仅依据视频", "仅依据这些有秒数标注的实际帧")
    return prompt + "\n图片按从左到右、从上到下排序；帧号与时间：" + json.dumps(frames, ensure_ascii=False)


def _video_or_short(scope: dict, directory: Path, video: Path, prompt: str, validator) -> tuple[dict, str, list[dict]]:
    # A prior successful video request must be replayed even for a short clip.
    suffix = _proxy_suffix(video)
    video_name, short_name = "video-review" + suffix, "short-review" + suffix
    ledger_path = directory / f"{video_name}.call.json"
    ledger = _read(ledger_path) if ledger_path.is_file() else {}
    request_path = directory / f"{video_name}.request.json"
    if request_path.is_file() and scope["kind"] == "sentence":
        prior = _read(request_path).get("prompt")
        legacy = SENTENCE_PROMPT_LEGACY.format(text=" / ".join(scope["texts"]), product=scope["product"])
        if prior in {legacy, prompt}:
            prompt = prior
    previously_invalid = (ledger.get("status") == "failed"
                          and (ledger.get("last_result") or {}).get("error_code") == "INVALID_REQUEST")
    probe = _probe_video(video)
    short = probe["frames"] / probe["fps"] < 1.9
    if previously_invalid and not short:
        raise ValueError("QWEN_REQUEST_FAILED:INVALID_REQUEST")
    if ledger.get("status") == "success" or not (short or previously_invalid):
        try:
            return _call(directory, video_name, video, prompt, "video", validator), video_name, []
        except ValueError as exc:
            if str(exc) != "QWEN_REQUEST_FAILED:INVALID_REQUEST" or not short:
                raise
    sheet, frames = _short_sheet(directory, video, scope)
    short_prompt = _short_prompt(scope, frames)
    short_request = directory / f"{short_name}.request.json"
    if short_request.is_file() and scope["kind"] == "sentence":
        prior = _read(short_request).get("prompt")
        legacy = _short_prompt(scope, frames, legacy=True)
        if prior in {legacy, short_prompt}:
            short_prompt = prior
    result = _call(directory, short_name, sheet, short_prompt, "image", validator)
    return result, short_name, frames


def _attach_partial(scope: dict, directory: Path, video: Path, result: dict) -> dict:
    if not _partial_applicable(result["review"], scope) or result.get("partial_review") is not None:
        return result
    sheet, frames = _short_sheet(directory, video, scope)
    name = "partial-review" + _proxy_suffix(video)
    partial = _call(directory, name, sheet, _partial_prompt(scope, frames), "image",
                    lambda row: _partial_valid(row, frames))
    result["partial_review"], result["partial_frames"] = partial, frames
    result["calls"] = [*result["calls"], name]
    result["status"] = _sentence_status(result["review"], scope, partial)
    adjustment = _rule_adjustment(result["review"], scope, partial)
    if adjustment is not None:
        result["rule_adjustment"] = adjustment
    return result


def _review_locked(scope: dict, cache_root: Path) -> dict:
    key = _digest(scope)
    directory = cache_root / key
    directory.mkdir(parents=True, exist_ok=True)
    result_path = directory / "unit.json"
    video = directory / "actual-cut.mp4"
    reuse_result = result_path.is_file()
    if reuse_result:
        existing = _read(result_path)
        video = directory / existing.get("video_file", "actual-cut.mp4")
        try:
            _ensure_render(scope, directory, video)
        except ValueError:
            if video.name == "actual-cut-aligned.mp4" or not video.is_file():
                raise
            _keep_bytes(directory / ("legacy-" + video.stem + ".unit.json"), result_path.read_bytes())
            video = directory / "actual-cut-aligned.mp4"
            _ensure_render(scope, directory, video)
            reuse_result = False
    else:
        try:
            _ensure_render(scope, directory, video)
        except ValueError:
            # A pre-fix 10fps proxy can omit a real 30fps cut. Preserve it and
            # its request ledger; only an unreviewed unit may use a new proxy.
            if not video.is_file():
                raise
            video = directory / "actual-cut-aligned.mp4"
            _ensure_render(scope, directory, video)
    # A failure and a pass are both terminal for identical content. A caller
    # cannot turn a failed cut into a pass by repeatedly asking the model.
    if reuse_result:
        saved = _read(result_path)
        if scope["kind"] == "sentence" and "review" in saved:
            saved["status"] = _sentence_status(saved["review"], scope, saved.get("partial_review"))
            adjustment = _rule_adjustment(saved["review"], scope, saved.get("partial_review"))
            if adjustment is not None:
                saved["rule_adjustment"] = adjustment
        if saved.get("scope") != scope or not _verify_unit(saved, cache_root):
            raise ValueError("CACHED_UNIT_INVALID")
        needs_dense = (scope["kind"] == "group" and saved.get("status") == "UNCERTIFIED"
                       and _phase_candidate(saved.get("review") or {})
                       and not any(str(n).startswith("dense-review") for n in (saved.get("calls") or [])))
        if not needs_dense:
            if (scope["kind"] == "sentence" and _partial_applicable(saved["review"], scope)
                    and saved.get("partial_review") is None):
                _keep_bytes(directory / "pre-partial.unit.json", result_path.read_bytes())
                saved = _attach_partial(scope, directory, video, saved)
                _write(result_path, saved)
            return saved
    text = " / ".join(scope["texts"])
    duration = (scope["end"] - scope["start"]) / 1e6
    if scope["kind"] == "sentence":
        prompt = SENTENCE_PROMPT.format(text=text, product=scope["product"])
        response, name, short_frames = _video_or_short(scope, directory, video, prompt, _sentence_valid)
        if not _sentence_valid(response):
            raise ValueError("INVALID_SENTENCE_RESPONSE")
        status = _sentence_status(response, scope)
        result = {"scope": scope, "key": key, "status": status, "review": response,
                  "video_sha256": _file_hash(video), "video_file": video.name, "calls": [name], "short_frames": short_frames}
        adjustment = _rule_adjustment(response, scope)
        if adjustment is not None:
            result["rule_adjustment"] = adjustment
        result = _attach_partial(scope, directory, video, result)
    else:
        prompt = GROUP_PROMPT.format(text=text)
        response, name, short_frames = _video_or_short(scope, directory, video, prompt, lambda x: _group_valid(x, duration))
        if not _group_valid(response, duration):
            raise ValueError("INVALID_GROUP_RESPONSE")
        status = "FAIL" if response["verdict"] == "incomplete" else "UNCERTIFIED"
        calls, frames = [name], []
        frame_review, dense_mapping = None, None
        if _phase_candidate(response):
            sheets, dense_mapping = _dense_sheets(directory, video, response)
            dense_prompt = DENSE_PROMPT.format(mapping=json.dumps(dense_mapping, ensure_ascii=False))
            dense_name = "dense-review" + _proxy_suffix(video)
            try:
                frame_review = _call_multi(directory, dense_name, sheets, dense_prompt,
                                           lambda x: _dense_valid(x, dense_mapping))
                calls.append(dense_name)
            except ValueError as exc:
                if str(exc) not in {"QWEN_REQUEST_FAILED:INVALID_JSON", "QWEN_REQUEST_FAILED:SCHEMA_INVALID"}:
                    raise
                # The five-image request exhausted its format budget. Keep its
                # failed ledger, then ask distinct, bounded stage questions.
                ledger = _read(directory / f"{dense_name}.call.json")
                history = ledger.get("history") or []
                if (ledger.get("attempts") != 2 or len(history) != 2
                        or any(h.get("http_status") != 200 or h.get("error_code") not in {"INVALID_JSON", "SCHEMA_INVALID"} for h in history)):
                    raise
                frame_review, names = _staged_review(directory, video, dense_mapping, response)
                calls.extend([dense_name, *names])
            status = "PASS" if _dense_pass(frame_review, response, scope["texts"]) else "UNCERTIFIED"
        result = {"scope": scope, "key": key, "status": status, "review": response,
                  "frame_review": frame_review, "frames": frames, "video_sha256": _file_hash(video), "video_file": video.name,
                  "calls": calls, "short_frames": short_frames, "dense_mapping": dense_mapping}
    _write(result_path, result)
    return result


def _review(scope: dict, cache_root: Path) -> dict:
    # The same record can have two imported versions running concurrently.
    # Lock the whole unit, including rendering, not just the network request.
    from orchestrator.runtime.file_safety import file_lock
    cache_root.mkdir(parents=True, exist_ok=True)
    with file_lock(cache_root / (_digest(scope) + ".unit.lock"), timeout=600):
        return _review_locked(scope, cache_root)


def _verify_call(directory: Path, name: str, *, expected_prompt: str, expected_media: str | None, expected_kind: str) -> dict:
    request = _read(directory / f"{name}.request.json")
    if (request.get("model") != MODEL or request.get("kind") != expected_kind
            or request.get("prompt") != expected_prompt or request.get("media_file") != expected_media):
        raise ValueError("REQUEST_IDENTITY_INVALID")
    media_name = request.get("media_file")
    if expected_kind == "text":
        payload = b""
    else:
        if not isinstance(media_name, str) or Path(media_name).name != media_name:
            raise ValueError("REQUEST_MEDIA_INVALID")
        payload = (directory / media_name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != request.get("media_sha256"):
        raise ValueError("REQUEST_MEDIA_CHANGED")
    body = _body(request["kind"], request["prompt"], payload)
    if request.get("json_mode") is True:
        body["response_format"] = {"type": "json_object"}
    ledger = _read(directory / f"{name}.call.json")
    if (ledger.get("status") != "success" or ledger.get("identity") != vision_client._identity(request["endpoint"] + "/chat/completions", body)
            or not ledger.get("history") or ledger["history"][-1].get("http_status") != 200
            or ledger["history"][-1].get("ok") is not True):
        raise ValueError("REQUEST_RECEIPT_INVALID")
    return _read_response(directory / f"{name}.json")


def _verify_multi(directory: Path, name: str, *, prompt: str, files: list[str]) -> dict:
    request = _read(directory / f"{name}.request.json")
    if (request.get("model") != MODEL or request.get("kind") != "images"
            or request.get("prompt") != prompt or request.get("media_files") != files
            or any(Path(name).name != name for name in files)):
        raise ValueError("REQUEST_IDENTITY_INVALID")
    payloads = [(directory / name).read_bytes() for name in files]
    if [hashlib.sha256(p).hexdigest() for p in payloads] != request.get("media_sha256"):
        raise ValueError("REQUEST_MEDIA_CHANGED")
    ledger = _read(directory / f"{name}.call.json")
    if (ledger.get("status") != "success"
            or ledger.get("identity") != vision_client._identity(request["endpoint"] + "/chat/completions", _multi_body(prompt, payloads))
            or not ledger.get("history") or ledger["history"][-1].get("http_status") != 200
            or ledger["history"][-1].get("ok") is not True):
        raise ValueError("REQUEST_RECEIPT_INVALID")
    return _read_response(directory / f"{name}.json")


def _verify_failed_multi(directory: Path, name: str, *, prompt: str, files: list[str]) -> bool:
    try:
        request = _read(directory / f"{name}.request.json")
        if (request.get("model") != MODEL or request.get("kind") != "images" or request.get("prompt") != prompt
                or request.get("media_files") != files):
            return False
        payloads = [(directory / f).read_bytes() for f in files]
        if [hashlib.sha256(p).hexdigest() for p in payloads] != request.get("media_sha256"):
            return False
        ledger = _read(directory / f"{name}.call.json")
        history = ledger.get("history") or []
        return (ledger.get("identity") == vision_client._identity(request["endpoint"] + "/chat/completions", _multi_body(prompt, payloads))
                and ledger.get("status") == "failed" and ledger.get("attempts") == len(history) == 2
                and all(h.get("http_status") == 200 and h.get("error_code") in {"INVALID_JSON", "SCHEMA_INVALID"} for h in history))
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _dense_mapping_valid(mapping: dict, directory: Path, video: Path, review: dict) -> bool:
    try:
        count = mapping["frame_count"]
        if (type(count) is not int or count <= 0 or mapping.get("fps") != FPS
                or abs(count - _probe_video(video)["duration"] * FPS) > 1.01):
            return False
        indices = _dense_indices(review, count)
        if set(mapping["phases"]) != set(PHASES):
            return False
        for kind in PHASES:
            rows = mapping["phases"][kind]
            if [(r["index"], r["time_s"], r["file"]) for r in rows] != [
                    (i, i / FPS, f"dense{_proxy_suffix(video)}-frame-{i:03d}.jpg") for i in indices[kind]]:
                return False
            if any(_file_hash(directory / r["file"]) != r["sha256"] for r in rows):
                return False
        return True
    except (KeyError, ValueError, TypeError, OSError):
        return False


def _short_frames_valid(frames: Any, directory: Path, video: Path) -> bool:
    try:
        if not isinstance(frames, list) or len(frames) != 12:
            return False
        prefix = f"short-frame{_proxy_suffix(video)}-"
        raw_count = len(list(directory.glob(prefix + "[0-9][0-9][0-9].jpg")))
        probe = _probe_video(video)
        if raw_count != probe["frames"]:
            return False
        indices = [round(i * (raw_count - 1) / 11) for i in range(12)]
        expected = [(i + 1, n, raw_count, round(n / probe["fps"], 6), f"{prefix}{n:03d}.jpg")
                    for i, n in enumerate(indices)]
        if [(r["number"], r["frame_index"], r["frame_count"], r["time_s"], r["file"]) for r in frames] != expected:
            return False
        return all(_file_hash(directory / r["file"]) == r["sha256"] for r in frames)
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _verify_unit(unit: dict, cache_root: Path) -> bool:
    try:
        scope = unit["scope"]
        key = _digest(scope)
        if unit.get("key") != key or scope.get("schema") != SCHEMA or scope.get("model") != MODEL:
            return False
        directory = cache_root / key
        video_name = unit.get("video_file", "actual-cut.mp4")
        if video_name not in {"actual-cut.mp4", "actual-cut-30.mp4", "actual-cut-aligned.mp4"}:
            return False
        video = directory / video_name
        if _file_hash(video) != unit["video_sha256"]:
            return False
        if not _render_proof_valid(scope, video, _read(video.with_suffix(".render.json"))):
            return False
        prompt = (SENTENCE_PROMPT.format(text=" / ".join(scope["texts"]), product=scope["product"])
                  if scope["kind"] == "sentence" else GROUP_PROMPT.format(text=" / ".join(scope["texts"])))
        calls = unit["calls"]
        suffix = _proxy_suffix(video)
        if not calls or calls[0] not in {"video-review" + suffix, "short-review" + suffix}:
            return False
        name = calls[0]
        if name.startswith("short-review"):
            short_frames = unit.get("short_frames")
            count = 12 if scope["kind"] == "sentence" else 20
            prefix = f"short-frame{suffix}-"
            raw_count = len(list(directory.glob(prefix + "[0-9][0-9][0-9].jpg")))
            video_probe = _probe_video(video)
            if raw_count != video_probe["frames"]:
                return False
            indices = [round(i * (raw_count - 1) / (count - 1)) for i in range(count)]
            expected = [(i + 1, index, raw_count, round(index / video_probe["fps"], 6), f"{prefix}{index:03d}.jpg")
                        for i, index in enumerate(indices)]
            if (not isinstance(short_frames, list)
                    or [(r.get("number"), r.get("frame_index"), r.get("frame_count"), r.get("time_s"), r.get("file"))
                        for r in short_frames] != expected):
                return False
            for frame in short_frames:
                if _file_hash(directory / frame["file"]) != frame["sha256"]:
                    return False
            prompt = _short_prompt(scope, short_frames)
            request_prompt = _read(directory / f"{name}.request.json").get("prompt")
            if scope["kind"] == "sentence" and request_prompt == _short_prompt(scope, short_frames, legacy=True):
                prompt = request_prompt
            review = _verify_call(directory, name, expected_prompt=prompt,
                                  expected_media=f"short-sheet{suffix}.jpg", expected_kind="image")
        else:
            request_prompt = _read(directory / f"{name}.request.json").get("prompt")
            if (scope["kind"] == "sentence" and request_prompt == SENTENCE_PROMPT_LEGACY.format(
                    text=" / ".join(scope["texts"]), product=scope["product"])):
                prompt = request_prompt
            review = _verify_call(directory, name, expected_prompt=prompt,
                                  expected_media=video_name, expected_kind="video")
        if review != unit["review"]:
            return False
        if scope["kind"] == "sentence":
            if not _sentence_valid(review):
                return False
            partial = unit.get("partial_review")
            partial_name = "partial-review" + suffix
            if partial is not None:
                frames = unit.get("partial_frames")
                if (not _partial_applicable(review, scope) or unit["calls"] != [name, partial_name]
                        or not _short_frames_valid(frames, directory, video)):
                    return False
                actual = _verify_call(directory, partial_name, expected_prompt=_partial_prompt(scope, frames),
                                      expected_media=f"short-sheet{suffix}.jpg", expected_kind="image")
                if actual != partial or not _partial_valid(actual, frames):
                    return False
            elif unit["calls"] != [name]:
                return False
            adjustment = _rule_adjustment(review, scope, partial)
            return (unit["status"] == _sentence_status(review, scope, partial)
                    and (unit.get("rule_adjustment") == adjustment if adjustment is not None else not unit.get("rule_adjustment")))
        if scope["kind"] != "group" or not _group_valid(review, (scope["end"] - scope["start"]) / 1e6):
            return False
        dense_name = "dense-review" + suffix
        if dense_name in unit["calls"]:
            mapping = unit.get("dense_mapping")
            if (not isinstance(mapping, dict) or not _phase_candidate(review)
                    or not _dense_mapping_valid(mapping, directory, video, review)):
                return False
            prompt = DENSE_PROMPT.format(mapping=json.dumps(mapping, ensure_ascii=False))
            files = [f"dense{suffix}-{kind}.jpg" for kind in PHASES]
            if unit["calls"] == [name, dense_name]:
                dense = _verify_multi(directory, dense_name, prompt=prompt, files=files)
            else:
                stage_names = [f"stage-{kind}{suffix}" for kind in PHASES]
                if (unit["calls"] != [name, dense_name, *stage_names]
                        or not _verify_failed_multi(directory, dense_name, prompt=prompt, files=files)):
                    return False
                checks = []
                for kind, stage_name in zip(PHASES, stage_names, strict=True):
                    row = _verify_call(directory, stage_name, expected_prompt=_stage_prompt(kind, mapping),
                                       expected_media=f"dense{suffix}-{kind}.jpg", expected_kind="image")
                    if not _stage_valid(row, kind, mapping):
                        return False
                    checks.append(row)
                dense = {"same_experiment": review["same_experiment"],
                         "tissue_outcome": checks[-1]["tissue_outcome"], "checks": checks}
            if dense != unit.get("frame_review") or not _dense_valid(dense, mapping):
                return False
            return unit["status"] == ("PASS" if _dense_pass(dense, review, scope["texts"]) else "UNCERTIFIED")
        if _phase_pass(review, scope["texts"]):
            frame_prompt = FRAME_PROMPT.format(mapping=json.dumps(unit["frames"], ensure_ascii=False))
            frame_review = _verify_call(directory, "frame-review", expected_prompt=frame_prompt,
                                         expected_media="phase-sheet.jpg", expected_kind="image")
            if (frame_review != unit["frame_review"] or unit["calls"] != [name, "frame-review"]
                    or not _frame_valid(frame_review)):
                return False
            expected_frames = []
            phase_by_kind = {row["kind"]: row for row in review["phases"]}
            for kind in PHASES:
                phase = phase_by_kind[kind]
                for number, fraction in enumerate((.2, .8), 1):
                    point = phase["start_s"] + (phase["end_s"] - phase["start_s"]) * fraction
                    expected_frames.append((kind, number, round(point, 6), f"frame-{kind}-{number}.jpg"))
            if [(item.get("kind"), item.get("number"), item.get("time_s"), item.get("file"))
                    for item in unit["frames"]] != expected_frames:
                return False
            for item in unit["frames"]:
                if Path(item["file"]).name != item["file"] or _file_hash(directory / item["file"]) != item["sha256"]:
                    return False
            if len(unit["frames"]) != 10:
                return False
            expected = "PASS" if (all(r["visible"] for r in frame_review["checks"])
                                   and frame_review["tissue_outcome"] == review["tissue_outcome"]) else "FAIL"
        else:
            if unit["calls"] != [name]:
                return False
            expected = "FAIL" if review["verdict"] == "incomplete" else "UNCERTIFIED"
        return unit["status"] == expected
    except (KeyError, TypeError, ValueError, OSError):
        return False


def check(draft: Path | str, task: dict, report_dir: Path | str) -> dict:
    """Review actual draft windows with direct Qwen; return a JSON-serializable report.

    Unit results (including fails) are shared across draft versions in the task
    root's catalog_cut_cache. Calls are limited by the shared vision client.
    """
    draft, report_dir = Path(draft), Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    current = _load_current(draft, task)
    _settings()
    cache_root = report_dir.parent.parent / "catalog_cut_cache"
    plan = (_semantic_plan(cache_root, current) if _uses_weipin_groups(task)
            else {"roles": [], "groups": []})
    groups = plan["groups"]
    scopes = [_scope(task, current, [s["index"]], "sentence") for s in current["sentences"]]
    scopes += [_scope(task, current, indices, "group") for indices in groups]
    workers = max(1, min(8, int(os.environ.get("JY_CATALOG_QC_WORKERS", "4"))))
    def run(scope):
        try:
            return _review(scope, cache_root)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"scope": scope, "key": _digest(scope), "status": "UNCERTIFIED", "error": str(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, scopes))
    for result in results:
        if "error" not in result and not _verify_unit(result, cache_root):
            result.update(status="UNCERTIFIED", error="LOCAL_EVIDENCE_VERIFICATION_FAILED")
    # Detect source/timeline changes during the model calls before returning.
    after = _load_current(draft, task)
    if after != current:
        raise ValueError("DRAFT_OR_REFERENCED_SOURCE_CHANGED_DURING_QC")
    sentence_results = [x for x in results if x["scope"]["kind"] == "sentence"]
    group_results = [x for x in results if x["scope"]["kind"] == "group"]
    statuses = [r["status"] for r in results]
    status = "FAIL" if "FAIL" in statuses else "PASS" if statuses and all(s == "PASS" for s in statuses) else "UNCERTIFIED"
    return {"schema": SCHEMA, "status": status, "model": MODEL, "draft": str(draft.resolve()),
            "script_sha256": current["script_sha256"], "timeline_sha256": current["timeline_sha256"],
            "sources": current["sources"], "track_counts": current["track_counts"],
            "sentences": sentence_results, "groups": group_results,
            "group_coverage": groups, "group_roles": plan["roles"], "formal_delivery_authorized": False}


def report_status(report: dict, *, draft: Path | str, task: dict, report_dir: Path | str) -> str:
    """Re-read current draft and all request/media evidence without network calls."""
    try:
        current = _load_current(Path(draft), task)
        if (report.get("schema") != SCHEMA or report.get("model") != MODEL
                or report.get("draft") != str(Path(draft).resolve())
                or report.get("timeline_sha256") != current["timeline_sha256"]
                or report.get("script_sha256") != current["script_sha256"]
                or report.get("sources") != current["sources"]
                or report.get("track_counts") != current["track_counts"]):
            return "UNCERTIFIED"
        cache_root = Path(report_dir).parent.parent / "catalog_cut_cache"
        if _uses_weipin_groups(task):
            plan_result = _verify_call(_plan_directory(cache_root, current), "roles",
                                       expected_prompt=_role_prompt(current["sentences"]),
                                       expected_media=None, expected_kind="text")
            if (not _roles_valid(plan_result, current["sentences"])
                    or report.get("group_roles") != plan_result["roles"]
                    or report.get("group_coverage") != _groups(current["sentences"], plan_result["roles"])):
                return "UNCERTIFIED"
        elif report.get("group_roles") != [] or report.get("group_coverage") != []:
            return "UNCERTIFIED"
        scopes = [_scope(task, current, [s["index"]], "sentence") for s in current["sentences"]]
        group_scopes = [_scope(task, current, x, "group") for x in report["group_coverage"]]
        sentences, groups = report.get("sentences"), report.get("groups")
        if (not isinstance(sentences, list) or not isinstance(groups, list)
                or [r.get("scope") for r in sentences] != scopes
                or [r.get("scope") for r in groups] != group_scopes):
            return "UNCERTIFIED"
        results = sentences + groups
        if not all(_verify_unit(r, cache_root) for r in results):
            return "UNCERTIFIED"
        statuses = [r["status"] for r in results]
        computed = "FAIL" if "FAIL" in statuses else "PASS" if statuses and all(x == "PASS" for x in statuses) else "UNCERTIFIED"
        return computed if report.get("status") == computed else "UNCERTIFIED"
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        return "UNCERTIFIED"
