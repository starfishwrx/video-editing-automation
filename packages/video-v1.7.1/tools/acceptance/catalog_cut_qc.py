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
import time
from bisect import bisect_left, bisect_right
from contextvars import ContextVar
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
from orchestrator.policy import catalog_points, paper_claims, playback, sentence_visuals
from orchestrator.vision import vision_client
from . import catalog_continuity, catalog_native_frames as native

SCHEMA = "catalog-cut-qc-v2"
MODEL = "qwen3.8-flash"
FPS = 10
RENDER_FPS = 30
PHASES = ("pour", "absorb", "press", "lift", "result")
_SENTENCE_REPLY = """只返回 JSON：{{"verdict":"pass|fail|uncertain","kind":"experience|cta|display|claim|numeric","observed":"具体可见画面","reason":"判断理由","evidence":"display|readable_label|visible_action|none","supported_selling_points":["有实际证据的具体卖点"],"uncovered_selling_points":["本句没有证据的其他具体卖点"]}}。没有卖点时两个数组可为空。画面不清填 uncertain。"""
_SENTENCE_TEMPLATE = """你是独立成片质检员。视频只包含该句在当前剪映时间线实际播放的画面；不要相信选镜理由、猜测未出现的动作或根据口播补全画面。
原文：{text}
商品：{product}
先判断原句性质。主观轻薄、柔软、舒适、一般介绍和普通促销或购买号召允许同商品贴切展示，不要求强造实验，也不要求促销/CTA画面展示价格。具体数量、明确性能和数值比较必须有可看清的对应证据，包装可读标称仅支持对应标称，不得从包装推断功能实验；不能从普通画面推断具体倍数或秒数。一个句子包含多个具体卖点时，至少一个具体卖点有实际证据即可通过，其他卖点必须列出未覆盖，绝不能宣称全部已经证明；具体卖点零支持则 fail。单独只有一个明确数量、性能或数值比较时须有对应证据。{group_guidance}
""" + _SENTENCE_REPLY
_MODIFIER_TEMPLATE = (
    "你是独立成片质检员。视频只包含该句在当前剪映时间线实际播放的画面。"
    "原文：{text}。商品：{product}。" + playback.HYGIENE_QUANTITY_GUIDANCE
    + "仅核对实际可见证据，未测数字列入 uncovered_selling_points，不单独因此判 fail 或 uncertain。"
      "实际展示同款囤货量感填 visible_action，支持项只写可见陈列。主卖点没有对应证据判 fail。"
      "吸收实验完整性另由整组核验。\n" + _SENTENCE_REPLY
)
SENTENCE_PROMPT_COMMON = _SENTENCE_TEMPLATE.replace("{group_guidance}", "")
SENTENCE_PROMPT_LEGACY = _SENTENCE_TEMPLATE.replace("{group_guidance}", "吸收/反渗实验完整性另由整组核验，不要求本句重复完整实验。")
SENTENCE_PROMPT = SENTENCE_PROMPT_LEGACY + "\n卫品吸水口播中的‘几秒吸完’及带秒数的瞬吸按吸收快的定性表达处理；真实画面须看到倒液后吸收，具体秒数没有计时证据须列未覆盖，但不以秒数达标作为验收门槛。"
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
    from tools.edit_plan import planned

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
        clock = _source_timing(p, sources[p])
        if planned(task):
            cuts[-1]["source_clock"] = "planned-presentation-times-v1"
        elif clock.frames:
            cuts[-1]["source_clock"] = "presentation-times-v1"
    cuts.sort(key=lambda x: (x["start"], x["end"]))
    for left, right in zip(cuts, cuts[1:]):
        if abs(right["start"] - left["end"]) > 50_000:
            raise ValueError("VIDEO_GAP_OR_OVERLAP")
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
    current = {"draft": str(draft.resolve()), "timeline_sha256": _digest(timeline),
            "script_sha256": _digest(script), "sources": sources,
            "sentences": sentences, "cuts": cuts,
            "track_counts": {str(t.get("name") or t.get("type")): len(t.get("segments") or []) for t in tracks}}
    from . import catalog_continuity
    catalog_continuity.validate_scene_boundaries(task, current)
    return current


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
        if "source_clock" in cut:
            windows[-1]["source_clock"] = cut["source_clock"]
        cursor = hi
    if not windows or end - cursor > 50_000:
        raise ValueError("SENTENCE_VIDEO_MISSING")
    return windows


def _lexical_role(text: str) -> str:
    if _nominal_product_intro(text):
        return "other"
    if re.search(r"反渗|回渗|回流|纸巾.{0,8}(?:按压|擦拭)", text):
        return "rewet"
    if re.search(r"吸收(?!芯|层|因子|晶体)|吸水(?!芯|层|因子)|吸力|锁水|下渗|渗透|一吸到底|瞬吸|秒吸|能吸|吸完|吸得|吸干|倒液|倒水", text):
        return "absorption"
    return "other"


def _nominal_product_intro(text: str) -> bool:
    return (bool(re.search(r"(?:瞬吸|秒吸)(?:型|款|系列|的)?(?:卫生巾|卫生裤|姨妈巾|安睡裤)", text))
            and not re.search(r"(?:吸收|吸水)(?:很|的|得|速度|能力|力|快|强)|吸得|一吸到底|倒液|倒水|反渗|回流", text))


def _composition_intro(text: str) -> bool:
    named = re.search(r"(?:添加|加入|含有|采用|独创)[^，。；;]{0,20}(?:因子|芯片|晶体|吸收芯|吸水芯)", text)
    performance = re.search(r"(?:吸收|吸水)(?:很|的|得|速度|能力|力|快|强)|吸得|能吸|一吸到底|倒液|倒水|反渗|回流", text)
    return bool(named and not performance)


def _ordinary_feature(text: str) -> bool:
    # A semantic role is a proposal. An unrelated structural feature must not
    # acquire a pour/press requirement solely because the model linked them.
    if re.fullmatch(r"(?:独特的?|采用了?|搭载了?|这款|特别的?|专利|立体|中凸|凸起的?|复合|双层|加宽的?)*"
                    r"(?:吸收|吸水)芯体?(?:的?设计|的?结构)?[。！]?", text):
        return True
    if re.search(r"吸|锁水|锁液|渗|回流|液体|倒|水|纸巾|纸面|按压|干爽|清爽|干燥|[粘黏]腻"
                 r"|测试|实验|实测|量[大多]|兜住|不扩散", text):
        return False
    return bool(re.search(r"透气|透光|透氧|超薄|轻薄|薄薄|防侧漏|防漏设计|护围|漏到床上", text))


def _same_cut(sentences: list[dict], position: int) -> bool:
    if not 0 < position < len(sentences):
        return False
    previous, current = sentences[position-1], sentences[position]
    left, right = previous.get("windows"), current.get("windows")
    return bool(left and right and left[-1]["sha256"] == right[0]["sha256"]
                and abs(left[-1]["source_end"] - right[0]["source_start"]) <= 2_000
                and abs(previous.get("end", 0) - current.get("start", 0)) <= 2_000)


def _continues_result(sentences: list[dict], position: int) -> bool:
    current = sentences[position] if 0 < position < len(sentences) else {}
    return bool(_same_cut(sentences, position)
                and re.search(r"清清?爽爽?|干干?爽爽?|不(?:会)?[黏粘]腻", current["text"])
                and not re.search(r"再吸|重新|倒|再来|换一|另一|再测", current["text"]))


def _retention_tail(sentences, position):
    return bool(_same_cut(sentences, position)
                and _lexical_role(sentences[position - 1]["text"]) == "rewet"
                and re.fullmatch(r"量(?:再|这么|那么)?大也(?:能|可以)?(?:兜得住|兜住|锁得住|锁住)[啊呀。！]?",
                                 sentences[position]["text"].strip()))


def _isolated_comfort(sentences, position, current):
    """A sitting sensation outside an experiment does not assert a liquid result."""
    text = sentences[position]["text"].strip("，。！ ")
    if not re.fullmatch(r"(?:就是|即使|就算|哪怕|平时)?(?:长时间|一整天|整天)?"
                        r"(?:久坐|坐着|坐一天|坐一整天|穿着|穿一天)"
                        r"(?:也|都|也都)?不(?:会|容易)?(?:觉得|感到)?"
                        r"(?:闷热|闷|捂)(?:和|又|、|不)?(?:黏腻|粘腻|黏糊|粘糊)?(?:了|的)?", text):
        return False
    if any(role in {"absorption", "rewet"} for _, role in current):
        return False
    for neighbor in sentences[max(0,position-1):position] + sentences[position+1:position+2]:
        cue = neighbor["text"]
        if _ordinary_feature(cue) or _composition_intro(cue):
            continue
        if (_lexical_role(cue) != "other" or re.search(
                r"倒液|测试|实验|吸得|吸的多|吸得多|吸完|吸干|干爽|锁液|纸巾|按压|反渗|回渗|回流|湿区|液体|蓝水|倒入", cue)):
            return False
    return True


def _new_absorption_sequence(sentences, position, current):
    """A separate absorption claim beyond a comfort cutaway needs its own full experiment."""
    if len(current) < 2 or not any(role == "absorption" for _, role in current):
        return False
    previous, cue = sentences[position-1:position+1]
    before = previous.get("windows") or []
    after = cue.get("windows") or []
    if len(before) < 2 or not after or not re.search(r"捂|闷|透气|透光", previous["text"]):
        return False
    if not re.search(r"吸的多|吸得多|吸得快|吸的快|吸收力|吸水力|能吸|再倒", cue["text"]):
        return False
    keys = [w.get("sha256") for w in (before[-2], before[-1], after[0])]
    return all(keys) and len(set(keys)) == 3 and before[-1].get("target_end") == after[0].get("target_start") and (
        before[-1].get("target_end") is not None)


def _groups(sentences: list[dict], roles: list[dict]) -> list[list[int]]:
    result, current = [], []
    for position, (sentence, model_role) in enumerate([*zip(sentences, roles, strict=True), ({}, {"role": "other"})]):
        role = model_role["role"]
        spoken = sentence.get("text", "")
        explicit = _lexical_role(spoken)
        current_windows = sentence.get("windows") or []
        next_windows = sentences[position + 1].get("windows") or [] if position + 1 < len(sentences) else []
        continued = (bool(current_windows and next_windows)
                     and current_windows[-1]["sha256"] == next_windows[0]["sha256"]
                     and abs(current_windows[-1]["source_end"] - next_windows[0]["source_start"]) <= 2_000)
        if (_nominal_product_intro(sentence.get("text", ""))
                or (_composition_intro(sentence.get("text", "")) and not continued)):
            role = "other"
        if explicit in {"absorption", "rewet"}:
            role = explicit
        elif role == "absorption" and re.search(r"量大(?:的姐妹|的女生|那几天|的那几天)", spoken):
            role = "bridge"
        elif role in {"absorption", "rewet"} and (
                _ordinary_feature(spoken) or _isolated_comfort(sentences, position, current)):
            role = "other"
        if (current and current[-1][1] == "rewet"
                and ((role != "other" and re.search(r"干干?爽爽?|不(?:会)?[黏粘]腻", spoken))
                     or _continues_result(sentences, position))
                and not re.search(r"倒|再吸|重新|再来|换一|另一|再测", spoken)):
            role = "rewet"
        if current and current[-1][1] == "rewet" and _retention_tail(sentences, position):
            # The next cue is an outcome of the same pour. Still require the
            # wetted pad to be visible in that cue, separately from the group.
            result.append([i for i, _ in current] + [sentence["index"]])
            current = []
        elif role == "other":
            if any(r in {"absorption", "rewet"} for _, r in current):
                result.append([i for i, _ in current])
            current = []
        else:
            if role == "absorption" and (any(r == "rewet" for _, r in current)
                                         or _new_absorption_sequence(sentences, position, current)):
                result.append([i for i, _ in current]); current = []
            current.append((sentence["index"], role))
    return result


def _contextual_target(task: dict, spoken: str) -> str:
    rules = rulepack.for_manifest(task)
    terms = {term for topic in rules.get("sentence_topics", []) for term in topic.get("text_keywords", [])
             if term in spoken}
    if (terms == {"无感"} and rulepack.is_sheet_pad(task)
            and not re.search(r"裤|腰|腿口|撑开|拉伸|实测|实验|吸收|反渗|倒液|防漏", spoken)):
        # A flat pad has no trouser opening. Explicit targets and approvals
        # are handled separately by _scope, as are performance claims.
        return ""
    if not terms:
        return ""
    guidance = [rule for rule in rulepack.prompt_rules(task) if any(term in rule for term in terms)]
    return ("按前后文区分只提商品款名、人群背景与专门介绍产品特点。只报商品名或泛指人群时可用同款展示。"
            "原话在讲具体特点时，本句须实际呈现有关部位和动作。只采用符合本句意思的规则。\n"
            + "\n".join(guidance))


def _purchase_cue(text: str) -> bool:
    return bool(re.fullmatch(r"(?:还?没试过的|喜欢的|需要的|想要的)?(?:姐妹们?|朋友们?)?(?:都|可以)?"
                             r"(?:闭眼冲|赶紧冲|快入手|赶紧囤|快来囤|下单)(?:货|吧|啦|了|呀|啊)?[！!。]?", text.strip()))


