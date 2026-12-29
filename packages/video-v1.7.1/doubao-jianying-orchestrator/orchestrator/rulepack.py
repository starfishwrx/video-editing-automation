from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

RULES_DIR = Path(__file__).resolve().parent / "rules"

CATEGORY_WEIPIN = "weipin"
CATEGORY_ZHIPIN = "zhipin"
CATEGORY_GENERAL = "general"
_CATEGORY_FILES = (CATEGORY_WEIPIN, CATEGORY_ZHIPIN)
_CATEGORY_ALIASES = {
    "weipin": CATEGORY_WEIPIN, "卫品": CATEGORY_WEIPIN, "卫生用品": CATEGORY_WEIPIN,
    "zhipin": CATEGORY_ZHIPIN, "纸品": CATEGORY_ZHIPIN, "生活用纸": CATEGORY_ZHIPIN,
    "general": CATEGORY_GENERAL, "通用": CATEGORY_GENERAL,
}
_DETECT_FIELDS = ("product", "product_name", "title", "task_title", "draft_name", "series")
DEFAULT_FPS = 30.0
DEFAULT_EDGE_KEEP_S = 0.025


@lru_cache(maxsize=None)
def _read_rules(name: str) -> dict[str, Any]:
    path = RULES_DIR / f"{name}.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_category(value: Any) -> str:
    return _CATEGORY_ALIASES.get(str(value or "").strip().lower(), "")


def category_aliases(category: str) -> list[str]:
    return [alias for alias, target in _CATEGORY_ALIASES.items() if target == category]


def detect_category(manifest: dict[str, Any] | None) -> tuple[str, str]:
    source = manifest if isinstance(manifest, dict) else {}
    explicit = normalize_category(source.get("category"))
    if explicit:
        return explicit, "manifest.category"
    texts = [(field, str(source.get(field) or "")) for field in _DETECT_FIELDS]
    sources = source.get("material_sources") or []
    if isinstance(sources, list) and sources:
        texts.append(("material_sources", str(Path(str(sources[0])).parent)))
    for field, text in texts:
        if not text:
            continue
        for category in _CATEGORY_FILES:
            for keyword in _read_rules(category).get("product_keywords") or []:
                if keyword and keyword in text:
                    return category, f"{field}:{keyword}"
    return _detect_from_script(source)


def _detect_from_script(source: dict[str, Any]) -> tuple[str, str]:
    script = str(source.get("full_script") or "")
    if not script:
        script = "".join(str(s.get("text") or "") if isinstance(s, dict) else str(s)
                         for s in source.get("segments") or [])
    if not script:
        return CATEGORY_GENERAL, ""
    hits = {category: [k for k in _read_rules(category).get("product_keywords") or [] if k and k in script]
            for category in _CATEGORY_FILES}
    ranked = sorted(hits.items(), key=lambda item: len(item[1]), reverse=True)
    (best, best_hits), (_, runner_up) = ranked[0], ranked[1]
    if not best_hits or len(best_hits) == len(runner_up):
        return CATEGORY_GENERAL, ""
    return best, f"full_script:{best_hits[0]}"