def _promotion_cue(text: str) -> bool:
    if _purchase_cue(text):
        return True
    return bool(re.fullmatch(r"(?:(?:你们?看(?:看)?)?(?:到手|现在)?(?:才|要)?多少钱"
                             r"|(?:赶紧|赶快|快点|快)(?:退掉|退货|退回去))(?:吧|呢|呀|啊)?[。！？!?]?", text.strip()))


def _continuous_tail(windows: list[dict]) -> bool:
    if len(windows) < 2:
        return False
    previous, last = windows[-2:]
    return (bool(last.get("path")) and previous.get("path") == last["path"]
            and previous.get("source_end") is not None and previous["source_end"] == last.get("source_start")
            and previous["target_end"] == last["target_start"])


def _group_prompt(scope: dict) -> str:
    text = " / ".join(scope["texts"])
    if scope.get("tissue_tracking") == "contact-to-release-v1":
        text += ("\n按最后一次接触前后手指夹持点、纸边和底物位置追踪到纸面展开。"
                 "区分贴合时底物透色和离开底物后仍随纸移动的色斑。前者不能单独证明沾染或换纸，后者须记 stained。"
                 "翻手时逐帧看是否确为同张纸及接触面，不能凭白色推定干净。发生换纸、跳接断失、遮挡难辨时不能认定完整。"
                 "反复按压以最终离开为 lift，result 只记录离开后可看清接触面的时间。")
    return GROUP_PROMPT.format(text=text)


def _scope(task: dict, current: dict, indices: list[int], kind: str, roles: Sequence[dict] = ()) -> dict:
    sentences = [current["sentences"][i - 1] for i in indices]
    start, end = sentences[0]["start"], sentences[-1]["end"]
    if kind == "group" and indices[-1] < len(current["sentences"]):
        following = current["sentences"][indices[-1]]
        if following["start"] == end and _purchase_cue(following["text"]):
            continuing = next((cut for cut in current["cuts"] if cut["start"] < end < cut["end"]), None)
            if continuing:
                end = min(continuing["end"], following["end"])
    windows = _windows(current["cuts"], start, end)
    scope = {"schema": SCHEMA, "model": MODEL, "kind": kind,
            "script_sha256": current["script_sha256"], "product": str(task.get("product") or ""),
            "indices": indices, "texts": [s["text"] for s in sentences],
            "start": start, "end": end, "windows": windows}
    category = rulepack.detect_category(task)[0]
    if kind == "group" and category == rulepack.CATEGORY_WEIPIN and _continuous_tail(windows):
        scope["tissue_tracking"] = "contact-to-release-v1"
    if kind == "sentence" and category == rulepack.CATEGORY_WEIPIN and rulepack.is_sheet_pad(task):
        scope["pad_peel_policy"] = "integrated" if rulepack.pad_peel_claim(sentences[0]["text"]) else "unrelated"
    # Preserve existing hygiene receipts. Other categories use distinct sentence evidence.
    if kind == "sentence" and category != rulepack.CATEGORY_WEIPIN:
        scope["category"] = category
    if (kind == "sentence" and roles and "visual_targets" in roles[indices[0] - 1]
            and category == rulepack.CATEGORY_WEIPIN):
        role = roles[indices[0] - 1]
        spoken = sentences[0]["text"]
        scope["visual_targets"] = role["visual_targets"]
        scope["visual_target_protocol"] = "weipin-cut-targets-v2"
        explicit = _lexical_role(spoken)
        points = catalog_points.copy_points(spoken)
        package_action = re.search(r"拆开|撕开|打开|拆包|开袋|取出|抽出", spoken)
        waist = catalog_points.waist_visual_target(spoken, points)
        if waist and not points - {"waist_elasticity", "breathability", "thinness", "soft_surface"}:
            scope["visual_targets"] = [{"claim": spoken, "show": waist}]
            scope["visual_target_protocol"] = "weipin-waist-targets-v1"
        elif scope.get("pad_peel_policy") == "integrated":
            scope["visual_targets"] = [{"claim": spoken, "show": "手从单片封边起剥，包装与离型纸一次揭离并露出巾体。"}]
            scope["visual_target_protocol"] = "weipin-integrated-peel-v1"
        elif points == {"individual_seal"} and (not package_action or scope.get("pad_peel_policy") == "unrelated"):
            scope["visual_targets"] = [{"claim": spoken, "show": "清楚展示单片产品分别装在独立包装内，各小包或封边可辨。"
                                        "包装完好时直接展示即可。"}]
            scope["visual_target_protocol"] = "weipin-sealed-pack-targets-v1"
        elif not scope["visual_targets"] and explicit in {"absorption", "rewet"}:
            show = ("同次实验中液体倒入并发生吸收的对应阶段" if explicit == "absorption"
                    else "同次实验中纸巾接触、提起或显示接触面结果的对应阶段")
            scope["visual_targets"] = [{"claim": spoken, "show": show}]
        elif not scope["visual_targets"] and re.search(r"防尘|防潮", spoken):
            scope["visual_targets"] = [{"claim": spoken, "show": "能辨认单片内包的完整封口和密封边。"
                                        "仅展示包装结构，防尘防潮性能需要独立试验才能实证。"}]
        elif not scope["visual_targets"] and (goal := _contextual_target(task, spoken)):
            scope["visual_targets"] = [{"claim": spoken, "show": goal}]
            scope["neighbor_texts"] = [row["text"] for row in
                                       current["sentences"][max(0, indices[0] - 2):indices[0] + 1]]
        approved = sentence_visuals.approved(task, indices[0], sentences[0]["text"])
        if approved:
            scope["approved_visual"] = approved
            scope["visual_targets"] = [{"claim": approved["text"], "show": approved["show"]}]
            scope["visual_target_protocol"] = "weipin-approved-visual-v1"
            if _rapid_release(scope):
                scope["visual_target_protocol"] = "weipin-approved-release-frames-v3"
        elif (_retention_tail(current["sentences"], indices[0] - 1)
              or (re.search(r"黏腻|粘腻|干爽", spoken)
               and any("纸" in target["show"] and re.search(r"延续|紧接|保持|结果", target["show"])
                       for target in scope["visual_targets"]))
              or (_continues_result(current["sentences"], indices[0] - 1)
                  and _lexical_role(current["sentences"][indices[0] - 2]["text"]) == "rewet"
                  and re.fullmatch(r"(?:一整个晚上|一整晚|整晚|一整天|依然|还是|也|都|很|真|能|保持)*"
                                   r"(?:干干?爽爽?|清清?爽爽?)(?:的|了)?[。！]?", spoken))):
            group = next((g for g in _groups(current["sentences"], roles)
                          if len(g) > 1 and g[-1] == indices[0]), None)
            if group:
                start = current["sentences"][group[0] - 1]["start"]
                scope["result_continuation"] = {"group_indices": group, "sampling": "numbered-actual-frames",
                                                "start_s": (scope["start"] - start) / 1e6,
                                                "end_s": (scope["end"] - start) / 1e6}
                if _retention_tail(current["sentences"], indices[0] - 1):
                    scope["result_continuation"]["retention"] = True
                    scope["visual_targets"] = [{"claim": spoken, "show": "同一片巾体上液体已被吸住，中央湿区和未外溢的边缘清楚可辨。"}]
                scope.update(start=start, windows=_windows(current["cuts"], start, end))
        if package_action and not approved:
            scope["packaging_action_protocol"] = "weipin-packaging-action-v1"
    if (kind == "sentence" and category == rulepack.CATEGORY_WEIPIN and not scope.get("approved_visual")
            and not scope.get("result_continuation") and len(indices) == 1):
        spoken = sentences[0]["text"]
        modifier = catalog_points.quantity_modifier(spoken)
        if modifier:
            scope["quantity_modifier"] = modifier
            if (modifier == "promotion" and not catalog_points.copy_points(spoken)
                    and not scope.get("packaging_action_protocol") and scope.get("pad_peel_policy") != "integrated"
                    and not re.search(r"元|块钱|赠品|送|拆|打开|取出", spoken)):
                scope["visual_targets"] = [{"claim": spoken, "show": "看清同款整箱、多包或组合陈列，单包特写不支持囤货量感。"}]
                scope["visual_target_protocol"] = "weipin-promotion-total-v1"
    if (kind == "sentence" and category == rulepack.CATEGORY_ZHIPIN
            and any(fact.get("unit") in {"抽", "包"}
                    for _, fact in paper_claims.requirements(sentences[0]["text"]))):
        scope["quantity_layout"] = "full-frame-v1"
    return scope


def _cut_filters(item: dict, factor: float, shift: float, fps: int) -> tuple[str, str]:
    timing = f"setpts=(PTS-STARTPTS)*{factor:.9f}-{shift:.9f}/TB"
    sampling = f"fps={fps}:start_time=0"
    if item.get("source_clock"):
        return "settb=AVTB," + timing, sampling + ":round=up"
    return timing, sampling


def _window_trim(scope: dict, item: dict, fps: float) -> str:
    windows = scope.get("windows", [])
    # Some archived, unclocked narration cuts round up more than a frame
    # in total. Use the same cumulative clock as the planned path. Do not
    # mix clocks, pad the source, or change a one-window measurement.
    cumulative = (scope.get("kind") in {"continuity", "group"} and len(windows) > 1
                  and not any(w.get("source_clock") for w in windows)
                  and abs(sum(math.floor((w["target_end"] - w["target_start"]) * fps / 1e6 + .5)
                              for w in windows) - (scope["end"] - scope["start"]) * fps / 1e6) > 1.01)
    if item.get("source_clock") == "planned-presentation-times-v1" or cumulative:
        # Round cumulative cut positions once. Rounding each duration separately
        # can add or drop a frame at every cut in a multi-shot sentence.
        def frame(key):
            return round((item[key] - scope["start"]) * fps / 1e6)
        return f'trim=end_frame={max(1, frame("target_end") - frame("target_start"))}'
    return f'trim=duration={(item["target_end"] - item["target_start"]) / 1e6:.9f}'


_media_deadline = ContextVar("cut_media_deadline", default=None)


def _media_timeout(seconds):
    deadline = _media_deadline.get()
    if deadline is None:
        return seconds
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("QC_MEDIA_TIMEOUT")
    return min(seconds, remaining)


def _render(scope: dict, output: Path) -> None:
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    ffprobe = os.environ.get("JY_FFPROBE") or shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFMPEG_OR_FFPROBE_MISSING")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.stem + ".partial" + output.suffix)
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    filters, continuous = [], []
    for i, item in enumerate(scope["windows"]):
        source_start = item["source_start"] / 1e6
        source_duration = (item["source_end"] - item["source_start"]) / 1e6
        target_duration = (item["target_end"] - item["target_start"]) / 1e6
        if source_duration <= 0 or target_duration <= 0:
            raise ValueError("INVALID_RENDER_WINDOW")
        seek, shift, read_duration = _source_seek(item, target_duration / source_duration)
        command += ["-ss", f"{seek:.9f}", "-t", f"{read_duration:.9f}", "-i", item["path"]]
        factor = target_duration / source_duration
        timing, sampling = _cut_filters(item, factor, shift, RENDER_FPS)
        tail = (f"{_window_trim(scope, item, RENDER_FPS)},setpts=PTS-STARTPTS,"
                f"scale=540:960:force_original_aspect_ratio=decrease,"
                f"pad=540:960:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}]")
        filters.append(f"[{i}:v]{timing},{sampling},{tail}")
        continuous.append(filters[-1] if item.get("source_clock") else f"[{i}:v]{timing},{tail}")
    links = "".join(f"[v{i}]" for i in range(len(scope["windows"])))
    expected = (scope["end"] - scope["start"]) / 1e6
    for globally_aligned in (False, True):
        graph = list(continuous if globally_aligned else filters)
        if globally_aligned:
            graph.extend([f"{links}concat=n={len(scope['windows'])}:v=1:a=0[cat]", f"[cat]fps={RENDER_FPS}[out]"])
        else:
            graph.append(f"{links}concat=n={len(scope['windows'])}:v=1:a=0[out]")
        cmd = command + ["-filter_complex", ";".join(graph), "-map", "[out]", "-an", "-c:v", "libx264",
                         "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temporary)]
        proc = subprocess.run(cmd, capture_output=True, timeout=_media_timeout(180))
        if proc.returncode or not temporary.is_file() or not temporary.stat().st_size:
            raise ValueError("CUT_RENDER_FAILED:" + proc.stderr.decode("utf-8", "replace")[-400:])
        probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
                                "default=noprint_wrappers=1:nokey=1", str(temporary)], capture_output=True, timeout=_media_timeout(30))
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
                          capture_output=True, timeout=_media_timeout(60))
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


@dataclass(frozen=True)
class _SourceClock:
    rate: float
    duration: float
    offset: float = 0
    frames: tuple[int, ...] = ()


@lru_cache(maxsize=256)
def _source_timing(path: str, sha256: str, ffprobe: str | None = None) -> _SourceClock:
    ffprobe = ffprobe or os.environ.get("JY_FFPROBE") or os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("FFPROBE_MISSING")
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries"]
    fields = ("stream=duration,r_frame_rate,time_base,codec_name,nb_frames,start_time:"
              "format=start_time,format_name:packet=pts,duration,flags")
    proc = subprocess.run([*cmd, fields, path], capture_output=True, timeout=_media_timeout(120), check=True)
    try:
        data = json.loads(proc.stdout)
        stream = data["streams"][0]
        nominal = float(Fraction(stream["r_frame_rate"]))
        unit = Fraction(stream["time_base"])
        fmt = data.get("format") or {}
        packets = data.get("packets") or []
        indexed = ("mov" in fmt.get("format_name", "").split(",") and stream.get("codec_name") in {"h264", "hevc"}
                   and len(packets) == int(stream.get("nb_frames") or 0) and packets
                   and all("pts" in row and "D" not in row.get("flags", "") for row in packets))
        if indexed:
            ordered = sorted(packets, key=lambda row: int(row["pts"]))
            points = [int(row["pts"]) for row in ordered]
            last_duration = ordered[-1].get("duration")
        else:
            decoded = subprocess.run([*cmd, "frame=best_effort_timestamp,duration,pkt_duration", path],
                                     capture_output=True, timeout=_media_timeout(180), check=True)
            frames = json.loads(decoded.stdout)["frames"]
            points = [int(row["best_effort_timestamp"]) for row in frames]
            last_duration = frames[-1].get("duration") or frames[-1].get("pkt_duration")
        origin = points[0] * unit
        offset = float(origin) - float(fmt.get("start_time") or 0)
        frames_us = tuple(round((pts - points[0]) * unit * 1_000_000) for pts in points)
        duration = (float(stream["duration"]) if stream.get("duration")
                    else float((points[-1] - points[0] + int(last_duration)) * unit))
        if (unit <= 0 or nominal <= 0 or not math.isfinite(duration) or frames_us[-1] >= duration * 1e6
                or any(a >= b for a, b in zip(frames_us, frames_us[1:])) or offset < -.001):
            raise ValueError
        if (abs(origin) <= .000001 and abs(offset) <= .000001 and
                all(abs(pts - i * 1e6 / nominal) <= 1 for i, pts in enumerate(frames_us))):
            return _SourceClock(nominal, duration)
        return _SourceClock(nominal, duration, max(0., offset), frames_us)
    except (ValueError, KeyError, TypeError, ZeroDivisionError, IndexError):
        raise ValueError("SOURCE_FRAME_CLOCK_UNSUPPORTED") from None


def _source_seek(item: dict, factor: float) -> tuple[float, float, float]:
    clock = _source_timing(item["path"], item["sha256"])
    start, end = item["source_start"] / 1e6, item["source_end"] / 1e6
    if not 0 <= start < end <= clock.duration + .001:
        raise ValueError("SOURCE_WINDOW_OUTSIDE_MEDIA")
    if not clock.frames:
        seek = math.floor(start * clock.rate + 1e-7) / clock.rate
        if item.get("source_clock") == "planned-presentation-times-v1":
            end = min(clock.duration, math.ceil(end * clock.rate) / clock.rate)
        return seek, (start - seek) * factor, end - seek
    frame = clock.frames[bisect_right(clock.frames, item["source_start"]) - 1] / 1e6
    following = bisect_left(clock.frames, item["source_end"])
    read_end = clock.duration
    if following < len(clock.frames):
        read_end = min(read_end, clock.frames[following] / 1e6 + 1 / clock.rate)
    seek = max(0., clock.offset + frame - .000001)
    return seek, (start - frame) * factor, clock.offset + read_end - seek


def _validate_render(scope: dict, video: Path) -> dict:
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
        seek, shift, read_duration = _source_seek(item, factor)
        timing, sampling = _cut_filters(item, factor, shift, render_fps)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{seek:.9f}",
               "-t", f"{read_duration:.9f}", "-i", item["path"], "-vf",
               f"{timing},{sampling},{_window_trim(scope, item, render_fps)}",
               "-an", "-progress", "pipe:1", "-f", "null", "-"]
        proc = subprocess.run(cmd, capture_output=True, timeout=_media_timeout(120))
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


def _ensure_render(scope: dict, directory: Path, video: Path) -> dict:
    proof_path = video.with_suffix(".render.json")
    if proof_path.is_file():
        proof = _read(proof_path)
        if _render_proof_valid(scope, video, proof):
            return proof
        raise ValueError("CUT_RENDER_VALIDATION_CHANGED")
    if video.is_file():
        for item in scope["windows"]:
            factor = (item["target_end"] - item["target_start"]) / (item["source_end"] - item["source_start"])
            if abs(_source_seek(item, factor)[1]) > 1e-6:
                raise ValueError("LEGACY_PROXY_FRACTIONAL_SEEK_UNPROVEN")
    else:
        _render(scope, video)
    proof = _validate_render(scope, video)
    _write(proof_path, proof)
    return proof


def _render_proof_valid(scope: dict, video: Path, proof: dict, *, output: dict | None = None) -> bool:
    try:
        output = output if output is not None else _probe_video(video)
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


def _call_multi(directory: Path, name: str, media: list[Path], prompt: str, validator, *, max_attempts=2) -> dict:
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
                                     response_path, timeout=180, max_attempts=max_attempts, validator=validator)
    if not result.ok:
        raise ValueError("QWEN_REQUEST_FAILED:" + result.error_code)
    if [_file_hash(p) for p in media] != request["media_sha256"]:
        raise ValueError("SENT_MEDIA_CHANGED")
    return _read_response(response_path)


def _call(directory: Path, name: str, media: Path | None, prompt: str, kind: str, validator, *, json_mode: bool = False,
          max_attempts: int = 2) -> dict:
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
                                     response_path, timeout=180, max_attempts=max_attempts, validator=validator)
    if not result.ok:
        raise ValueError("QWEN_REQUEST_FAILED:" + result.error_code)
    if media is not None and _file_hash(media) != request["media_sha256"]:
        raise ValueError("SENT_MEDIA_CHANGED")
    return _read_response(response_path)


def _targets_valid(targets: Any, spoken: str) -> bool:
    if not isinstance(targets, list):
        return False
    clauses = set()
    for target in targets:
        if not isinstance(target, dict) or set(target) != {"claim", "show"}:
            return False
        claim, show = target["claim"], target["show"]
        if (not isinstance(claim, str) or not claim.strip() or claim not in spoken or claim in clauses
                or not isinstance(show, str) or not show.strip()):
            return False
        clauses.add(claim)
    return True


def _roles_valid(value: Any, sentences: list[dict], visual_rules: Sequence[str] = ()) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("roles"), list):
        return False
    rows = value["roles"]
    return (len(rows) == len(sentences) and all(isinstance(r, dict) for r in rows)
            and [r.get("index") for r in rows] == [s["index"] for s in sentences]
            and (not visual_rules or all(_targets_valid(r.get("visual_targets"), s["text"])
                                         for r, s in zip(rows, sentences)))
            and all(r.get("role") in {"absorption", "rewet", "bridge", "other"}
                    and isinstance(r.get("reason"), str) and r["reason"].strip() for r in rows))


def _role_prompt(sentences: list[dict], visual_rules: Sequence[str] = ()) -> str:
    prompt = ROLE_PROMPT.format(sentences=json.dumps([{"index": s["index"], "text": s["text"]}
                                                       for s in sentences], ensure_ascii=False))
    if visual_rules:
        prompt += ("\n按全文语境和以下卫品剪辑规则，在每个 role 内另填 visual_targets 数组。"
                   "每个目标含 claim（该句连续原词）和 show（本句时间内应该看见的部位、动作或结果）。"
                   "明确说薄、透气、摸面层、腿口或防漏结构都有可拍的对象，即使句式是个人体验。"
                   "多项可独立呈现的卖点要分开。可用的替代画面写在同一项 show 中。"
                   "吸水实验按原句分配阶段；相邻句各自只需出现当前阶段。"
                   "品牌名中的款名、泛泛感受、普通衔接或促销写空数组，原句明确说出的数量或动作另列。"
                   "目标只说明应拍什么，不是素材已拍到什么。\n" + "\n".join(visual_rules))
    return prompt


def _plan_directory(cache_root: Path, current: dict, visual_rules: Sequence[str] = ()) -> Path:
    identity = {"schema": SCHEMA, "model": MODEL, "script_sha256": current["script_sha256"],
                "sentences": [{"index": s["index"], "text": s["text"]} for s in current["sentences"]]}
    if visual_rules:
        identity["visual_plan_prompt"] = _role_prompt(current["sentences"], visual_rules)
    return cache_root / ("roles-" + _digest(identity))


def _truncated_roles(directory, prompt):
    path = directory / "roles.call.json"
    if not path.exists():
        return False
    ledger = _read(path)
    if ledger.get("status") != "failed":
        return False
    history = ledger.get("history", [])
    request = _read(directory / "roles.request.json")
    return (ledger.get("attempt_limit") == 2 and ledger.get("attempts") == len(history) == 1
            and history[0].get("http_status") == 200 and history[0].get("error_code") == "OUTPUT_TRUNCATED"
            and request.get("model") == MODEL and request.get("kind") == "text"
            and request.get("prompt") == prompt and request.get("media_file") is None
            and ledger.get("identity") == vision_client._identity(
                request["endpoint"] + "/chat/completions", _body("text", prompt, b"")))


def _role_answer(directory, sentences, rules, *, verify=False):
    prompt = _role_prompt(sentences, rules)
    def valid(value):
        return _roles_valid(value, sentences, rules)
    if not _truncated_roles(directory, prompt):
        if verify:
            return _verify_call(directory, "roles", expected_prompt=prompt, expected_media=None, expected_kind="text")
        try:
            return _call(directory, "roles", None, prompt, "text", valid)
        except ValueError as exc:
            if str(exc) != "QWEN_REQUEST_FAILED:OUTPUT_TRUNCATED" or not _truncated_roles(directory, prompt):
                raise
    # Only spend the unused second attempt. Never splice a truncated response.
    prompt += ("\n上次输出超长。按原顺序一次给出完整 JSON，所有句号和目标都要保留。"
               "reason 限一句短语，show 只写对应部位与动作，不复述原文或规则。")
    if verify:
        answer = _verify_call(directory, "roles-compact", expected_prompt=prompt, expected_media=None, expected_kind="text")
    else:
        answer = _call(directory, "roles-compact", None, prompt, "text", valid, json_mode=True, max_attempts=1)
    receipt = _read(directory / "roles-compact.call.json")
    if not (receipt.get("attempt_limit") == receipt.get("attempts") == len(receipt.get("history", [])) == 1):
        raise ValueError("INVALID_COMPACT_ROLE_RECEIPT")
    return answer


def _semantic_plan(cache_root: Path, current: dict, visual_rules: Sequence[str] = ()) -> dict:
    directory = _plan_directory(cache_root, current, visual_rules)
    directory.mkdir(parents=True, exist_ok=True)
    sentences = current["sentences"]
    result = _role_answer(directory, sentences, visual_rules)
    if not _roles_valid(result, sentences, visual_rules):
        raise ValueError("INVALID_GROUP_ROLE_RESPONSE")
    return {"roles": result["roles"], "groups": _groups(sentences, result["roles"])}


def _uses_weipin_groups(task: dict) -> bool:
    return rulepack.detect_category(task)[0] == rulepack.CATEGORY_WEIPIN


def _verified_roles(cache_root: Path, current: dict, task: dict, report: dict) -> list[dict]:
    if not _uses_weipin_groups(task):
        if report.get("group_roles") != [] or report.get("group_coverage") != []:
            raise ValueError("UNEXPECTED_GROUP_PLAN")
        return []
    rules = rulepack.weipin_match_rules(task)
    plan = _role_answer(_plan_directory(cache_root, current, rules), current["sentences"], rules, verify=True)
    if (not _roles_valid(plan, current["sentences"], rules) or report.get("group_roles") != plan["roles"]
            or report.get("group_coverage") != _groups(current["sentences"], plan["roles"])):
        raise ValueError("GROUP_OR_VISUAL_PLAN_CHANGED")
    return plan["roles"]


def _inconsistent_sentence(value: Any, scope: dict | None = None) -> bool:
    # Readable quantities do not override a separate framing failure.
    if isinstance(value, dict) and (scope or {}).get("quantity_layout") and value.get("layout") != "full_frame":
        return False
    return (isinstance(value, dict) and value.get("verdict") == "fail"
            and value.get("kind") in {"numeric", "claim"}
            and value.get("evidence") in {"readable_label", "visible_action"}
            and isinstance(value.get("supported_selling_points"), list) and bool(value["supported_selling_points"])
            and value.get("uncovered_selling_points") == [])


def _sentence_valid(value: Any, scope: dict | None = None, *, allow_inconsistent: bool = False) -> bool:
    targets = (scope or {}).get("visual_targets")
    focus = (scope or {}).get("result_continuation")
    if focus and isinstance(value, dict) and value.get("verdict") == "pass":
        times = [value.get(k) for k in ("press_s", "lift_s", "target_result_s")]
        if (not all(type(t) in (int, float) and math.isfinite(t) for t in times)
                or not 0 <= times[0] < times[1] < times[2] <= focus["end_s"]
                or times[2] < focus["start_s"] or value.get("same_tissue") is not True):
            return False
        if focus.get("retention") and (value.get("same_pad") is not True
                or value.get("retained") is not True or value.get("kind") != "claim"
                or value.get("evidence") != "visible_action" or not value.get("supported_selling_points")):
            return False
    if targets:
        matched = value.get("matched_visual_targets") if isinstance(value, dict) else None
        if (not isinstance(matched, list) or any(type(x) is not int or not 1 <= x <= len(targets) for x in matched)
                or len(matched) != len(set(matched))):
            return False
    return (isinstance(value, dict) and value.get("verdict") in {"pass", "fail", "uncertain"}
            and value.get("kind") in {"experience", "cta", "display", "claim", "numeric"}
            and value.get("evidence") in {"display", "readable_label", "visible_action", "none"}
            and all(isinstance(value.get(k), str) and value[k].strip() for k in ("observed", "reason"))
            and all(isinstance(value.get(k), list) and all(isinstance(v, str) and v.strip() for v in value[k])
                    for k in ("supported_selling_points", "uncovered_selling_points"))
            and (allow_inconsistent or not _inconsistent_sentence(value, scope)))