def load(category: str, *, sheet_pad: bool = False) -> dict[str, Any]:
    base = _read_rules("global")
    extra = _read_rules(category) if category in _CATEGORY_FILES else {}
    editorial = extra.get("editorial_contract") or {}
    contract_prompts = [
        f"仅当句意适用时使用「{rule.get('id')}」合同：{rule.get('when')}；"
        f"画面证据：{rule.get('evidence')}；偏好倍率 {rule.get('preferred_speed', 1.0)}。"
        for rule in editorial.get("semantic_visual_contracts") or []
        if isinstance(rule, dict)
    ]
    observation_prompts = [
        f"纸品「{rule.get('id')}」观察要求：{rule.get('evidence')}。"
        "只记录实际可见的支持、反证或不确定及其起止时间；未见过程、文字或结果不得按规范补全。"
        for rule in editorial.get("semantic_visual_contracts") or []
        if isinstance(rule, dict)
    ]
    merged: dict[str, Any] = {
        "category": category,
        "label": extra.get("label") or "通用",
        "rulepacks": [r for r in (base.get("rulepack"), extra.get("rulepack")) if r],
        "versions": {r.get("rulepack"): r.get("version") for r in (base, extra) if r.get("rulepack")},
        "auto_transition": bool(base.get("auto_transition", False)),
        "avoid_similar_shots": bool(extra.get("avoid_similar_shots",
                                              base.get("avoid_similar_shots", False))),
        "voice": {**(base.get("voice") or {}), **(extra.get("voice") or {})},
        "analysis_prompt_rules": [*(base.get("analysis_prompt_rules") or []),
                                  *(extra.get("analysis_prompt_rules") or []), *observation_prompts],
        "match_prompt_rules": [*(base.get("match_prompt_rules") or []),
                               *(extra.get("match_prompt_rules") or []), *contract_prompts],
        "scenes": [*(base.get("scenes") or []), *(extra.get("scenes") or [])],
        "intent_keywords": {**(base.get("intent_keywords") or {}), **(extra.get("intent_keywords") or {})},
        "excluded_claims": [*(base.get("excluded_claims") or []), *(extra.get("excluded_claims") or [])],
        "sentence_topics": [*(base.get("sentence_topics") or []), *(extra.get("sentence_topics") or [])],
        "shot_label_rules": [*(base.get("shot_label_rules") or []),
                             *(extra.get("shot_label_rules") or [])],
        "editorial_contract": editorial,
    }
    if category == CATEGORY_WEIPIN:
        prompt_key = "pad_pack_prompts" if sheet_pad else "other_form_pack_prompts"
        merged["match_prompt_rules"].extend(extra.get(prompt_key, []))
        if sheet_pad:
            merged["versions"]["pad_pack"] = "1"
            merged["scenes"] = [extra["pad_peel_scene"] if scene["id"] == "tear_pack" else scene
                                for scene in merged["scenes"]]
    return merged


def for_manifest(manifest: dict[str, Any] | None) -> dict[str, Any]:
    category, _ = detect_category(manifest)
    if category != CATEGORY_WEIPIN:
        return load(category)
    return load(category, sheet_pad=is_sheet_pad(manifest))


def is_sheet_pad(manifest: dict[str, Any] | None) -> bool:
    """Identify pads from product identity first, then from the narration if needed."""
    source = manifest or {}
    form = str(source.get("product_form") or "").strip().lower()
    if form in {"片装", "卫生巾", "护垫", "pad", "sheet_pad"}:
        return True
    if form in {"裤型", "裤装", "安睡裤", "pants"}:
        return False
    product = " ".join(str(source.get(key) or "") for key in _DETECT_FIELDS)
    spoken = str(source.get("full_script") or source.get("script") or "") or "".join(
        str(item.get("text") or "") if isinstance(item, dict) else str(item)
        for item in (source.get("segments") or []))
    for text in (form, product, spoken):
        if "裤" in text.replace("内裤", ""):
            return False
        if any(word in text for word in ("片装", "卫生巾", "姨妈巾", "护垫", "天山绒棉", "小暖心", "蓝芯")):
            return True
    return any(source.get(key) == "液体" for key in _DETECT_FIELDS)


def pad_peel_claim(text: str) -> bool:
    return text_hits_scene(_read_rules("weipin")["pad_peel_scene"], text)


def editorial_context(manifest: dict[str, Any] | None) -> dict[str, Any]:
    category, _ = detect_category(manifest)
    merged = for_manifest(manifest)
    source_rules = _read_rules(category) if category in _CATEGORY_FILES else {}
    rules = {
        "semantic_contracts": source_rules.get("editorial_contract", {}).get(
            "semantic_visual_contracts", []),
        "production_rules": source_rules.get("editorial_contract", {}).get("editing", []),
        "style": source_rules.get("editorial_contract", {}).get("visual_preferences", []),
        "match_rules": merged.get("match_prompt_rules", []),
        "analysis_rules": merged.get("analysis_prompt_rules", []),
        "voice_acceptance": source_rules.get("voice", {}),
        "experiment_contracts": source_rules.get("experiment_contracts", {}),
        "subtitle_position_px": source_rules.get("editorial_contract", {}).get(
            "subtitle_position_px"),
    }
    return {
        "category": category,
        "versions": dict(merged.get("versions") or {}),
        "rules": rules,
    }