def _partial_applicable(value: dict, scope: dict) -> bool:
    text = "".join(scope["texts"])
    return (scope.get("category", rulepack.CATEGORY_WEIPIN) == rulepack.CATEGORY_WEIPIN
            and value["verdict"] == "fail" and bool(re.search(r"(?:\d+|[一二三四五六七八九十]+)倍", text))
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


def _named_style_display(value, scope):
    """A recommendation naming a style must point at that style, not infer its performance."""
    text = "".join(scope["texts"]).strip(" ，。！？!?")
    name = re.fullmatch(r"(?:都|大家|姐妹们)?(?:赶紧|快)?(?:去)?(?:试试|看看|入手)"
                        r"(?:(?P<brand>[\u4e00-\u9fffA-Za-z0-9°]{2,12}?)(?:家)?的?)?"
                        r"超薄(?P<product>萌睡裤|安睡裤)", text)
    seen = value["observed"]
    return bool(name and value["kind"] == "cta" and name["product"] == scope.get("product")
                and name["product"] in seen and "超薄" in seen and "包装" in seen
                and (not name["brand"] or name["brand"] in seen)
                and re.search(r"手指|指向|指着|指点", seen)
                and re.search(r"产品名称|品名|款名|超薄字样", seen)
                and re.search(r"商品名|产品名|款名", scope["visual_targets"][0]["show"])
                and not value["supported_selling_points"] and not value["uncovered_selling_points"])


def _pant_stock_total(text):
    return re.fullmatch(r"(?:这个价(?:格)?|现在|下单)?(?:就能|就|能)?到手\s*[1-9]\d+\s*条(?:萌睡裤|安睡裤)?", text)


def _promo_display(value: dict, scope: dict) -> bool:
    """A matched stock shot is evidence of merchandising, never of measured quantities."""
    if (value.get("verdict") != "pass" or value.get("kind") not in {"cta", "experience"}
            or value.get("evidence") != "display" or not value.get("matched_visual_targets")
            or scope.get("approved_visual") or scope.get("packaging_action_protocol")
            or scope.get("category", "weipin") != "weipin"
            or scope.get("visual_target_protocol") not in {"weipin-cut-targets-v2", "weipin-promotion-total-v1"}
            or len(scope.get("visual_targets", [])) != 1 or scope.get("pad_peel_policy") == "integrated"):
        return False
    text = "".join(scope["texts"]).strip(" ，。！")
    seen = value["observed"]
    if (_lexical_role(text) != "other"
            or re.search(r"检测|检验|认证|实验|实测|功效|成分|防漏|抑菌|荧光|拉伸|回弹|对比|拆开|开箱|取出", text)
            or re.search(r"错品|错款|不同款|非同款|其他品牌|相矛盾", value["reason"])
            or ("棉柔巾" in seen and "棉柔巾" not in scope.get("product", ""))
            or re.search(r"错品|错款|不同款|非同款|其他品牌|矛盾|不符|不匹配|并非|没有|未见|无法|看不清|未能|仅有|只有|仅展示|未展示|未看到|看不到|未出现(?:整箱|多包|一包|单包)|(?:未|没|不|无)(?:能|可)?(?:装满|摆满|堆满|多包|整箱|确认|显示|体现)|空箱", seen)):
        return False
    if _named_style_display(value, scope):
        return True
    if catalog_points.copy_points(text):
        return False
    show = scope["visual_targets"][0]["show"]
    if not value["supported_selling_points"] and not value["uncovered_selling_points"]:
        brand_offer = re.fullmatch(r"(?:不然)?(?:没有理由不|赶紧|快来|大家都来)?薅(?:这个|这款)?"
                                   r"(?P<brand>[\u4e00-\u9fffA-Za-z0-9°]{2,12}?)"
                                   + re.escape(scope.get("product") or "") + r"的?大?羊毛[呀啊吧]?", text)
        if (value["kind"] == "cta" and scope.get("product") in {"萌睡裤", "安睡裤", "卫生巾"}
                and brand_offer
                and not re.search(r"必须|指定|数清|读数|标价|规格|逐包", show)):
            return bool(brand_offer["brand"] in seen and scope["product"] in seen
                    and re.search(r"手.{0,5}(?:提起|拿起|举起|托起)", seen)
                    and "展示" in seen and "包装" in seen)
        if (value["kind"] == "experience" and re.fullmatch(
                r"(?:真的)?不想再?(?:经历)?(?:半夜|晚上|临时)(?:出门|出去)?买(?:安睡裤|萌睡裤|卫生巾)(?:的尴尬)?了?", text)
                and "手持" in show and "或" in show and "入画" in show
                and not re.search(r"必须|指定|同时|并且", show)):
            return bool(re.search(r"手[^。]{0,20}(?:包|裤|卫生巾)[^。]{0,8}(?:放入|放进|装入|拿进|拿入|摆入)", seen)
                        and re.search(r"安睡裤|萌睡裤|卫生巾", seen))
        if (value["kind"] == "cta" and _pant_stock_total(text)
                and scope.get("product") in {"萌睡裤", "安睡裤"} and scope["product"] in seen
                and re.search(r"整箱|多包|一叠", show)
                and not re.search(r"规格|数出|逐[个包条]|标价|读数|明确|数字", show)):
            return ("整箱" in seen and "多包" in seen and not re.search(r"单包|只剩|空的", seen))
    stock = bool(re.search(
        r"整箱|多包|大量.{0,10}(?:产品|包装|商品|巾)|(?:箱|袋).{0,6}(?:装满|摆满|堆满)"
        r"|(?:装满|堆满)[^，。；]{0,12}(?:产品|包装|商品|卫生巾)[^，。；]{0,6}(?:箱|袋)"
        r"|(?:多排|成排).{0,8}(?:产品|包装|商品|卫生巾)", seen))
    if value["kind"] == "cta" and not value["uncovered_selling_points"]:
        activity = re.fullmatch(r"(?:这款|这个)?(?P<brand>[\u4e00-\u9fffA-Za-z0-9°]{2,12}?)"
                                r"(?P<product>萌睡裤|卫生巾)(?:的羊毛|这波活动可以看看)", text)
        if (activity and activity["brand"] in seen and activity["product"] in seen
                and not value["supported_selling_points"]
                and (stock or re.search(r"(?:手捧|捧着)一排.{0,8}[2-9]包", seen))
                and re.search(r"囤货|整箱|多包|一叠", scope["visual_targets"][0]["show"])
                and not re.search(r"仅|只有|单包|空箱|无法|未见|并非|没有", seen)):
            return True
    if value["kind"] == "cta" and catalog_points.quantity_modifier(text) == "promotion":
        # Exclude per-pack specifications, combinations, separate claims and demonstrations.
        if not re.fullmatch(r"(?:只要两位数|现在|到手|就能|下单|拍一发|囤货|拿下|足足|整整|合计|总共|共计|一共|整箱|有|共|就有)*"
                            r"(?:\d{2,}|[一二两三四五六七八九十百千万]+)(?:多|余)?片(?:卫生巾|护垫)?", text):
            return False
        return stock and not re.search(r"(?:仅|只|单独).{0,6}(?:一包|单包)", seen)
    if value["uncovered_selling_points"]:
        return False
    show = scope["visual_targets"][0]["show"]
    if (stock and re.search(r"整箱|多包|一叠|装满|堆叠|囤货", show)
            and not re.search(r"拆开|开箱|取出|测量|读数|数出|逐[包片个]|价格标签|规格", show)
            and not re.search(r"\d|[一二两三四五六七八九十百千万]+[包片条盒件元块倍]",
                              re.sub(r"\d+°[\u4e00-\u9fff]+", "", text))
            and all(re.fullmatch(r"(?:[\u4e00-\u9fffA-Za-z0-9°]{2,12})?(?:萌睡裤|安睡裤|卫生巾|护垫)", p)
                    and p in text and p in seen for p in value["supported_selling_points"])):
        if value["kind"] == "experience":
            return bool(re.fullmatch(r"(?:真的)?(?:是)?(?:我的)?平价好物[啊呀]?", text))
        if (not value["supported_selling_points"] and not re.search(r"必须|指定|标价|价签|逐个|数量精确", show)
                and re.fullmatch(r"(?:(?:姐妹们?|大家)?(?:快来|来|赶紧|快)?(?:get|入手|拿下)同款"
                                 r"|(?:这|这个|这个活动)价(?:格)?就(?:能)?(?:到手|拿下))[吧啊呀啦]?", text, re.I)):
            return True
        if re.fullmatch(r"(?:做活动时|活动期间|大促时)(?:闭眼|赶紧|放心)?囤(?:货|起来)?(?:就对了|吧)?", text):
            return True
        if re.fullmatch(r"(?:现在|这周|就|可以|都|一定要|赶紧|快|刷到|你|放心|所以|我|提前|让|来|看看|真的)*"
                        r"(?:囤(?:货|起来|了)?(?:(?:[\u4e00-\u9fffA-Za-z0-9°]{2,12})?(?:萌睡裤|安睡裤|卫生巾|护垫))?|捡漏|"
                        r"薅到(?:了|这种)?(?:[\u4e00-\u9fffA-Za-z0-9°]{2,12}的)?(?:大羊毛|大促福利)|大促|啥价|多少钱|"
                        r"(?:卖的也)?(?:比很多杂牌还)?便宜|价优)(?:吧|呀|啊|呢|真的太爽了)?", text):
            return True
    if value["kind"] != "cta" or value["supported_selling_points"]:
        return False
    if re.fullmatch(r"(?:平时|平常|日常)单包(?:同规格的)?(?:卫生巾|护垫|产品)?(?:就要|要|得)?(?:卖到|卖)?十几块(?:钱)?", text):
        return bool(re.search(r"一包|单包", seen))
    return stock and bool(re.fullmatch(r"(?:现在)?花小钱(?:直接)?(?:抱走|带走|拿下)一整套", text))


def _sentence_status(value: dict, scope: dict | None = None, partial: dict | None = None) -> str:
    status = {"pass": "PASS", "fail": "FAIL", "uncertain": "UNCERTIFIED"}[value["verdict"]]
    if (status == "PASS" and scope and scope.get("pad_peel_policy") == "unrelated"
            and not scope.get("approved_visual") and "医护级别认证" in "".join(scope["texts"])
            and (value.get("evidence") != "readable_label" or not re.search(r"医护级(?:别)?(?:认证|标识|证书|标志)", value["observed"])
                 or re.search(r"未见|没有|无法|看不清|并非", value["observed"]))):
        return "FAIL"
    if scope and scope.get("quantity_layout"):
        layout = value.get("layout")
        if layout == "split":
            return "FAIL"
        if layout != "full_frame":
            return "FAIL" if status == "FAIL" else "UNCERTIFIED"
    visible_result = False
    if scope and scope.get("visual_targets"):
        if not _sentence_valid(value, scope):
            return "UNCERTIFIED"
        if status == "PASS" and value["matched_visual_targets"]:
            goals = [scope["visual_targets"][index - 1]["show"] for index in value["matched_visual_targets"]]
            either_opening = (r"腰(?:围|口|头|部)?\s*(?:[/／]|或[者是]?)\s*腿(?:口|部)"
                              r"|腿(?:口|部)\s*(?:[/／]|或[者是]?)\s*腰(?:围|口|头|部)?")
            if (re.search(either_opening, value["observed"])
                    and all(("腿" in goal or "腰" in goal) and not re.search(either_opening, goal) for goal in goals)):
                return "UNCERTIFIED"
        spoken = "".join(scope["texts"])
        purchase = (value["kind"] == "cta" and _promotion_cue(spoken)
                    and any("展示" in target["show"] or "陈列" in target["show"] for target in scope["visual_targets"]))
        if status == "PASS" and value["matched_visual_targets"] and value["supported_selling_points"]:
            observation = value["observed"]
            visible_result = (_lexical_role(spoken) == "rewet" and re.search(r"纸巾|纸面|卫生纸|接触面", observation)
                              and any("纸" in goal and re.search(r"干|结果|无染色", goal) for goal in goals)
                              and re.search(r"提起后|已提起|举起|悬空|手持|拿起|展开", observation)
                              and re.search(r"干净|干燥|干爽|洁白|白色|无染色", observation)
                              and not re.search(r"(?:未|没|看不到|看不清|无法)[^。；]{0,8}(?:提起|提离|结果|接触面|纸面)"
                                                r"|纸(?:巾|面)[^。]{0,5}(?:沾有|出现|留下)(?:蓝|色|液)", observation))
        introduction = ("neighbor_texts" in scope and value["kind"] == "display"
                        and scope.get("product") and scope["product"] in spoken
                        and all(target["claim"] == spoken for target in scope["visual_targets"])
                        and re.search(r"这(?:款|个)|准备了|爱上|给.{0,5}买", spoken)
                        and not re.search(r"(?:设计|面层|摸|实验|能力|防漏|不勒|磨腿|不闷)", spoken))
        incidental = ((purchase or introduction)
                      and not value["supported_selling_points"] and not value["uncovered_selling_points"])
        if (not value["matched_visual_targets"] or value["evidence"] == "none"
                or value["evidence"] == "display" and not (incidental or visible_result or _promo_display(value, scope))):
            if status == "PASS":
                return "FAIL"
            if (scope.get("approved_visual")
                    or not any(_lexical_role(target["show"]) == "absorption" for target in scope["visual_targets"])):
                return status
        if (scope.get("approved_visual") and status == "PASS" and not value["supported_selling_points"]
                and value["uncovered_selling_points"]):
            return status
    if status == "PASS" and value["kind"] in {"claim", "numeric"}:
        if (value["evidence"] == "none" or value["evidence"] == "display" and not visible_result
                or not value["supported_selling_points"]):
            return "FAIL"
    if scope:
        text = "".join(scope["texts"])
        observation = value["observed"]
        if _partial_applicable(value, scope) and isinstance(partial, dict) and partial.get("verdict") == "visible":
            return "PASS"
        if (status == "FAIL" and re.search(r"(?:\d+|[一二三四五六七八九十]+)秒.{0,6}(?:瞬吸|秒吸|吸收)", text)
                and re.search(r"倒|倾倒", observation) and re.search(r"吸收|渗入|渗透", observation)
                and not re.search(r"(?:没有|未见|无法|看不出).{0,8}(?:吸收|渗入|渗透)", observation)):
            return "PASS"
        named = [term for term in ("晶体", "芯片", "因子", "吸收芯", "吸水芯") if term in text]
        uncovered = " ".join(value["uncovered_selling_points"])
        generic = all(re.match(r"^(?:吸收|吸水)(?:性能|效果|能力)", p) for p in value["supported_selling_points"])
        if (status == "PASS" and named and generic and all(t in uncovered for t in named)
                and not (scope.get("quantity_modifier") == "absorption" and value["evidence"] == "visible_action"
                         and value["supported_selling_points"])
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
        if (_pant_stock_total(text.strip(" ，。！")) and value.get("evidence") == "display"
                and decided == "PASS" and _promo_display(value, scope)):
            for amount in re.findall(r"\d+\s*条", text):
                if not any(amount in item for item in uncovered):
                    uncovered.append(amount + "未由陈列直接证实")
        if scope.get("visual_target_protocol") == "weipin-promotion-total-v1":
            for amount in re.findall(r"[0-9一二两三四五六七八九十百千万]+(?:多|余)?片", text):
                if not any(amount in item for item in uncovered):
                    uncovered.append(amount + "未由陈列直接证实")
        if (scope.get("approved_visual") or {}).get("mode") == "display":
            for amount in re.findall(r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百]+)(?:斤|倍|秒)", text):
                if not any(amount in item for item in uncovered):
                    uncovered.append(amount + "未获实测证实")
        if (scope.get("visual_targets") and re.search(r"防尘|防潮", text)
                and not re.search(r"测试|试验|实验", value["observed"])):
            for effect in re.findall(r"防尘|防潮", text):
                if not any(effect in item for item in uncovered):
                    uncovered.append(effect + "效果未获实测证实")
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
    if decided in {"UNCERTIFIED", "FAIL"} and scope.get("visual_targets"):
        return {"contract": "weipin-cut-targets", "raw_verdict": raw, "targets": scope["visual_targets"],
                "observation": value["observed"]}
    if decided == "PASS":
        if scope.get("approved_visual"):
            return {"contract": "approved-visual", "raw_verdict": raw,
                    "observation": value["observed"], "uncovered": value["uncovered_selling_points"]}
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


def _overlap_stage_prompt(kind: str, mapping: dict) -> str:
    return (_stage_prompt(kind, mapping) +
            "\n这是相位帧号冲突后的独立复看。lift 仅列纸巾正在从接触位置移动并离开巾体的帧；"
            "纸巾已经离开后静止展示的帧只属于 result，不能同时当作 lift。press 只列纸巾"
            "确实接触并按压巾体的帧；遮挡、动作不清或无法辨别时留空，不要为凑数量猜测。")


def _overlap_stage_review(directory: Path, video: Path, mapping: dict, previous: dict) -> tuple[dict, list[str]]:
    suffix = _proxy_suffix(video)
    rows, names = [], []
    for kind in PHASES:
        name = f"overlap-stage-{kind}{suffix}"
        sheet = directory / f"dense{suffix}-{kind}.jpg"
        row = _call(directory, name, sheet, _overlap_stage_prompt(kind, mapping), "image",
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


def _dense_pass_legacy(value: dict, earlier: dict, texts: list[str]) -> bool:
    checks = {row["kind"]: row["frames"] for row in value["checks"]}
    if (not value["same_experiment"] or value["tissue_outcome"] == "uncertain"
            or earlier.get("tissue_outcome") not in {"uncertain", value["tissue_outcome"]}
            or len(checks["pour"]) < 2 or len(checks["press"]) < 2 or len(checks["lift"]) < 2):
        return False
    if value["tissue_outcome"] == "stained" and re.search(r"不反渗|不回渗|不回流|干干?净净|干干?爽爽", "".join(texts)):
        return False
    for absorb in _runs(checks["absorb"], 3):
        for result in _runs(checks["result"], 5):
            if any(p <= absorb[0] <= press < lift <= result[0]
                   for p in checks["pour"] for press in checks["press"] for lift in checks["lift"]):
                return True
    return False


def _dense_pass(value: dict, earlier: dict, texts: list[str], mapping: dict | None = None) -> bool:
    if not _dense_pass_legacy(value, earlier, texts):
        return False
    checks = {row["kind"]: row["frames"] for row in value["checks"]}
    # Duplicate pictures cannot establish duration or a change of action. The
    # same index in overlapping sheets is one sample, not a duplicate picture.
    if mapping and mapping.get("phases"):
        samples = {row["index"]: row["sha256"] for rows in mapping["phases"].values()
                   for row in rows if "sha256" in row}
        used = {i for indices in checks.values() for i in indices}
        if samples and len({samples[i] for i in used}) != len(used):
            return False
    result_indices = set(checks["result"])
    for absorb in _runs(checks["absorb"], 3):
        for n in range(len(absorb) - 2):
            absorbed = absorb[n:n + 3]
            if len([p for p in checks["pour"] if p <= absorbed[0]]) < 2:
                continue
            for result in _runs(checks["result"], 5):
                lifts = [f for f in checks["lift"] if f < result[0] and f not in result_indices]
                for i in range(len(lifts) - 1):
                    first_lift, second_lift = lifts[i:i + 2]
                    presses = [f for f in checks["press"] if absorbed[-1] < f < second_lift
                               and f not in result_indices]
                    if (second_lift not in checks["press"]
                            and len(presses) >= 2 and any(p < first_lift for p in presses)
                            and first_lift < second_lift < result[0]):
                        return True
    return False


def _dense_overlap_conflict(value: dict, earlier: dict, texts: list[str]) -> bool:
    checks = {row["kind"]: set(row["frames"]) for row in value["checks"]}
    return (not _dense_pass(value, earlier, texts)
            and bool(checks["press"] & checks["lift"] or checks["lift"] & checks["result"]))


def _attach_overlap_review(scope: dict, directory: Path, video: Path, result: dict) -> dict:
    initial = result["frame_review"]
    if not _dense_overlap_conflict(initial, result["review"], scope["texts"]):
        return result
    revised, names = _overlap_stage_review(directory, video, result["dense_mapping"], initial)
    result["initial_frame_review"] = initial
    result["frame_review"] = revised
    result["calls"] = [*result["calls"], *names]
    result["status"] = "PASS" if _dense_pass(revised, result["review"], scope["texts"], result["dense_mapping"]) else "UNCERTIFIED"
    return result


def _frame_valid(value: Any) -> bool:
    if not isinstance(value, dict) or value.get("tissue_outcome") not in {"clean", "stained", "uncertain"}:
        return False
    rows = value.get("checks")
    return (isinstance(rows, list) and len(rows) == len(PHASES)
            and {r.get("kind") for r in rows if isinstance(r, dict)} == set(PHASES)
            and all(type(r.get("visible")) is bool and isinstance(r.get("observation"), str)
                    and r["observation"].strip() for r in rows if isinstance(r, dict)))


def _paper_count_sequence(scope: dict) -> bool:
    if scope.get("category") != "zhipin" or scope.get("kind") != "sentence":
        return False
    return bool(re.search(r"(?:1\s+2\s+3|[一1][提包箱件卷]?[、，,\s]*[二两2][提包箱件卷]?[、，,\s]*[三3])",
                          " ".join(scope.get("texts", [])))) and len(scope.get("windows", [])) >= 3


def _rapid_release(scope: dict) -> bool:
    if scope.get("kind") == "continuity":
        return any(catalog_points.requires_waist_release({"mode": "display", "show": member.get("approved_visual")})
                   for member in scope["members"])
    return catalog_points.requires_waist_release(scope.get("approved_visual"))


def _sheet_count(scope: dict) -> int:
    if _rapid_release(scope):
        return 32 if scope["kind"] == "continuity" else 24
    if scope.get("result_continuation"):
        return 24
    return 12 if scope["kind"] == "sentence" else 20


def _short_sheet(directory: Path, video: Path, scope: dict) -> tuple[Path, list[dict]]:
    from PIL import Image, ImageDraw
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFMPEG_MISSING")
    count = _sheet_count(scope)
    suffix = _proxy_suffix(video)
    prefix = f"short-frame{suffix}-"
    cols = 4
    rows = (count + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 360, rows * 660), "white")
    draw = ImageDraw.Draw(sheet)
    items = []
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
        focus = scope.get("result_continuation")
        marker = (" TARGET" if t >= focus["start_s"] else " PRIOR") if focus else ""
        draw.text((x + 4, y + 3), f"F{i+1:02d} {t:.2f}s{marker}", fill="black")
        items.append({"number": i+1, "frame_index": frame_index, "frame_count": len(raw_frames),
                      "time_s": round(t, 6), "file": path.name, "sha256": _file_hash(path)})
    output = directory / f"short-sheet{suffix}.jpg"
    buffer = io.BytesIO()
    sheet.save(buffer, format="JPEG", quality=92)
    _keep_bytes(output, buffer.getvalue())
    return output, items


def _sentence_prompt(scope: dict, *, legacy: bool = False) -> str:
    if focus := scope.get("result_continuation"):
        if focus.get("retention"):
            return ("画面按时间顺序展示一次倒液实验。先核对倒液、液体渗入、纸巾按压及提起是否同一片产品，"
                    "再看目标句内移开纸巾后巾体的状态。不要把蓝色巾体看成展示的纸巾或外包装。"
                    "仅在目标句内能清楚辨认同一巾体中央的液体吸收区域、周边边缘和未外溢结果时判 pass。"
                    "只见白纸、包装、静置干巾、换样品、无法判断是否外溢或只有前句可见，不能通过。"
                    "不能用一次展示证明具体容量，记录实证局限。目标句：" + scope["texts"][0]
                    + "，时段：" + json.dumps(focus, ensure_ascii=False)
                    + '。返回 JSON {"verdict":"pass|fail|uncertain","kind":"claim","observed":"目标时段实际所见",'
                      '"reason":"同一片的依据和实证限制","evidence":"visible_action|none",'
                      '"same_tissue":true,"same_pad":true,"retained":true,"press_s":0.0,"lift_s":0.0,'
                      '"target_result_s":0.0,"supported_selling_points":[],"uncovered_selling_points":[],'
                      '"matched_visual_targets":[]}。布尔值按实际情况填写，无证据填 false。确认结果时列出实际支持项，'
                      "matched_visual_targets 填 [1]，否则留空。")
        return ("按成片播放顺序看这一段同一实验。前文仅用于辨认是否为受压后提起的同一张纸。"
                "请独立判断：在最后指定的目标句时段，还能清楚看见该纸的干净接触面或可辨认的测试结果吗？"
                "本句若延续清楚的结果即可承接，不需要重做按压。只有前句看得见、换包装、"
                "另取白纸、纸面染色或来历不清均不能按干爽结果通过。不要把隔纸按压写成裸手触碰。"
                "实拍只支持观察到的纸面状态，穿着体感并未实测。"
                + "\n目标句：" + " / ".join(scope["texts"]) + "\n目标句在本视频内相对秒数："
                + json.dumps(focus, ensure_ascii=False) + "\n原先拟定的画面目标："
                + json.dumps(scope["visual_targets"], ensure_ascii=False)
                + '\n返回 JSON：{"verdict":"pass|fail|uncertain","kind":"experience","observed":"目标句内可见的对象与状态",'
                  '"reason":"解释与前文物体和实际动作的关联","evidence":"visible_action|display|none",'
                  '"supported_selling_points":[],"uncovered_selling_points":[],"matched_visual_targets":[],'
                  '"same_tissue":true,"press_s":0.0,"lift_s":0.0,"target_result_s":0.0}。'
                  "时间均填真实观察秒数，提起时间必须早于目标句中引用的结果；看不清填 null。"
                  "matched_visual_targets 填在目标句内实际呈现的目标序号（从1开始），支持项只列真实出现的纸面或巾体状态。")
    if scope.get("approved_visual"):
        approval = scope["approved_visual"]
        release_note = ("画面符合已确认的动作时，未实测的体重或倍数写入未覆盖项，不影响动作的通过结论。"
                        if _rapid_release(scope) else "")
        return ("你是独立成片质检员。视频只包含该句在当前剪映时间线实际播放的画面。"
                "这句有已确认的画面要求，判定对象是该要求中的部位和动作。逐一核对完整动作和部位，"
                "例如区分撑开与松手后回弹。看清给 pass 和 matched_visual_targets=[1]，"
                "有缺失给 fail，无法辨认给 uncertain，后两者填 []。不要从产品或文案猜测。"
                "支持项只写实际可见的动作或标示，原句中缺少实测的数值写入未覆盖项。"
                "目测弹性只能支持展示弹性。" + release_note + "\n商品：" + scope["product"] + "\n原句：" + approval["text"]
                + "\n要验的画面：" + approval["show"]
                + '\n输出JSON：{"verdict":"pass|fail|uncertain","kind":"claim","observed":"实拍动作次序和部位",'
                  '"reason":"与要求逐项对照","evidence":"visible_action|readable_label|display|none",'
                  '"supported_selling_points":[],"matched_visual_targets":[],"uncovered_selling_points":[]}')
    template = SENTENCE_PROMPT_LEGACY if legacy else SENTENCE_PROMPT
    if scope.get("category", rulepack.CATEGORY_WEIPIN) != rulepack.CATEGORY_WEIPIN:
        template = SENTENCE_PROMPT_COMMON
    if scope.get("quantity_modifier"):
        template = _MODIFIER_TEMPLATE
    prompt = template.format(
        text=" / ".join(scope["texts"]), product=scope["product"])
    if scope.get("category") == "zhipin" and not legacy:
        prompt += ("\n只核对本句明说的事实，勿从包装上另找卖点要求口播证明。"
                   "区分逐个报数、总量和规格。只在明确逐个报数时核验累加过程，可用同机位跳剪连续展示增加的件数。"
                   "总量要看清总件数。规格看清对应标注，例如每提抽数无需逐张抽完。"
                   "保留否定词。不连抽是单次只抽离一张且下一张留口，勿误作连续抽取。")
        prompt += ("\n纸品逐镜核对口播顺序。先说明每个切点后的第一个有效动作及切走前的可见结果。"
                   "动作前空等、试拍、只有伸手没做动作、结果被切断或动作明显错位时判fail，即使同句另一个卖点有证据。"
                   "展示句允许直接展示清楚的同款商品。逐个报数要看到按顺序增加的实物，整组静物不能替代逐个数。"
                   "挂钩、底抽、分层、压花、湿水分别核对，不用包装泛景代替具体动作。")
    if scope.get("quantity_layout"):
        prompt += ("\n" + paper_claims.QUANTITY_LAYOUT
                   + " 在 JSON 中加 layout，按实际画面填写 full_frame、split 或 uncertain。"
                     "请分清连续硬切和同一帧里同时出现的两个镜头。")
    if scope.get("pad_peel_policy") == "unrelated":
        prompt += ("\n本句未讲一体式剥离。确见撕开单片袋或剥去离型纸时，记录具体时刻并判为错配。"
                   "倒整箱货、拿整包、展示封边、翻动裸巾或提起验证纸巾要按各自动作辨认。")
    elif scope.get("pad_peel_policy") == "integrated":
        prompt += "\n要看清单片包装连同离型纸一次揭离；普通撕开袋口或取出小包不足以证明此设计。"
    elif scope.get("packaging_action_protocol"):
        prompt += ("\n如口播指定拆包或取出，核对剪口内能否看到袋口打开或物品离开包装。"
                   "只出现捏住封边、空等或准备拆的画面不能支持该动作。包装卖点可用完整包装或清晰封边的静态展示。")
    if scope.get("visual_targets"):
        prompt = prompt.replace('"uncovered_selling_points":[', '"matched_visual_targets":[],"uncovered_selling_points":[')
        prompt += ("\n本句有看画面前从口播确定的目标。先描述本句实际出现的部位、动作与结果，"
                   "再核对下列目标。手碰外袋不能承接抚摸接触面，先看清产品内外及手碰到哪一侧。"
                   "腰口和腿口要从开口轮廓、侧缝和裤体位置区分；只捏一段松紧边且无法定位就填 uncertain。"
                   "光源在旁边不等于光穿过材料，包装印字只适用于要求读标的目标。"
                   "不要用前后句的动作或整组实验的通过补足当前句。"
                   "matched_visual_targets 填本句实际呈现的目标整数序号，例如 [1]，未呈现则填 []。"
                   "目标指定的静态部位、摆放数量或特写清晰可辨也用 visible_action；"
                   "只见与目标无关的陈列、错误部位或动作时填空数组，"
                   "verdict 为 fail 或 uncertain。没有量测的重量、倍数等按原词列入 uncovered_selling_points。"
                   "\n" + json.dumps([dict(index=i, **target) for i, target in
                                      enumerate(scope["visual_targets"], 1)], ensure_ascii=False))
        if "neighbor_texts" in scope:
            prompt += "\n前后文仅供判断本句意思：" + json.dumps(scope["neighbor_texts"], ensure_ascii=False)
    return prompt


def _short_prompt(scope: dict, frames: list[dict], *, legacy: bool = False) -> str:
    text = " / ".join(scope["texts"])
    if scope["kind"] == "sentence":
        prompt = _sentence_prompt(scope, legacy=legacy)
        prompt = prompt.replace("视频只包含该句在当前剪映时间线实际播放的画面", "图片按时间顺序展示该句在当前剪映时间线实际播放画面的抽样帧")
    elif scope["kind"] == "continuity":
        prompt = catalog_continuity.prompt(scope).replace("按正常速度看这整段实际成片", "按时间顺序看整段实际成片的采样画面")
    else:
        prompt = _group_prompt(scope)
        prompt = prompt.replace("视频是以下相邻句在当前剪映时间线实际播放的合成画面", "图片按时间顺序展示以下相邻句在当前剪映时间线实际播放画面的抽样帧")
        prompt = prompt.replace("仅依据视频", "仅依据这些有秒数标注的实际帧")
    if _rapid_release(scope):
        prompt += ("连续对照双手与同一腰口边缘。指出先撑开和松力后织物回缩的实际帧。"
                   "一侧松力后同一腰边清楚回缩即可，另一只手可以托住实物。"
                   "只有翻转、换握或始终拉住且没有可见回缩时，按回弹未展示处理。")
    if focus := scope.get("result_continuation"):
        choices = [frame["time_s"] for frame in frames if focus["start_s"] <= frame["time_s"] <= focus["end_s"]]
        prompt += ("这是按时间顺序排列的实际输出帧。PRIOR 格只供辨认前面动作；在 TARGET 格判断结果。"
                   "press_s 填纸巾受压时刻，lift_s 填随后纸巾已经离开裤体、可以辨认的时刻。"
                   "target_result_s 必须选仍能辨认测试结果的一张 TARGET 格所印的秒数，不能填帧号。候选秒数："
                   + json.dumps(choices))
    return prompt + "\n图片按从左到右、从上到下排序；帧号与时间：" + json.dumps(frames, ensure_ascii=False)


def _result_frames_match(scope: dict, review: dict, frames: list[dict]) -> bool:
    focus = scope.get("result_continuation")
    if not focus or review.get("verdict") != "pass":
        return True
    for field in ("press_s", "lift_s", "target_result_s"):
        if not any(abs(frame["time_s"] - review[field]) <= .0051
                   and (field != "target_result_s" or focus["start_s"] <= frame["time_s"] <= focus["end_s"])
                   for frame in frames):
            return False
    return True


def _truncated_video_once(directory: Path, name: str, video: Path, prompt: str) -> bool:
    """Allow one structured repair only after one bound, truncated HTTP answer."""
    try:
        request = _read(directory / f"{name}.request.json")
        ledger = _read(directory / f"{name}.call.json")
        history = ledger.get("history") or []
        if (request.get("model") != MODEL or request.get("kind") != "video"
                or request.get("prompt") != prompt or request.get("media_file") != video.name
                or request.get("media_sha256") != _file_hash(video) or request.get("json_mode")
                or ledger.get("status") != "failed" or ledger.get("attempts") != 1
                or ledger.get("attempt_limit") != 2 or len(history) != 1):
            return False
        prior = history[0]
        if (prior.get("ok") is not False or prior.get("http_status") != 200
                or prior.get("error_code") != "OUTPUT_TRUNCATED" or prior.get("finish_reason") != "length"
                or ledger.get("last_result", {}).get("error_code") != "OUTPUT_TRUNCATED"):
            return False
        body = _body("video", prompt, video.read_bytes())
        return ledger.get("identity") == vision_client._identity(request["endpoint"] + "/chat/completions", body)
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _consistency_prompt(prompt: str) -> str:
    return prompt + ("\n上次回答的结论与卖点支持字段互相矛盾。请重新看同一原画面并独立核对，"
                     "结果仍可为pass、fail或uncertain。若判fail，请明确列出未覆盖卖点或对象、动作问题；"
                     "若已有对应证据，请使verdict、supported和uncovered字段保持一致。只给完整JSON。")


def _inconsistent_video_once(directory: Path, name: str, video: Path, prompt: str, scope: dict) -> bool:
    try:
        ledger = _read(directory / f"{name}.call.json")
        if (ledger.get("status") != "success" or ledger.get("attempts") != 1
                or ledger.get("attempt_limit") != 2 or len(ledger.get("history") or []) != 1):
            return False
        prior = _verify_call(directory, name, expected_prompt=prompt, expected_media=video.name, expected_kind="video")
        return _sentence_valid(prior, scope, allow_inconsistent=True) and _inconsistent_sentence(prior, scope)
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _video_or_short(scope: dict, directory: Path, video: Path, prompt: str, validator) -> tuple[dict, str, list[dict]]:
    suffix = _proxy_suffix(video)
    video_name, short_name = "video-review" + suffix, "short-review" + suffix
    ledger_path = directory / f"{video_name}.call.json"
    ledger = _read(ledger_path) if ledger_path.is_file() else {}
    request_path = directory / f"{video_name}.request.json"
    if request_path.is_file() and scope["kind"] == "sentence":
        prior = _read(request_path).get("prompt")
        legacy = _sentence_prompt(scope, legacy=True)
        if prior in {legacy, prompt}:
            prompt = prior
    previously_invalid = (ledger.get("status") == "failed"
                          and (ledger.get("last_result") or {}).get("error_code") == "INVALID_REQUEST")
    probe = _probe_video(video)
    short = probe["frames"] / probe["fps"] < 1.9 or _rapid_release(scope) or bool(scope.get("result_continuation"))
    if _paper_count_sequence(scope) and probe["frames"] / probe["fps"] <= 4:
        short = True
    if previously_invalid and not short:
        raise ValueError("QWEN_REQUEST_FAILED:INVALID_REQUEST")
    if scope["kind"] == "sentence" and _inconsistent_video_once(directory, video_name, video, prompt, scope):
        name = "video-consistency-review" + suffix
        response = _call(directory, name, video, _consistency_prompt(prompt), "video", validator,
                         json_mode=True, max_attempts=1)
        return response, name, []
    if ledger.get("status") == "success" or not (short or previously_invalid):
        try:
            return _call(directory, video_name, video, prompt, "video", validator), video_name, []
        except ValueError as exc:
            if (str(exc) == "QWEN_REQUEST_FAILED:OUTPUT_TRUNCATED" and scope["kind"] == "sentence"
                    and _truncated_video_once(directory, video_name, video, prompt)):
                repair_name = "video-json-review" + suffix
                answer = _call(directory, repair_name, video, prompt, "video", validator,
                               json_mode=True, max_attempts=1)
                return answer, repair_name, []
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
    result = _call(directory, short_name, sheet, short_prompt, "image",
                   lambda value: validator(value) and _result_frames_match(scope, value, frames))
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
            verified_render = _ensure_render(scope, directory, video)
        except ValueError:
            if video.name == "actual-cut-aligned.mp4" or not video.is_file():
                raise
            _keep_bytes(directory / ("legacy-" + video.stem + ".unit.json"), result_path.read_bytes())
            video = directory / "actual-cut-aligned.mp4"
            verified_render = _ensure_render(scope, directory, video)
            reuse_result = False
    else:
        try:
            verified_render = _ensure_render(scope, directory, video)
        except ValueError:
            if not video.is_file():
                raise
            video = directory / "actual-cut-aligned.mp4"
            verified_render = _ensure_render(scope, directory, video)
    if reuse_result and scope["kind"] == "sentence" and _inconsistent_sentence(_read(result_path).get("review"), scope):
        saved = _read(result_path)
        if saved.get("scope") != scope or saved.get("key") != key or saved.get("video_sha256") != _file_hash(video):
            raise ValueError("CACHED_UNIT_INVALID")
        _keep_bytes(directory / "pre-consistency.unit.json", result_path.read_bytes())
        reuse_result = False
    if reuse_result:
        saved = _read(result_path)
        if scope["kind"] == "sentence" and "review" in saved:
            saved["status"] = _sentence_status(saved["review"], scope, saved.get("partial_review"))
            adjustment = _rule_adjustment(saved["review"], scope, saved.get("partial_review"))
            if adjustment is not None:
                saved["rule_adjustment"] = adjustment
            else:
                saved.pop("rule_adjustment", None)
        elif scope["kind"] == "continuity" and catalog_continuity.valid(saved.get("review"), scope):
            repeated = catalog_continuity.replayed_motion(video, scope, _probe_video(video)["fps"])
            saved["repeated_motion"] = repeated
            saved["status"] = catalog_continuity.status(saved["review"], scope, repeated)
        if saved.get("scope") != scope or not _verify_unit(
                saved, cache_root, verified_render=verified_render,
                allow_legacy_dense_status=scope["kind"] == "group"):
            raise ValueError("CACHED_UNIT_INVALID")
        if scope["kind"] == "group" and saved.get("dense_mapping") and saved.get("frame_review"):
            if "native_review" in saved:
                return saved
            suffix = _proxy_suffix(video)
            initial_tails = (["dense-review" + suffix],
                             ["dense-review" + suffix, *[f"stage-{kind}{suffix}" for kind in PHASES]])
            if ((saved.get("calls") or [])[1:] in initial_tails
                    and _dense_overlap_conflict(saved["frame_review"], saved["review"], scope["texts"])):
                _keep_bytes(directory / "pre-overlap.unit.json", result_path.read_bytes())
                saved = _attach_overlap_review(scope, directory, video, saved)
                _write(result_path, saved)
                return saved
            current = "PASS" if _dense_pass(saved["frame_review"], saved["review"], scope["texts"], saved["dense_mapping"]) else "UNCERTIFIED"
            if saved.get("status") != current:
                _keep_bytes(directory / ("prior-status-" + _digest(saved) + ".unit.json"), result_path.read_bytes())
                saved["status"] = current
                _write(result_path, saved)
        needs_dense = (scope["kind"] == "group" and saved.get("status") == "UNCERTIFIED"
                       and _phase_candidate(saved.get("review") or {})
                       and not any(str(n).startswith("dense-review") for n in (saved.get("calls") or [])))
        if not needs_dense:
            if (scope["kind"] == "sentence" and _partial_applicable(saved["review"], scope)
                    and saved.get("partial_review") is None):
                _keep_bytes(directory / "pre-partial.unit.json", result_path.read_bytes())
                saved = _attach_partial(scope, directory, video, saved)
                _write(result_path, saved)
            elif scope["kind"] == "continuity" and saved != existing:
                _write(result_path, saved)
            return saved
    text = " / ".join(scope["texts"])
    duration = (scope["end"] - scope["start"]) / 1e6
    if scope["kind"] == "sentence":
        prompt = _sentence_prompt(scope)
        response, name, short_frames = _video_or_short(scope, directory, video, prompt,
                                                      lambda value: _sentence_valid(value, scope))
        if not _sentence_valid(response, scope):
            raise ValueError("INVALID_SENTENCE_RESPONSE")
        status = _sentence_status(response, scope)
        result = {"scope": scope, "key": key, "status": status, "review": response,
                  "video_sha256": _file_hash(video), "video_file": video.name, "calls": [name], "short_frames": short_frames}
        adjustment = _rule_adjustment(response, scope)
        if adjustment is not None:
            result["rule_adjustment"] = adjustment
        result = _attach_partial(scope, directory, video, result)
    elif scope["kind"] == "continuity":
        prompt = catalog_continuity.prompt(scope)
        response, name, frames = _video_or_short(scope, directory, video, prompt,
                                                 lambda v: catalog_continuity.valid(v, scope))
        if not catalog_continuity.valid(response, scope):
            raise ValueError("INVALID_CONTINUITY_REVIEW")
        repeated = catalog_continuity.replayed_motion(video, scope, _probe_video(video)["fps"])
        result = {"scope": scope, "key": key, "status": catalog_continuity.status(response, scope, repeated),
                  "review": response, "repeated_motion": repeated,
                  "video_sha256": _file_hash(video), "video_file": video.name, "calls": [name], "short_frames": frames}
    else:
        prompt = _group_prompt(scope)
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
                ledger = _read(directory / f"{dense_name}.call.json")
                history = ledger.get("history") or []
                if (ledger.get("attempts") != 2 or len(history) != 2
                        or any(h.get("http_status") != 200 or h.get("error_code") not in {"INVALID_JSON", "SCHEMA_INVALID"} for h in history)):
                    raise
                frame_review, names = _staged_review(directory, video, dense_mapping, response)
                calls.extend([dense_name, *names])
            status = "PASS" if _dense_pass(frame_review, response, scope["texts"], dense_mapping) else "UNCERTIFIED"
        result = {"scope": scope, "key": key, "status": status, "review": response,
                  "frame_review": frame_review, "frames": frames, "video_sha256": _file_hash(video), "video_file": video.name,
                  "calls": calls, "short_frames": short_frames, "dense_mapping": dense_mapping}
        if frame_review is not None and _dense_overlap_conflict(frame_review, response, scope["texts"]):
            _write(result_path, result)
            _keep_bytes(directory / "pre-overlap.unit.json", result_path.read_bytes())
            result = _attach_overlap_review(scope, directory, video, result)
    _write(result_path, result)
    return result


def _native_candidate(unit: dict) -> bool:
    if (unit["scope"]["kind"] != "group" or unit.get("status") != "UNCERTIFIED"
            or "native_review" in unit or not unit.get("dense_mapping")
            or not _phase_candidate(unit.get("review") or {})):
        return False
    # Never use a timing correction to override a contradictory scene or outcome.
    answers = [unit["review"], unit["frame_review"]]
    if "initial_frame_review" in unit:
        answers.append(unit["initial_frame_review"])
    return (all(a and a["same_experiment"] and a["tissue_outcome"] == "clean" for a in answers)
            and all(row["frames"] for row in unit["frame_review"]["checks"])
            and not _dense_pass(unit["frame_review"], unit["review"], unit["scope"]["texts"],
                                unit["dense_mapping"]))


def _native_observation(directory, name, files, prompt, count, verify, limit):
    names = [p.name for p in files]

    def validate(answer):
        if not native.valid(answer, count):
            raise vision_client.ResponseShapeError(
                f"phases 必须含 pour、absorb、press、lift、result 五项，每项只填 null 或"
                f"一对首尾整数 [起,止]，范围 0 至 {count - 1}。same_experiment 只填布尔值，"
                "tissue_outcome 只填 clean、stained 或 uncertain，observation 填非空说明。")
        return True

    def exhausted():
        return _verify_failed_multi(directory, name, prompt=prompt, files=names, limit=limit)

    if verify:
        return None if exhausted() else _verify_multi(directory, name, prompt=prompt, files=names)
    try:
        return _call_multi(directory, name, files, prompt, validate, max_attempts=limit)
    except ValueError as exc:
        if str(exc) in {"QWEN_REQUEST_FAILED:SCHEMA_INVALID", "QWEN_REQUEST_FAILED:INVALID_JSON"} and exhausted():
            return None
        raise


def _native_archive(unit, directory, name, files, prompt, count):
    """Only read an unused, independently bound first observation. Never replace a local attempt."""
    root = os.environ.get("JY_CATALOG_VERIFIED_PLAN_ROOT")
    if not root or any((directory / f"{name}{suffix}").exists()
                       for suffix in (".call.json", ".request.json", ".json")):
        return None
    other = Path(root) / ("native-" + directory.name)
    if not other.is_dir():
        return None
    request = _read(other / f"{name}.request.json")
    receipt = _read(other / f"{name}.call.json")
    if (_read(other / "pre-native.unit.json") != unit
            or request.get("endpoint") != _settings()["endpoint"]
            or receipt.get("attempt_limit") != 2 or receipt.get("attempts") != 1
            or len(receipt.get("history", [])) != 1
            or any((other / path.name).read_bytes() != path.read_bytes() for path in files)):
        raise ValueError("NATIVE_ARCHIVE_MISMATCH")
    answer = _verify_multi(other, name, prompt=prompt, files=[path.name for path in files])
    if (not native.valid(answer, count) or native.overlap(answer)
            or _disputed_pour_end(unit, answer)):
        raise ValueError("NATIVE_ARCHIVE_AMBIGUOUS")
    return answer


def _native_review(unit: dict, directory: Path, video: Path, probe: dict, *, verify=False) -> dict:
    count = probe["frames"]
    if probe["fps"] != native.FPS or not 1 <= count <= native.MAX_FRAMES:
        return unit
    pages, ids = native.sheets(video, count)
    name = "native-review" + _proxy_suffix(video)
    files = [directory / f"{name}-{i}.jpg" for i in range(len(pages))]
    for path, page in zip(files, pages, strict=True):
        if verify:
            if path.read_bytes() != page:
                raise ValueError("NATIVE_SEQUENCE_CHANGED")
        else:
            _keep_bytes(path, page)
    prompt = native.prompt(count)
    answer = _native_archive(unit, directory, name, files, prompt, count)
    if answer is None:
        answer = _native_observation(directory, name, files, prompt, count, verify, 2)
    if answer is None:
        return {**unit, "calls": [*unit["calls"], name], "native_review": None,
                "native_error": "RESPONSE_FORMAT_EXHAUSTED", "status": "UNCERTIFIED"}
    if not native.valid(answer, count):
        raise ValueError("INVALID_NATIVE_SEQUENCE_RESPONSE")
    return {**unit, "calls": [*unit["calls"], name], "native_review": answer,
            "status": "PASS" if native.passes(answer, ids) else "UNCERTIFIED"}


def _disputed_pour_end(unit, answer):
    """A short measured absorption interval alone is never a reason to extend it."""
    earlier = unit.get("review") or {}
    if (not answer.get("same_experiment") or answer.get("tissue_outcome") != "clean"
            or earlier.get("verdict") != "complete" or earlier.get("same_experiment") is not True
            or earlier.get("tissue_outcome") != "clean" or None in answer["phases"].values()):
        return False
    pour, absorb, press, lift, result = (answer["phases"][key] for key in native.KINDS)
    video = {phase["kind"]: phase for phase in earlier.get("phases", [])}
    if "pour" not in video or "absorb" not in video:
        return False
    return (pour[1] < absorb[0] <= absorb[1] < press[0] <= press[1] < lift[0] <= lift[1] < result[0]
            and absorb[1] - absorb[0] + 1 < 9
            and (video["absorb"]["end_s"] - video["absorb"]["start_s"]) * native.FPS >= 9
            and min(pour[1] - video["pour"]["end_s"] * native.FPS,
                    absorb[0] - video["absorb"]["start_s"] * native.FPS) >= 3)


def _resolve_native_boundary(unit, directory, *, verify=False):
    answer = unit.get("native_review")
    if (not answer or "initial_native_review" in unit or not (native.overlap(answer) or _disputed_pour_end(unit, answer))):
        return unit
    video = directory / unit["video_file"]
    first = "native-review" + _proxy_suffix(video)
    name = "native-boundary" + _proxy_suffix(video)
    def single(call, limit):
        ledger = _read(directory / f"{call}.call.json")
        return (ledger.get("status") == "success" and ledger.get("attempt_limit") == limit
                and ledger.get("attempts") == 1 and len(ledger.get("history", [])) == 1)
    if not single(first, 2):
        return unit
    count = _probe_video(video)["frames"]
    pages, ids = native.sheets(video, count)
    files = [directory / f"{first}-{i}.jpg" for i in range(len(pages))]
    if any(path.read_bytes() != page for path, page in zip(files, pages, strict=True)):
        raise ValueError("NATIVE_SEQUENCE_CHANGED")
    prompt = native.prompt(count) + (
        "上次纸巾阶段标注重叠。请重新逐帧看最后一次按压。lift 只记录纸巾刚离开巾体的运动，"
        "手举着纸巾移近镜头展示接触面时已经属于结果。按压末帧必须早于提起首帧，"
        "提起末帧必须早于结果首帧。无法分别辨认时相应阶段填 null。")
    if not native.overlap(answer):
        prompt = native.prompt(count) + (
            "视频与逐帧标注对倒液终点有分歧。逐格核对液流是否仍接触巾体，不把杯子移走或停留算成倒液。"
            "只记录能看到液体被吸入、表面液体减少的真实时段。静止蓝斑不算吸收。纸巾接触前结束。"
            "不要求填满时间线，不为凑帧虚报，无法判断填 null。")
    revised = _native_observation(directory, name, files, prompt, count, verify, 1)
    if revised is None:
        return {**unit, "calls": [*unit["calls"], name], "initial_native_review": answer,
                "native_review": None, "native_error": "RESPONSE_FORMAT_EXHAUSTED", "status": "UNCERTIFIED"}
    if not single(name, 1) or not native.valid(revised, count):
        raise ValueError("INVALID_BOUNDARY_RECEIPT")
    return {**unit, "calls": [*unit["calls"], name], "initial_native_review": answer,
            "native_review": revised, "status": "PASS" if native.passes(revised, ids) else "UNCERTIFIED"}


def _review(scope: dict, cache_root: Path) -> dict:
    from orchestrator.runtime.file_safety import file_lock
    cache_root.mkdir(parents=True, exist_ok=True)
    with file_lock(cache_root / (_digest(scope) + ".unit.lock"), timeout=600):
        unit = _review_locked(scope, cache_root)
        if _native_candidate(unit):
            directory = cache_root / unit["key"]
            video = directory / unit["video_file"]
            _keep_bytes(directory / "pre-native.unit.json", (directory / "unit.json").read_bytes())
            unit = _native_review(unit, directory, video, _probe_video(video))
            _write(directory / "unit.json", unit)
        if "native_review" in unit:
            directory = cache_root / unit["key"]
            revised = _resolve_native_boundary(unit, directory)
            if revised is not unit:
                _write(directory / "unit.json", revised)
                return revised
        return unit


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


def _verify_failed_multi(directory: Path, name: str, *, prompt: str, files: list[str], limit=2) -> bool:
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
                and ledger.get("status") == "failed" and ledger.get("attempts") == len(history) == limit
                and (not name.startswith("native-") or ledger.get("attempt_limit") == limit)
                and all(h.get("http_status") == 200 and h.get("error_code") in {"INVALID_JSON", "SCHEMA_INVALID"} for h in history))
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _dense_mapping_valid(mapping: dict, directory: Path, video: Path, review: dict, *,
                         probe: dict | None = None) -> bool:
    try:
        count = mapping["frame_count"]
        if (type(count) is not int or count <= 0 or mapping.get("fps") != FPS
                or abs(count - (probe if probe is not None else _probe_video(video))["duration"] * FPS) > 1.01):
            return False
        indices = _dense_indices(review, count)
        if set(mapping["phases"]) != set(PHASES):
            return False
        for kind in PHASES:
            rows = mapping["phases"][kind]
            if [(r["index"], r["time_s"], r["file"]) for r in rows] != [
                    (i, i / FPS, f"dense{_proxy_suffix(video)}-frame-{i:03d}.jpg") for i in indices[kind]]:
                return False
            for row in rows:
                if _file_hash(directory / row["file"]) != row["sha256"]:
                    return False
        return True
    except (KeyError, ValueError, TypeError, OSError):
        return False


def _short_frames_valid(frames: Any, directory: Path, video: Path, count: int = 12, *,
                        probe: dict | None = None) -> bool:
    try:
        if not isinstance(frames, list) or len(frames) != count:
            return False
        prefix = f"short-frame{_proxy_suffix(video)}-"
        raw_count = len(list(directory.glob(prefix + "[0-9][0-9][0-9].jpg")))
        probe = probe if probe is not None else _probe_video(video)
        if raw_count != probe["frames"]:
            return False
        indices = [round(i * (raw_count - 1) / (count - 1)) for i in range(count)]
        expected = [(i + 1, n, raw_count, round(n / probe["fps"], 6), f"{prefix}{n:03d}.jpg")
                    for i, n in enumerate(indices)]
        if [(r["number"], r["frame_index"], r["frame_count"], r["time_s"], r["file"]) for r in frames] != expected:
            return False
        return all(_file_hash(directory / row["file"]) == row["sha256"] for row in frames)
    except (KeyError, OSError, ValueError, TypeError):
        return False


def _verify_unit(unit: dict, cache_root: Path, *, verified_render: dict | None = None,
                 allow_legacy_dense_status: bool = False) -> bool:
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
        video_hash = _file_hash(video)
        if video_hash != unit["video_sha256"]:
            return False
        probe = (verified_render["output"] if verified_render and verified_render.get("video_sha256") == video_hash
                 else _probe_video(video))
        if not _render_proof_valid(scope, video, _read(video.with_suffix(".render.json")), output=probe):
            return False
        if "native_review" in unit:
            prior = _read(directory / "pre-native.unit.json")
            if not (_native_candidate(prior) and prior.get("scope") == scope
                    and prior.get("video_file") == video_name
                    and _verify_unit(prior, cache_root, verified_render=verified_render)):
                return False
            original = _native_review(prior, directory, video, probe, verify=True)
            if "initial_native_review" in unit:
                return unit == _resolve_native_boundary(original, directory, verify=True)
            return unit == original
        if scope["kind"] == "sentence":
            prompt = _sentence_prompt(scope)
        elif scope["kind"] == "continuity":
            prompt = catalog_continuity.prompt(scope)
        else:
            prompt = _group_prompt(scope)
        calls = unit["calls"]
        suffix = _proxy_suffix(video)
        allowed = {"video-review" + suffix, "short-review" + suffix}
        if scope["kind"] == "sentence":
            allowed.add("video-json-review" + suffix)
            allowed.add("video-consistency-review" + suffix)
        if not calls or calls[0] not in allowed:
            return False
        name = calls[0]
        if name.startswith("short-review"):
            short_frames = unit.get("short_frames")
            count = _sheet_count(scope)
            if not _short_frames_valid(short_frames, directory, video, count, probe=probe):
                return False
            prompt = _short_prompt(scope, short_frames)
            request_prompt = _read(directory / f"{name}.request.json").get("prompt")
            if scope["kind"] == "sentence" and request_prompt == _short_prompt(scope, short_frames, legacy=True):
                prompt = request_prompt
            review = _verify_call(directory, name, expected_prompt=prompt,
                                  expected_media=f"short-sheet{suffix}.jpg", expected_kind="image")
        else:
            request_prompt = _read(directory / f"{name}.request.json").get("prompt")
            if scope["kind"] == "sentence" and request_prompt == _sentence_prompt(scope, legacy=True):
                prompt = request_prompt
            if name.startswith(("video-json-review", "video-consistency-review")):
                repair_request = _read(directory / f"{name}.request.json")
                repair_ledger = _read(directory / f"{name}.call.json")
                parent_prompt = _read(directory / f"video-review{suffix}.request.json").get("prompt")
                if parent_prompt not in {prompt, _sentence_prompt(scope, legacy=True)}:
                    return False
                prompt = parent_prompt
                parent_valid = (_inconsistent_video_once(directory, "video-review" + suffix, video, prompt, scope)
                                if name.startswith("video-consistency-review")
                                else _truncated_video_once(directory, "video-review" + suffix, video, prompt))
                if (not parent_valid
                        or repair_request.get("json_mode") is not True
                        or repair_ledger.get("attempts") != 1 or repair_ledger.get("attempt_limit") != 1
                        or len(repair_ledger.get("history") or []) != 1):
                    return False
                if name.startswith("video-consistency-review"):
                    prompt = _consistency_prompt(prompt)
            review = _verify_call(directory, name, expected_prompt=prompt,
                                  expected_media=video_name, expected_kind="video")
        if review != unit["review"]:
            return False
        if scope.get("result_continuation") and not _result_frames_match(scope, review, unit.get("short_frames") or []):
            return False
        if scope["kind"] == "continuity":
            repeated = catalog_continuity.replayed_motion(video, scope, probe["fps"])
            return (calls == [name] and catalog_continuity.valid(review, scope)
                    and unit.get("repeated_motion", []) == repeated
                    and unit["status"] == catalog_continuity.status(review, scope, repeated))
        if scope["kind"] == "sentence":
            if not _sentence_valid(review, scope):
                return False
            partial = unit.get("partial_review")
            partial_name = "partial-review" + suffix
            if partial is not None:
                frames = unit.get("partial_frames")
                if (not _partial_applicable(review, scope) or unit["calls"] != [name, partial_name]
                        or not _short_frames_valid(frames, directory, video, probe=probe)):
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
                    or not _dense_mapping_valid(mapping, directory, video, review, probe=probe)):
                return False
            prompt = DENSE_PROMPT.format(mapping=json.dumps(mapping, ensure_ascii=False))
            files = [f"dense{suffix}-{kind}.jpg" for kind in PHASES]
            stage_names = [f"stage-{kind}{suffix}" for kind in PHASES]
            overlap_names = [f"overlap-stage-{kind}{suffix}" for kind in PHASES]
            direct_calls = [name, dense_name]
            staged_calls = [*direct_calls, *stage_names]
            has_overlap = unit["calls"] in (direct_calls + overlap_names, staged_calls + overlap_names)
            if unit["calls"] in (direct_calls, direct_calls + overlap_names):
                dense = _verify_multi(directory, dense_name, prompt=prompt, files=files)
            elif unit["calls"] in (staged_calls, staged_calls + overlap_names):
                if not _verify_failed_multi(directory, dense_name, prompt=prompt, files=files):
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
            else:
                return False
            if has_overlap:
                initial = dense
                if (initial != unit.get("initial_frame_review") or not _dense_valid(initial, mapping)
                        or not _dense_overlap_conflict(initial, review, scope["texts"])):
                    return False
                checks = []
                for kind in PHASES:
                    stage_name = f"overlap-stage-{kind}{suffix}"
                    row = _verify_call(directory, stage_name, expected_prompt=_overlap_stage_prompt(kind, mapping),
                                       expected_media=f"dense{suffix}-{kind}.jpg", expected_kind="image")
                    if not _stage_valid(row, kind, mapping):
                        return False
                    checks.append(row)
                dense = {"same_experiment": initial["same_experiment"],
                         "tissue_outcome": checks[-1]["tissue_outcome"], "checks": checks}
            if dense != unit.get("frame_review") or not _dense_valid(dense, mapping):
                return False
            current_status = "PASS" if _dense_pass(dense, review, scope["texts"], mapping) else "UNCERTIFIED"
            return (unit["status"] == current_status or
                    allow_legacy_dense_status and (
                        unit["status"] == "PASS" and _dense_pass_legacy(dense, review, scope["texts"])
                        or unit["status"] == "UNCERTIFIED" and has_overlap))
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
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return False