def gap_tail_pad_s(max_gap_frames: Any, *, fps: Any = DEFAULT_FPS,
                   edge_keep_s: float = DEFAULT_EDGE_KEEP_S) -> float:
    try:
        frames = max(1, int(max_gap_frames))
    except (TypeError, ValueError):
        frames = 1
    try:
        rate = float(fps) or DEFAULT_FPS
    except (TypeError, ValueError):
        rate = DEFAULT_FPS
    frame_s = 1.0 / rate
    return round(max(0.0, frames * frame_s - 2 * edge_keep_s - frame_s), 3)


def voice_name_speed(voice: Any) -> Optional[float]:
    if isinstance(voice, dict):
        raw = voice.get("speed")
        if raw in (None, ""):
            return None
        from .audio.voice_request import validate_tempo
        return validate_tempo(raw)
    from .audio.voice_catalog import _split_speed
    return _split_speed(str(voice or ""))[1]


def voice_has_speed(voice: Any) -> bool:
    return voice_name_speed(voice) is not None


def default_voice_tempo(rules: dict[str, Any], voice: Any) -> float:
    from .audio.voice_request import select_voice_tempo
    tempo, _, _ = select_voice_tempo(
        voice, category_tempo=(rules.get("voice") or {}).get("tempo", 1.0))
    return tempo


def apply_manifest_defaults(manifest: dict[str, Any]) -> dict[str, Any]:
    out = dict(manifest)
    category, basis = detect_category(out)
    rules = for_manifest(out)
    voice = rules.get("voice") or {}
    out["category"] = category
    out.setdefault("auto_transition", rules.get("auto_transition", False))
    out.setdefault("avoid_similar_shots", rules.get("avoid_similar_shots", False))
    from .audio.voice_request import select_voice_tempo
    tempo, _, _ = select_voice_tempo(
        out.get("voice"), voice_tempo=out.get("voice_tempo"),
        category_tempo=(rules.get("voice") or {}).get("tempo", 1.0))
    out["voice_tempo"] = tempo
    out.setdefault("voice_edge_trim", bool(voice.get("edge_trim", True)))
    if category == CATEGORY_ZHIPIN:
        position = (rules.get("editorial_contract") or {}).get("subtitle_position_px") or {
            "x": 0, "y": -528}
        out.setdefault("subtitle_position_px", position)
    max_gap = os.environ.get("JY_VOICE_MAX_GAP_FRAMES") or voice.get("max_gap_frames", 1)
    if out.get("tail_pad_s") is None:
        out["tail_pad_s"] = gap_tail_pad_s(max_gap, fps=out.get("fps") or DEFAULT_FPS)
    out["rulepack"] = {
        "category": category,
        "label": rules.get("label"),
        "basis": basis,
        "rulepacks": rules.get("rulepacks"),
        "versions": rules.get("versions"),
        "voice_max_gap_frames": int(max_gap),
        **({"voice_acceptance_max_gap_frames": int(
            voice.get("acceptance_max_gap_frames", 10))} if category == CATEGORY_ZHIPIN else {}),
    }
    return out


def _haystack(shot: dict[str, Any] | None, fields: Any = None) -> str:
    shot = shot if isinstance(shot, dict) else {}
    if fields:
        return " ".join(str(shot.get(key) or "") for key in fields)
    parts = []
    for key in ("description", "visual_description", "action", "object", "result",
                "pointing_action", "gesture"):
        parts.append(str(shot.get(key) or ""))
    for key in ("visual_tags", "evidence_tags"):
        value = shot.get(key)
        if isinstance(value, (list, tuple)):
            parts.extend(str(v) for v in value)
        elif value:
            parts.append(str(value))
    return " ".join(parts)


def _hits(text: str, keywords) -> bool:
    return any(k and k in text for k in keywords or [])


def _strip(text: str, words) -> str:
    for word in words or []:
        if word:
            text = text.replace(word, "")
    return text


def _scene_sentence(scene: dict[str, Any], text: str) -> str:
    return _strip(re.sub(r"\s+", "", str(text or "")), scene.get("text_ignore"))


def scene_for(rules: dict[str, Any], text: str, shot: Optional[dict[str, Any]] = None) -> Optional[dict]:
    pointing = bool((shot or {}).get("pointing_to_text") or (shot or {}).get("explicit_pointing"))
    phase = str((shot or {}).get("action_phase") or "").strip().lower()
    for scene in rules.get("scenes") or []:
        sentence = _scene_sentence(scene, text)
        text_kw = scene.get("text_keywords") or []
        shot_kw = scene.get("shot_keywords") or []
        if scene.get("action_phases") and phase not in scene["action_phases"]:
            continue
        if scene.get("kind") == "require_visual" or scene.get("text_forces_visual"):
            if _hits(sentence, text_kw):
                return scene
            continue
        text_ok = _hits(sentence, text_kw) if text_kw else True
        shot_ok = ((shot_has_visual(scene, shot) if shot_kw or scene.get("shot_exclude_keywords")
                    else True)
                   or (scene.get("id") == "point_front" and pointing))
        if text_ok and shot_ok:
            return scene
    return None


@lru_cache(maxsize=1)
def _absorb_scene():
    return next(s for s in load("weipin")["scenes"] if s["id"] == "absorb_test")


def absorption_experiment_role(row, *, allow_context_only_match=True):
    role = row.get("experiment_role")
    approval = row.get("approved_visual") or {}
    if approval.get("mode") == "absorption":
        return "absorption"
    if role in {"absorption", "rewet", "frozen"}:
        return role
    text = str(row.get("text") or "")
    if re.search(r"反渗|回渗|纸巾.{0,8}(?:按压|擦拭)", text):
        return "rewet"
    claim = _scene_sentence(_absorb_scene(), text) if text else ""
    explicit = re.search(r"倒(?:入|上|了)?(?:蓝水|水|液体)|倒液|瞬吸|秒吸|吸(?:收完|完|干|得快)", claim)
    if "absorb" in (row.get("scene_ids") or []) or explicit:
        return "absorption"
    if approval.get("mode") == "display":
        return "other"
    keywords = _absorb_scene().get("text_keywords") or []
    if not allow_context_only_match:
        keywords = [word for word in keywords if word not in {"量大", "量多", "一整晚"}]
    if role in (None, "other", "uncertain") and claim and _hits(claim, keywords):
        return "absorption"
    return role or "other"


def text_hits_scene(scene: dict[str, Any], text: str) -> bool:
    return _hits(_scene_sentence(scene, text), scene.get("text_keywords") or [])


def strip_shot_ignore(scene: dict[str, Any], text: str) -> str:
    return _strip(str(text or ""), scene.get("shot_ignore"))


def _scene_looks(scene: dict[str, Any], shot: dict[str, Any] | None) -> str:
    return strip_shot_ignore(scene, _haystack(shot, scene.get("shot_fields")))


def shot_has_visual(scene: dict[str, Any], shot: dict[str, Any] | None) -> bool:
    looks = _scene_looks(scene, shot)
    if _hits(looks, scene.get("shot_exclude_keywords") or []):
        return False
    keywords = scene.get("shot_keywords") or []
    return (not keywords) or _hits(looks, keywords)


def shot_keyword_hits(scene: dict[str, Any], shot: dict[str, Any] | None) -> int:
    if not shot_has_visual(scene, shot):
        return 0
    looks = _scene_looks(scene, shot)
    return sum(1 for k in scene.get("shot_keywords") or [] if k and k in looks)


def shot_extends(scene: dict[str, Any], shot: dict[str, Any] | None) -> bool:
    return _hits(_scene_looks(scene, shot), scene.get("extend_keywords") or [])


_STATIC_PACK_BODY_MARKERS = (
    "抚摸面层", "面层特写", "面层卖点", "完整展示巾体", "展开巾体", "翻面展示",
    "荧光测试", "检测仪", "检测笔", "紫光", "倒水", "倾倒", "蓝水", "蓝色液体",
    "吸水实验", "倒液", "擦拭", "对光展示", "光线透过", "按压面层", "拉伸腰",
)