def reviewer(task: dict) -> str:
    """Paper and hygiene drafts always use the independent reviewer."""
    category = task.get("category")
    if not isinstance(category, str) or rulepack.normalize_category(category) not in (
            rulepack.CATEGORY_ZHIPIN, rulepack.CATEGORY_WEIPIN):
        return "legacy"
    return "agent"


def selected_schema(task: dict) -> str:
    from . import agent_cut_qc
    return {"legacy": SCHEMA, "agent": agent_cut_qc.SCHEMA}.get(reviewer(task), "INVALID")


def check(draft: Path | str, task: dict, report_dir: Path | str) -> dict:
    if reviewer(task) == "agent":
        from . import agent_cut_qc
        return agent_cut_qc.check(draft, task, report_dir)
    if reviewer(task) != "legacy":
        return {"status": "UNCERTIFIED", "error": "QC_REVIEWER_INVALID", "formal_delivery_authorized": False}
    draft, report_dir = Path(draft), Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    current = _load_current(draft, task)
    _settings()
    cache_root = report_dir.parent.parent / "catalog_cut_cache"
    plan = (_semantic_plan(cache_root, current, rulepack.weipin_match_rules(task)) if _uses_weipin_groups(task)
            else {"roles": [], "groups": []})
    groups = plan["groups"]
    ordinary = catalog_continuity.planned(task, current, groups, cache_root)
    scopes = [_scope(task, current, [s["index"]], "sentence", plan["roles"]) for s in current["sentences"]]
    scopes += [_scope(task, current, indices, "group") for indices in groups]
    scopes += catalog_continuity.scopes(task, current, ordinary, plan["roles"])
    workers = max(1, min(8, int(os.environ.get("JY_CATALOG_QC_WORKERS", "4"))))
    def run(scope):
        try:
            return _review(scope, cache_root)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"scope": scope, "key": _digest(scope), "status": "UNCERTIFIED", "error": str(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, scopes))
        valid = list(pool.map(lambda result: "error" in result or _verify_unit(result, cache_root), results))
    for result, verified in zip(results, valid, strict=True):
        if not verified:
            result.update(status="UNCERTIFIED", error="LOCAL_EVIDENCE_VERIFICATION_FAILED")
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
            "continuity_plan": ordinary, "continuity_checks": [r for r in results if r["scope"]["kind"] == "continuity"],
            "group_coverage": groups, "group_roles": plan["roles"], "formal_delivery_authorized": False}