def static_pack_shot(scene: dict[str, Any], shot: dict[str, Any] | None) -> bool:
    if not shot or not scene.get("static_keywords"):
        return False
    if shot_has_visual(scene, shot):
        return False
    if not _hits(_haystack(shot, scene.get("shot_fields")), scene["static_keywords"]):
        return False
    focus = " ".join([
        str(shot.get("action") or ""),
        str(shot.get("object") or ""),
        " ".join(str(v) for v in (shot.get("evidence_tags") or []) if v),
        " ".join(str(v) for v in (shot.get("visual_tags") or []) if v),
    ])
    if any(marker in focus for marker in _STATIC_PACK_BODY_MARKERS):
        return False
    pack_subject = any(word in focus for word in (
        "包装", "袋面", "未拆封", "外包装", "密封", "独立包装"))
    return pack_subject


def followup_scene(rules: dict[str, Any], text: str, previous_shot: dict[str, Any] | None,
                   shot: dict[str, Any] | None = None) -> Optional[dict]:
    for scene in rules.get("scenes") or []:
        words = scene.get("followup_keywords") or []
        if not static_pack_shot(scene, previous_shot):
            continue
        pack_copy = bool(words) and _hits(_scene_sentence(scene, text), words)
        again_pack = static_pack_shot(scene, shot)
        if pack_copy or again_pack:
            return scene
    return None


def _rule_text(rule: Any) -> str:
    return str(rule.get("text") or "") if isinstance(rule, dict) else str(rule or "")


def prompt_rules(manifest: dict[str, Any] | None, kind: str = "match") -> list[str]:
    rules = for_manifest(manifest)
    return [text for text in map(_rule_text, rules.get(f"{kind}_prompt_rules") or []) if text]


def weipin_match_rules(manifest: dict[str, Any]) -> list[str]:
    if detect_category(manifest)[0] == CATEGORY_WEIPIN:
        return prompt_rules(manifest)
    return []


def keyed_analysis_rules(manifest: dict[str, Any] | None) -> list[str]:
    rules = for_manifest(manifest).get("analysis_prompt_rules") or []
    return [str(r) for r in rules if not isinstance(r, dict) and str(r or "")]


def analysis_rechecks(manifest: dict[str, Any] | None) -> list[tuple[str, list[str]]]:
    rules = for_manifest(manifest).get("analysis_prompt_rules") or []
    return [(_rule_text(r), [str(w) for w in r.get("recheck") or [] if w])
            for r in rules if isinstance(r, dict) and _rule_text(r)]


def _shot_observe_blob(shot: dict[str, Any] | None) -> str:
    if not isinstance(shot, dict):
        return ""
    parts: list[str] = []
    for field in ("description", "visual_description", "action", "object", "result",
                  "visual_tags", "evidence_tags", "readable_claims"):
        value = shot.get(field)
        if isinstance(value, list):
            parts.extend(str(v) for v in value if v)
        elif value:
            parts.append(str(value))
    for seg in shot.get("action_segments") or []:
        if isinstance(seg, dict):
            parts.append(f"{seg.get('action') or ''}{seg.get('result') or ''}")
    return "。".join(parts)


_LABEL_DENIAL_PREFIXES = (
    "未看到", "没有看到", "未见", "未进行", "未做", "没有", "不存在", "无", "未",
)
_PACK_PRINT_MARKERS = ("字样", "印有", "印着", "标注", "写着", "卖点图标")
_PACK_ONLY_MARKERS = ("只展示包装", "仅展示包装", "包装正面", "未拆封展示", "密封包装")
_ACTION_LABEL_IDS = frozenset({
    "surface", "waist", "side_leak", "thin_breath", "absorb", "fluorescence",
})
_ACTION_EVIDENCE = (
    "拉伸", "撑开", "抚摸", "撕开", "取出", "倾倒", "倒入", "倒水", "检测笔",
    "紫光", "对光", "捏薄", "扇形", "展开",
)


def _keyword_affirmed(blob: str, word: str) -> bool:
    if not word or word not in blob:
        return False
    start = 0
    while True:
        found = blob.find(word, start)
        if found < 0:
            return False
        left = blob[max(0, found - 8):found]
        if any(left.endswith(p) for p in _LABEL_DENIAL_PREFIXES):
            start = found + 1
            continue
        return True


def _pack_print_only(blob: str) -> bool:
    printed = any(m in blob for m in _PACK_PRINT_MARKERS)
    pack_only = any(m in blob for m in _PACK_ONLY_MARKERS)
    if not (printed or pack_only):
        return False
    return not any(a in blob for a in _ACTION_EVIDENCE)


def _fluorescence_observed(shot: dict[str, Any], blob: str) -> bool:
    if shot.get("text_pass") in ("pending", "failed"):
        return False
    device = any(_keyword_affirmed(blob, word) for word in (
        "荧光测试", "荧光检测", "检测笔", "紫光"))
    contact = any(_keyword_affirmed(blob, word) for word in (
        "贴着", "贴在", "贴近", "接触", "照着", "照射", "抵着", "压在"))
    reading = any(_keyword_affirmed(blob, word) for word in ("读数", "数值", "数字"))
    unreadable = any(word in blob for word in (
        "读数不清", "读数不可见", "数值不清", "无法读取", "看不清读数", "读数未显示"))
    return device and contact and reading and not unreadable


def _strip_derived_labels(shot: dict[str, Any]) -> None:
    sources = shot.get("shot_label_sources")
    if not isinstance(sources, dict) or not sources:
        return
    derived = {str(t) for t, src in sources.items() if str(src).startswith("derived:")}
    if not derived:
        return

    def keep(tags: list) -> list[str]:
        return [str(t) for t in tags if t and str(t) not in derived]

    shot["evidence_tags"] = keep(list(shot.get("evidence_tags") or []))
    shot["visual_tags"] = keep(list(shot.get("visual_tags") or []))
    shot["shot_labels"] = keep(list(shot.get("shot_labels") or []))
    shot["shot_label_sources"] = {
        str(t): str(src) for t, src in sources.items() if str(t) not in derived
    }


def annotate_shot_labels(shot: dict[str, Any], rules: dict[str, Any] | None = None,
                         *, category: str = "") -> list[str]:
    if not isinstance(shot, dict):
        return []
    pack = rules if isinstance(rules, dict) else load(category) if category else {}
    _strip_derived_labels(shot)
    blob = _shot_observe_blob(shot)
    if not blob:
        return []
    evidence = [str(t) for t in (shot.get("evidence_tags") or []) if t]
    visual = [str(t) for t in (shot.get("visual_tags") or []) if t]
    known = {t.casefold() for t in evidence + visual}
    sources = dict(shot.get("shot_label_sources") or {}) if isinstance(
        shot.get("shot_label_sources"), dict) else {}
    pack_only = _pack_print_only(blob)
    added: list[str] = []
    for rule in pack.get("shot_label_rules") or []:
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id") or "")
        if rule_id == "fluorescence" and not _fluorescence_observed(shot, blob):
            continue
        if pack_only and rule_id in _ACTION_LABEL_IDS:
            continue
        exclude = [str(w) for w in rule.get("exclude_any") or [] if w]
        if exclude and any(w in blob for w in exclude):
            continue
        require_any = [str(w) for w in rule.get("require_any") or [] if w]
        if require_any and not any(_keyword_affirmed(blob, w) for w in require_any):
            continue
        require_all = [str(w) for w in rule.get("require_all") or [] if w]
        if require_all and not all(_keyword_affirmed(blob, w) for w in require_all):
            continue
        for tag in rule.get("emit_tags") or []:
            text = str(tag or "").strip()
            if not text or text.casefold() in known:
                continue
            evidence.append(text)
            visual.append(text)
            known.add(text.casefold())
            added.append(text)
            sources[text] = f"derived:{rule_id or 'rule'}"
    if added:
        shot["evidence_tags"] = evidence
        shot["visual_tags"] = visual
        shot["shot_labels"] = list(dict.fromkeys(
            [*(shot.get("shot_labels") or []), *added]))
        shot["shot_label_sources"] = sources
    return added