def report_status(report: dict, *, draft: Path | str, task: dict, report_dir: Path | str) -> str:
    if reviewer(task) == "agent":
        from . import agent_cut_qc
        return agent_cut_qc.report_status(report, draft=draft, task=task, report_dir=report_dir)
    if reviewer(task) != "legacy":
        return "UNCERTIFIED"
    return verify_legacy_report(report, draft=draft, task=task, report_dir=report_dir)


def verify_legacy_report(report: dict, *, draft: Path | str, task: dict, report_dir: Path | str) -> str:
    """Recheck historical evidence without authorizing it for a new agent-reviewed order."""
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
        roles = _verified_roles(cache_root, current, task, report)
        scopes = [_scope(task, current, [s["index"]], "sentence", roles) for s in current["sentences"]]
        group_scopes = [_scope(task, current, x, "group") for x in report["group_coverage"]]
        ordinary = catalog_continuity.planned(task, current, report["group_coverage"], cache_root, verify=True)
        joint = report.get("continuity_checks", [])
        if (report.get("continuity_plan", []) != ordinary or not isinstance(joint, list)
                or [r.get("scope") for r in joint] != catalog_continuity.scopes(task, current, ordinary, roles)):
            return "UNCERTIFIED"
        sentences, groups = report.get("sentences"), report.get("groups")
        if (not isinstance(sentences, list) or not isinstance(groups, list)
                or [r.get("scope") for r in sentences] != scopes
                or [r.get("scope") for r in groups] != group_scopes):
            return "UNCERTIFIED"
        results = sentences + groups + joint
        try:
            workers = max(1, min(8, int(os.environ.get("JY_CATALOG_QC_WORKERS", "4"))))
        except ValueError:
            workers = 1
        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(results)))) as pool:
            if not all(pool.map(lambda r: _verify_unit(r, cache_root), results)):
                return "UNCERTIFIED"
        statuses = [r["status"] for r in results]
        computed = "FAIL" if "FAIL" in statuses else "PASS" if statuses and all(x == "PASS" for x in statuses) else "UNCERTIFIED"
        return computed if report.get("status") == computed else "UNCERTIFIED"
    except (OSError, TypeError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
        return "UNCERTIFIED"
