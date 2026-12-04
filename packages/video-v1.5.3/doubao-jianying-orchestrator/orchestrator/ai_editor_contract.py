"""Versioned, window-bound observations for the AI editor.

This contract validates identity and coverage, never Chinese keyword overlap.
It is an observation receipt, not an independent-QC or delivery permission.
"""
from __future__ import annotations

import hashlib
import copy
import importlib.util
import json
import math
import os
from pathlib import Path
from typing import Any

PLAN_SCHEMA = "chatcut-ai-selection-v1"
RECEIPT_SCHEMA = "chatcut-ai-selection-evidence-v1"
POLICY_VERSION = "selling-points-first-reference-quality-v5"
POINT_COVERAGE_POLICY = "at_least_one_specific_point"
SOURCE_WINDOW_TOLERANCE_US = 40_000
KINDS = {"selling_point", "product_intro", "hook"}
BASES = {"editorial_fit", "visible_result", "readable_label", "product_display"}
if __package__:
    from .policy import playback, continuity, presentation, paper_claims, sentence_visuals
else:
    _playback_spec = importlib.util.spec_from_file_location(
        "_chatcut_playback", Path(__file__).parent / "policy" / "playback.py")
    playback = importlib.util.module_from_spec(_playback_spec)
    _playback_spec.loader.exec_module(playback)
    _continuity_spec = importlib.util.spec_from_file_location(
        "_chatcut_continuity", Path(__file__).parent / "policy" / "continuity.py")
    continuity = importlib.util.module_from_spec(_continuity_spec)
    _continuity_spec.loader.exec_module(continuity)
    _presentation_spec = importlib.util.spec_from_file_location(
        "_chatcut_presentation", Path(__file__).parent / "policy" / "presentation.py")
    presentation = importlib.util.module_from_spec(_presentation_spec)
    _presentation_spec.loader.exec_module(presentation)
    _paper_spec = importlib.util.spec_from_file_location(
        "_chatcut_paper_claims", Path(__file__).parent / "policy" / "paper_claims.py")
    paper_claims = importlib.util.module_from_spec(_paper_spec)
    _paper_spec.loader.exec_module(paper_claims)
    _approval_spec = importlib.util.spec_from_file_location(
        "_chatcut_sentence_visuals", Path(__file__).parent / "policy" / "sentence_visuals.py")
    sentence_visuals = importlib.util.module_from_spec(_approval_spec)
    _approval_spec.loader.exec_module(sentence_visuals)
AI_SPEED_MAX = playback.PROCESS_MAX
POLICY = """先通读整稿，先安排具体卖点，再安排产品介绍和无具体卖点的钩子/衔接。
全稿每一句按实际内容分类。开头、中段或结尾纯招呼、设问、吊胃口且没有本品具体卖点，标为hook；问句含本品具体卖点仍是selling_point。一句多个卖点至少实际呈现一个具体点，未覆盖项如实记录，不能声称全部已证实。
短招呼在原配音时长内可从已露出的同款商品起剪。品牌句找能看清标识的包装，外观句看正面，使用句看本体。相邻两句要求不同画面时各自检查。
带 approved_visual 的原句按本单批准的具体展示挑镜和验收，口播保持原文。只有实际看见该展示才可通过，展示和实测分别记录。
轻薄、柔软、舒服允许能体现特点的真实展示，不强制实验或固定厚度对照。
明确性能结果、数值或比较必须有对应可见画面，包装文字只支持该标称。
卫品口播里的层数或结构名称如果说的是瞬吸、吸收、下渗，看得见倒液之后的吸收过程或结果就是这句证据，不要求切开看到内部层数。没有吸收过程的包装和静态陈列仍然不能证明。
防侧漏看见立体护边、侧翼或侧边结构就是这句证据，不要求倒液防漏实验。只拉伸腰围、没有护边不算。
干净卫生看见同商品外包装或未拆封包装就是正常匹配，不要求撕开实验。
产品介绍和无具体卖点的钩子可用同商品包装、手持、拆包、取出和本体展示，属于正常匹配。
具体卖点不能用普通包装展示替代。看不到、只有口播、对象错误和不确定不得假装支持。
相关实验按前后语义连续播放，不反复从头播放；匹配先于去重与机位变化。
画面贴切优先，完整保留必要动作和结果；变速必须遵守下述生产播放规则。
已复核有效动作时，从有效变化开始保留到首次展示成立和足够辨认，避开准备、重复停留及复位；动作阶段先于原素材中后段偏好。没有阶段事实时保留原取段偏好，不猜动作起止。
奶被纸、棉柔巾、厨房纸、湿厕纸按口播匹配卖点及同商品展示；根据实际可见动作、机位和源区间减少近重复，不按文件名判断。
素材描述仅供召回，最终判断必须依据本次提供的真实画面。不得修改口播或虚构素材。"""


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def points_supported(required: set, supported: set) -> bool:
    return not required or bool(required & supported)


def file_sha256(path: str | Path) -> str:
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def source_identity(path: str | Path) -> dict:
    """Cheap stale-media detection for local editing, not a content signature."""
    source = Path(path).resolve(strict=True)
    info = source.stat()
    return {"path": str(source), "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _rulepack():
    # production_eval loads this contract as a standalone file. Load the sibling
    # rulepack from the same runtime, never an unrelated installed package.
    if __package__:
        from . import rulepack
    else:
        spec = importlib.util.spec_from_file_location("_chatcut_editorial_rules", Path(__file__).with_name("rulepack.py"))
        rulepack = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rulepack)
    return rulepack


def editorial_context(manifest: dict | None = None) -> dict:
    return _rulepack().editorial_context(manifest)


def rules_identity(manifest: dict | None = None) -> dict:
    context = editorial_context(manifest)
    return {key: context[key] for key in ("category", "versions")}


def unverified_absorption_indices(manifest, segments, *, allow_reviewed=True):
    rules = _rulepack()
    if rules.detect_category(manifest)[0] != "weipin":
        return []
    current = rules_identity(manifest)
    missing = []
    for i, row in enumerate(segments, 1):
        if not isinstance(row, dict):
            continue
        receipt = row.get("ai_selection") or {}
        role = rules.absorption_experiment_role({"text": row.get("text") or row.get("claim") or row.get("claim_text"),
                                                "approved_visual": row.get("approved_visual"),
                                                "scene_ids": receipt.get("sentence_scene_ids")})
        group = row.get("continuity_group")
        if role not in {"absorption", "rewet"} and (row.get("scene_rule") or {}).get("id") != "absorb_test" and not continuity.is_experiment(group):
            continue
        context = (group or {}).get("input") or {}
        if not (allow_reviewed and continuity.is_experiment(group) and context.get("rules") == current
                and context.get("allow_experiment_phase_speedup") is True
                and any(m.get("index") == i for m in context.get("members", []))):
            missing.append(i)
    return missing


def reviewed_experiment_phase(manifest, group, observation):
    """Only the observed physical cut of a certified hygiene group has this speed policy."""
    window = playback.experiment_phase_window(observation)
    if not window or not continuity.is_experiment(group):
        return False
    context = group.get("input") or {}
    if (context.get("allow_experiment_phase_speedup") is not True
            or context.get("rules", {}).get("category") != "weipin"
            or (manifest is not None and rules_identity(manifest) != context["rules"])):
        return False
    return any((part.get("start_us"), part.get("end_us")) == window
               and part.get("experiment_phase") == observation["phase"]
               for member in context.get("members", []) for part in member["parts"])


def policy_prompt(manifest: dict, *, include_presentation: bool = True) -> str:
    policy = POLICY + "\n" + playback.PROMPT
    if include_presentation:
        policy += "\n" + presentation.PROMPT
        policy += "\n商品展示动作阶段策略：" + presentation.VERSION
    context = editorial_context(manifest)
    if context["category"] == "zhipin":
        policy += ("\n纸品按本句具体意思核对最终裁切。把口播中可以分别核验的规格和性能列为独立卖点。"
                   "层数、抽数看能读清的对应字样或可逐一数清的实物；口播说多包总抽数（如700抽）时，"
                   "同款单包包装可读整除该总数的单包抽数/PCS（如140PCS）可直接支持；"
                   "分别记录看清的数字。擦脸优先擦脸实拍，无擦脸画面时允许同款巾体擦拭手臂、手背或手部皮肤实拍替代。"
                   "原料百分比须能读到该比例对应的原料名称。多包陈列能支持囤货，看见五包只支持五包。"
                   "单张大小、厚度和柔软看展开的巾体、纸边或实际抚触；整包厚度只能说明包装。"
                   "湿水不易破要建立纸已湿，并看清提起或展开后纸仍完整；不掉毛絮要看揉搓及随后展开检查的结果。"
                   "相邻镜头的湿纸、干纸或不同次揉搓各按实际证据记录。开箱展示从箱盖让开剪到商品可辨认。")
    if context["category"] == "weipin":
        policy += ("\n裤型卫生巾按可见部位和动作分别判断：腰腹包覆或高腰看展开的腰头高度、前腹覆盖或试穿位置；"
                   "腰围弹力看两侧撑开腰头产生形变，宣称回弹还需看见松手回缩。"
                   "仅托举、折叠裤体、拉裆部或扯外袋不能证明腰围弹力。亲肤柔软可用清楚的巾体面层抚触、轻捏或贴肤展示，揉包装不能代替。")
    if context["category"] in {"zhipin", "weipin"}:
        policy += "\n本任务生效的品类制作与选镜合同（按口播含义适用，不能据此虚构画面）：\n" + json.dumps(
            context, ensure_ascii=False, sort_keys=True)
    feedback = str(manifest.get("revision_feedback") or "").strip()
    if feedback:
        policy += ("\n以下是旧稿的历史反馈，时间码属于旧稿；把它作为修订线索，"
                   "逐项对照当前文案和真实画面，不把反馈本身当画面证据：\n"
                   + json.dumps(feedback, ensure_ascii=False))
    return policy


def selection_mode(manifest: dict | None = None) -> str:
    value = str((manifest or {}).get("selection_mode") or
                os.environ.get("JY_SELECTION_MODE") or "ai_editor").strip().lower()
    if value not in {"ai_editor", "rule_then_ai", "legacy"}:
        raise ValueError("INVALID_SELECTION_MODE")
    return value


def selection_mode_facts(manifest: dict | None = None) -> dict:
    """Explain the actual selection policy without hiding a legacy override."""
    manifest = manifest or {}
    explicit = manifest.get("selection_mode")
    configured = os.environ.get("JY_SELECTION_MODE", "").strip()
    source = "manifest" if explicit else "env:JY_SELECTION_MODE" if configured else "default"
    try:
        mode = selection_mode(manifest)
    except ValueError as exc:
        return {"selection_mode": None, "selection_mode_source": source,
                "selection_configuration_error": str(exc)}
    warnings = []
    if source == "env:JY_SELECTION_MODE" and mode != "ai_editor":
        warnings.append("JY_SELECTION_MODE overrides the default ai_editor with " + mode)
    return {"selection_mode": mode, "selection_mode_source": source,
            "configuration_warnings": warnings}


def is_ai_segment(item: dict) -> bool:
    return item.get("selection_mode") == "ai_editor" or "ai_selection" in item


def _old_queue_reuse(manifest: dict) -> bool:
    selection = manifest.get("clip_selection_policy") or {}
    return (bool(manifest.get("record_id")) and isinstance(selection, dict)
            and selection.get("mode") == "script_driven_semantic_match")


def max_source_reuse(manifest: dict | None) -> int | None:
    """An explicit task limit counts physical cuts; a validated continuity group is one use."""
    m = manifest or {}
    raw = m.get("max_source_reuse")
    if raw is None:
        return None
    legacy = (selection_mode(m) == "legacy" or (m.get("source_reuse_policy") is None
              and (_old_queue_reuse(m) or m.get("recovery_stage"))))
    if legacy:
        try:
            return max(1, int(raw or 2))
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("MAX_SOURCE_REUSE_INVALID") from exc
    if type(raw) is int:
        value = raw
    elif type(raw) is float and math.isfinite(raw) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValueError("MAX_SOURCE_REUSE_INVALID")
    if value < 1:
        raise ValueError("MAX_SOURCE_REUSE_INVALID")
    return value


def source_reuse_limit(manifest: dict | None) -> int | None:
    """Old queue defaults and unversioned recovery retain their original AI behavior."""
    m = manifest or {}
    limit = max_source_reuse(m)
    policy = m.get("source_reuse_policy")
    if policy is not None and policy != "strict-v1":
        raise ValueError("SOURCE_REUSE_POLICY_INVALID")
    if policy == "strict-v1":
        return limit
    # Historical workers inserted exactly 2 even when no operator requested
    # a limit. A different explicit value in a fresh build still takes effect.
    if (_old_queue_reuse(m) and limit == 2) or m.get("recovery_stage"):
        return None
    return limit


def source_reuse_conflict_details(segments: list[dict], limit: int | None) -> list[tuple]:
    if limit is None:
        return []
    counts: dict[str, int] = {}
    groups: set[tuple[str, str]] = set()
    errors = []
    for position, segment in enumerate(segments, 1):
        original_index = segment.get("_source_reuse_index")
        index = original_index if type(original_index) is int and original_index > 0 else position
        for part_index, part in enumerate(segment.get("span_parts") or [segment], 1):
            source = str((part.get("ai_selection") or {}).get("video") or part.get("video") or "")
            if not source:
                return [("AI_EDITOR_SEQUENCE_RECEIPT_INVALID",)]
            source = os.path.normcase(str(Path(source).expanduser().resolve()))
            group = part.get("continuity_group") or segment.get("continuity_group")
            if group:
                group_key = (source, digest(group))
                if group_key in groups:
                    continue
                groups.add(group_key)
            counts[source] = counts.get(source, 0) + 1
            if counts[source] > limit:
                errors.append((f"AI_EDITOR_SOURCE_REUSE_LIMIT:{index}", source, part_index))
    return errors


def source_reuse_indices(segments: list[dict], source: str) -> list[int]:
    """Return original sentence positions using an already normalized source."""
    indices = []
    for index, segment in enumerate(segments, 1):
        for part in segment.get("span_parts") or [segment]:
            path = str((part.get("ai_selection") or {}).get("video") or part.get("video") or "")
            if path and os.path.normcase(str(Path(path).expanduser().resolve())) == source:
                indices.append(index)
                break
    return indices


def sequence_conflict_details(segments: list[dict], *, source_reuse_limit: int | None = None,
                              ai_only: bool = False) -> list[tuple]:
    """Identify exact conflicting parts/windows so a repair cannot swap one conflict for another."""
    errors: list[tuple] = []
    used: list[tuple[str, str, int, int, int, int, bool]] = []
    for index, segment in enumerate(segments, 1):
        if ai_only and not is_ai_segment(segment):
            continue
        for part_index, part in enumerate(segment.get("span_parts") or [segment], 1):
            receipt = part.get("ai_selection") or {}
            source = str(receipt.get("video") or part.get("video") or "")
            source_path = os.path.normcase(os.path.normpath(source))
            sha = str((receipt.get("catalog_reference") or {}).get("source_sha256") or "").lower()
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                sha = ""
            window = receipt.get("window_us") or {}
            try:
                start, end = int(window["start"]), int(window["end"])
            except (KeyError, TypeError, ValueError):
                return [("AI_EDITOR_SEQUENCE_RECEIPT_INVALID",)]
            sensitive = receipt.get("time_sensitive") is True
            for old_path, old_sha, previous, previous_part, a, b, was_sensitive in used:
                if source_path != old_path and not (sha and sha == old_sha):
                    continue
                scarce_reuse = (receipt.get("sentence_kind") == "selling_point"
                                and bool(receipt.get("scarce_reuse_reason"))
                                and not (sensitive and was_sensitive and index <= previous + 1))
                detail = ("sha256:" + sha if sha and sha == old_sha else source_path,
                          previous_part, part_index, a, b, start, end)
                if min(end, b) - max(start, a) > SOURCE_WINDOW_TOLERANCE_US and not scarce_reuse:
                    errors.append((f"AI_EDITOR_REPEATED_SOURCE_WINDOW:{previous}:{index}", *detail))
                if sensitive and was_sensitive and index <= previous + 1 and start < a - SOURCE_WINDOW_TOLERANCE_US:
                    errors.append((f"AI_EDITOR_EXPERIMENT_TIME_REVERSED:{previous}:{index}", *detail))
            used.append((source_path, sha, index, part_index, start, end, sensitive))
    return errors + source_reuse_conflict_details(segments, source_reuse_limit)


def sequence_errors_all(segments: list[dict], *, manifest: dict | None = None, ai_only: bool = False) -> list[str]:
    return continuity.sequence_errors(segments) + [detail[0] for detail in sequence_conflict_details(
        segments, source_reuse_limit=source_reuse_limit(manifest), ai_only=ai_only)]


def sequence_errors(segments: list[dict], *, manifest: dict | None = None, ai_only: bool = False) -> list[str]:
    """Preserve the public first-error contract."""
    return sequence_errors_all(segments, manifest=manifest, ai_only=ai_only)[:1]


def _window(item: dict) -> dict[str, int]:
    solution = item.get("window_solution") or {}
    if solution:
        return {"start": int(solution.get("source_start_us", round(float(solution.get("source_start", 0)) * 1_000_000))),
                "end": int(solution.get("source_end_us", round(float(solution.get("source_end", 0)) * 1_000_000)))}
    start = round(float(item.get("source_start", item.get("in", 0))) * 1_000_000)
    end = round(float(item.get("source_end", float(item.get("source_start", 0)) +
                               float(item.get("duration", 0)))) * 1_000_000)
    return {"start": start, "end": end}


def make_receipt(segment: dict, *, index: int, sentence: dict, observation: dict,
                 source_identity: dict, identity: dict, task_speed_cap: float | None = None) -> dict:
    """Record the actual observation and solved cut without a self-signature."""
    receipt = {
        "schema": RECEIPT_SCHEMA, "policy_version": POLICY_VERSION,
        "index": index, "text": str(segment.get("text") or ""),
        "sentence_kind": sentence["kind"], "selling_points": sentence.get("selling_points", []),
        "basis": observation["basis"], "observation": observation["observation"],
        "reason": observation["reason"], "confidence": observation["confidence"],
        "time_sensitive": observation["time_sensitive"],
        "supported_point_ids": observation.get("supported_point_ids", []),
        "scarce_reuse_reason": observation.get("scarce_reuse_reason", ""),
        "video": str(segment["video"]), "shot_id": segment["temporary_shot_id"],
        "source_identity": source_identity, "window_us": _window(segment),
        "playback_policy_version": playback.VERSION,
        "playback_observation": observation.get("playback_observation"),
        "presentation_observation": copy.deepcopy(segment.get("presentation_observation")),
        "continuity_group": segment.get("continuity_group"),
        "action_completeness_scope": segment.get("action_completeness_scope"),
        "video_speed": segment.get("video_speed"),
        "speed_range_override": segment.get("speed_range_override"),
        "preferred_speed": segment.get("preferred_speed", 1.0),
        "scene_ids": observation.get("scene_ids", []), "sentence_scene_ids": sentence.get("scene_ids", []),
        "evidence_intervals_us": observation["evidence_intervals_us"],
        "identity": identity, "judgment": "matched",
    }
    if sentence.get("experiment_role") in {"absorption", "rewet"}:
        receipt["experiment_role"] = sentence["experiment_role"]
    if task_speed_cap is not None:
        receipt["task_absorb_speed_cap"] = task_speed_cap
    if segment.get('sentence_fit_required'):
        receipt['sentence_fit']={'ok':observation.get('sentence_fit'),
            'claim':observation.get('sentence_fit_claim'),'observation':observation.get('sentence_observation')}
    return receipt


def catalog_cut_matches(part, candidate, catalog_id):
    """Verify the selected facts against the archived input table."""
    receipt = part.get("ai_selection") or {}
    ref = receipt.get("catalog_reference") or {}
    facts = {f"{candidate['shot_id']}/{i}": fact for i, fact in enumerate(candidate["facts"], 1)}
    return (receipt.get("basis") == "catalog_window" and ref.get("catalog_id") == catalog_id
            and receipt.get("source_identity") == candidate["source_identity"]
            and ref.get("source_sha256") == candidate["source_sha256"]
            and bool(ref.get("facts")) and all(isinstance(f, dict) and facts.get(f.get("id"))
                == {k: v for k, v in f.items() if k != "id"} for f in ref["facts"]))


def _preview_illustration_projection(segment, manifest):
    """Validate the display receipt without turning its missing claims into proof."""
    if not isinstance(segment, dict) or not isinstance(manifest, dict):
        return None
    receipt = segment.get("ai_selection")
    if not isinstance(receipt, dict):
        return None
    mode = str(manifest.get("delivery_mode") or "").strip().lower()
    points = segment.get("selling_points")
    if (mode not in {"preview", "preview_only", "预览"} or segment.get("preview_only") is not True
            or segment.get("visual_role") != "illustration" or receipt.get("judgment") != "illustration"
            or receipt.get("sentence_kind") != "selling_point" or segment.get("sentence_kind") != "selling_point"
            or not isinstance(points, list) or not points or segment.get("uncovered_selling_points") != points
            or receipt.get("selling_points") != points or receipt.get("supported_point_ids")):
        return None
    projection = copy.deepcopy(segment)
    parts = projection.get("span_parts") if projection.get("multi_shot") else [projection]
    if not isinstance(parts, list) or not parts:
        return None
    for part in parts:
        part_receipt = part.get("ai_selection") if isinstance(part, dict) else None
        if (not isinstance(part_receipt, dict) or part_receipt.get("judgment") != "illustration"
                or part_receipt.get("sentence_kind") != "selling_point"
                or part_receipt.get("supported_point_ids") or part.get("visual_role") != "illustration"):
            return None
        part_receipt.update(judgment="matched", sentence_kind="product_intro", selling_points=[], supported_point_ids=[])
    projection.update(sentence_kind="product_intro", selling_points=[], uncovered_selling_points=[])
    projection["ai_selection"].update(judgment="matched", sentence_kind="product_intro",
                                       selling_points=[], supported_point_ids=[])
    return projection


def validate_preview_illustration_receipt(segment: dict, *, index: int | None = None,
                                           verify_source: bool = False, manifest: dict | None = None) -> dict:
    """Check an explicitly preview-only illustration without approving its claims.

    Catalog membership must still be checked with ``catalog_cut_matches``; this
    validates the receipt and, when requested, the source identity and hash.
    """
    projection = _preview_illustration_projection(segment, manifest)
    if projection is None:
        return {"ok": False, "reasons": ["PREVIEW_ILLUSTRATION_INVALID"]}
    return validate_segment_receipt(projection, index=index, verify_source=verify_source, manifest=manifest)


def has_context_evidence(segments: list[dict]) -> bool:
    """Identify new context-bearing receipts without changing legacy receipts."""
    return isinstance(segments, list) and any(
        isinstance(row, dict) and isinstance(row.get("ai_selection"), dict)
        and ("context_evidence" in row["ai_selection"]
             or row["ai_selection"].get("support_type") == "context")
        for row in segments)


def validate_context_evidence(segments: list[dict], table: dict, *, manifest: dict | None = None,
                              placed_cuts: dict | None = None) -> dict:
    """Bind optional adjacent-sentence references to the cuts actually selected.

    A context reference is not new pixel evidence: it can only name facts that
    a neighboring sentence already selected in this catalog and retained in a
    physical cut. Explicit sentence indices avoid treating a missing sentence
    as if it were adjacent. Historical selections without this field are left
    unchanged.
    """
    if not isinstance(segments, list):
        return {"ok": False, "reasons": ["CONTEXT_EVIDENCE_SEGMENTS_INVALID"]}
    owners = []
    for row in segments:
        selection = row.get("ai_selection") if isinstance(row, dict) else None
        if not isinstance(selection, dict):
            continue
        if (selection.get("support_type") == "context"
                and ("context_evidence" not in selection or selection["context_evidence"] == [])):
            return {"ok": False, "reasons": [f"CONTEXT_EVIDENCE_REQUIRED:{row.get('index')}"]}
        if "context_evidence" in selection:
            owners.append((row, selection["context_evidence"]))
    if not owners:
        return {"ok": True, "reasons": []}

    try:
        from .vision import window_catalog
        window_catalog.validate(table)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return {"ok": False, "reasons": ["CONTEXT_EVIDENCE_CATALOG_INVALID"]}
    catalog_id = table["catalog_id"]
    if (manifest is not None and not isinstance(manifest, dict)) or not isinstance(table.get("product", {}), dict):
        return {"ok": False, "reasons": ["CONTEXT_EVIDENCE_SCOPE_MISMATCH"]}
    if manifest is not None and (
            ("catalog_id" in manifest and manifest["catalog_id"] != catalog_id)
            or any(manifest.get(k) and manifest[k] != table.get("product", {}).get(k)
                   for k in ("product", "sku", "product_id", "product_key"))):
        return {"ok": False, "reasons": ["CONTEXT_EVIDENCE_SCOPE_MISMATCH"]}

    by_index = {}
    previous = 0
    for row in segments:
        if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] <= previous:
            return {"ok": False, "reasons": ["CONTEXT_EVIDENCE_INDEX_INVALID"]}
        previous = row["index"]
        by_index[previous] = row
    candidates = {row["shot_id"]: row for row in table["shots"]}
    checked = {}

    def selected_facts(index):
        if index in checked:
            return checked[index]
        segment = by_index.get(index)
        if not isinstance(segment, dict):
            checked[index] = None
            return None
        receipt = segment.get("ai_selection") or {}
        marked = (segment.get("preview_only") is True or segment.get("visual_role") == "illustration"
                  or (isinstance(receipt, dict) and receipt.get("judgment") == "illustration"))
        receipt_check = (validate_preview_illustration_receipt(segment, index=index, manifest=manifest)
                         if marked else validate_segment_receipt(segment, index=index, manifest=manifest))
        if not receipt_check["ok"]:
            checked[index] = None
            return None
        parts = segment.get("span_parts") if segment.get("multi_shot") else [segment]
        if not isinstance(parts, list) or not parts:
            checked[index] = None
            return None
        selected = {}
        try:
            actual_parts = placed_cuts.get(index) if isinstance(placed_cuts, dict) else None
            if placed_cuts is not None and (not isinstance(actual_parts, list) or len(actual_parts) != len(parts)):
                checked[index] = None
                return None
            for part_no, part in enumerate(parts):
                shot_id = part.get("shot_id") or part.get("temporary_shot_id")
                candidate = candidates.get(shot_id)
                if (not candidate or candidate.get("status") != "ready_for_matching"
                        or part.get("video") != candidate.get("video")
                        or not catalog_cut_matches(part, candidate, catalog_id)):
                    checked[index] = None
                    return None
                window = _window(part)
                lower = round(float(candidate["source_start"]) * 1e6)
                upper = round(float(candidate["source_end"]) * 1e6)
                if not lower <= window["start"] < window["end"] <= upper:
                    checked[index] = None
                    return None
                actual = actual_parts[part_no] if actual_parts is not None else None
                if actual is not None:
                    if (not isinstance(actual, dict) or actual.get("shot_id") != shot_id
                            or os.path.normcase(os.path.abspath(str(actual.get("video") or "")))
                               != os.path.normcase(os.path.abspath(str(candidate["video"])))
                            or type(actual.get("start_us")) is not int or type(actual.get("end_us")) is not int
                            or not lower <= actual["start_us"] < actual["end_us"] <= upper):
                        checked[index] = None
                        return None
                receipt = part["ai_selection"]
                for fact, interval in zip(receipt["catalog_reference"]["facts"], receipt["evidence_intervals_us"]):
                    if not window["start"] <= fact["start_us"] <= fact["last_frame_us"] < fact["end_us"] <= window["end"]:
                        checked[index] = None
                        return None
                    if actual is not None and not actual["start_us"] <= interval["start"] < interval["end"] <= actual["end_us"]:
                        # Only facts that survived placement can be borrowed.
                        # Other trimmed facts are handled by the ordinary
                        # per-sentence final-evidence gate.
                        continue
                    selected[fact["id"]] = fact
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            checked[index] = None
            return None
        checked[index] = selected
        return selected

    reasons = []
    for owner, dependencies in owners:
        index = owner["index"]
        if not isinstance(dependencies, list):
            reasons.append(f"CONTEXT_EVIDENCE_FORMAT_INVALID:{index}")
            continue
        if selected_facts(index) is None:
            reasons.append(f"CONTEXT_EVIDENCE_OWNER_INVALID:{index}")
            continue
        for dependency in dependencies:
            if not isinstance(dependency, dict) or type(dependency.get("index")) is not int:
                reasons.append(f"CONTEXT_EVIDENCE_FORMAT_INVALID:{index}")
                continue
            neighbor = dependency["index"]
            ids = dependency.get("fact_ids")
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(fid, str) or not fid.strip() for fid in ids)):
                reasons.append(f"CONTEXT_EVIDENCE_FORMAT_INVALID:{index}")
            elif abs(neighbor - index) != 1:
                reasons.append(f"CONTEXT_EVIDENCE_NOT_ADJACENT:{index}:{neighbor}")
            else:
                selected = selected_facts(neighbor)
                if selected is None:
                    reasons.append(f"CONTEXT_EVIDENCE_TARGET_INVALID:{index}:{neighbor}")
                elif any(fid not in selected for fid in ids):
                    reasons.append(f"CONTEXT_EVIDENCE_FACT_NOT_SELECTED:{index}:{neighbor}")
    return {"ok": not reasons, "reasons": reasons}


def validate_segment_receipt(item: dict, *, text: str | None = None,
                             index: int | None = None, verify_source: bool = False,
                             manifest: dict | None = None) -> dict:
    reasons: list[str] = []
    receipt = item.get("ai_selection")
    if not isinstance(receipt, dict):
        return {"ok": False, "reasons": ["AI_SELECTION_RECEIPT_MISSING"]}
    try:
        reasons.extend(continuity.member_errors(item, index if index is not None else receipt.get("index")))
        reasons.extend(presentation.group_errors(item.get("continuity_group")))
        if item.get("continuity_group") and manifest is not None:
            context = item["continuity_group"]["input"]
            if (context.get("product") != manifest.get("product") or context.get("category") != manifest.get("category")
                    or context.get("rules") != rules_identity(manifest)):
                reasons.append("CONTINUITY_INPUT_CHANGED")
        if receipt.get("schema") != RECEIPT_SCHEMA or receipt.get("policy_version") != POLICY_VERSION:
            reasons.append("AI_SELECTION_CONTRACT_MISMATCH")
        if receipt.get("judgment") != "matched" or receipt.get("sentence_kind") not in KINDS:
            reasons.append("AI_SELECTION_NOT_MATCHED")
        if receipt.get("basis") == "catalog_window":
            ref = receipt.get("catalog_reference") or {}
            facts = ref.get("facts") or []
            observed = receipt.get("evidence_intervals_us") or []
            if (not ref.get("catalog_id") or ref["catalog_id"] != (receipt.get("identity") or {}).get("catalog_id")
                    or (manifest is not None and manifest.get("catalog_id", ref["catalog_id"]) != ref["catalog_id"])
                    or not ref.get("source_sha256") or not facts or len(facts) != len(observed)
                    or any(not f["id"].startswith(str(receipt.get("shot_id")) + "/")
                           or not v["start"] == f["start_us"] <= f["last_frame_us"] < f["end_us"] <= v["end"]
                           for f,v in zip(facts, observed))):
                reasons.append("CATALOG_REFERENCE_INVALID")
        elif receipt.get("basis") not in BASES:
            reasons.append("AI_SELECTION_BASIS_INVALID")
        if receipt.get("text") != str(text if text is not None else item.get("text") or ""):
            reasons.append("AI_SELECTION_TEXT_CHANGED")
        if item.get('sentence_fit_required') or 'sentence_fit' in receipt:
            fit=receipt.get('sentence_fit')
            if (item.get('sentence_fit_required') is not True or not isinstance(fit,dict)
                    or fit.get('ok') is not True or fit.get('claim') != receipt.get('text')
                    or not isinstance(fit.get('observation'),str) or not fit['observation'].strip()):
                reasons.append('AI_SELECTION_SENTENCE_FIT_UNOBSERVED')
        if index is not None and receipt.get("index") != index:
            reasons.append("AI_SELECTION_INDEX_CHANGED")
        if receipt.get("video") != str(item.get("video") or "") or receipt.get("shot_id") != item.get("temporary_shot_id"):
            reasons.append("AI_SELECTION_SOURCE_CHANGED")
        if receipt.get("window_us") != _window(item):
            reasons.append("AI_SELECTION_WINDOW_CHANGED")
        speed = item.get("video_speed")
        bounds = item.get("speed_range_override")
        if (type(speed) not in (int, float) or not math.isfinite(speed)
                or not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in bounds)
                or not 0 < bounds[0] <= speed <= bounds[1]):
            reasons.append("AI_SELECTION_SPEED_INVALID")
        window = _window(item)
        target_seconds = (item.get("window_solution") or {}).get("segment_s", item.get("segment_s", 0))
        target = item.get("segment_us") or round(float(target_seconds) * 1e6)
        # Older receipts may omit target duration; their declared speed is still
        # revalidated, and the writer independently checks final audio timing.
        if not target and type(speed) in (int, float) and math.isfinite(speed) and speed > 0:
            target = round((window["end"] - window["start"]) / speed)
        # The parent of a multi-shot sentence summarizes semantic coverage;
        # playback belongs to each physical part, checked recursively below.
        recorded_cap = playback.task_absorb_speed_cap({"max_absorb_demo_speed": receipt.get("task_absorb_speed_cap")})
        phase = receipt.get("playback_observation") or {}
        phase_allowed = reviewed_experiment_phase(manifest, receipt.get("continuity_group"), phase)
        current_cap = None if phase_allowed else playback.task_absorb_speed_cap(manifest)
        if recorded_cap is not None and manifest is not None and current_cap != recorded_cap:
            reasons.append("AI_SELECTION_TASK_SPEED_LIMIT_CHANGED")
        cap = min(recorded_cap, current_cap) if recorded_cap is not None and current_cap is not None else (
            recorded_cap if recorded_cap is not None else current_cap)
        problems = [] if item.get("multi_shot") else playback.conflicts(
            start_us=window["start"], end_us=window["end"], target_us=target, speed=speed,
            time_sensitive=receipt.get("time_sensitive"), observation=receipt.get("playback_observation"),
            task_speed_cap=cap, index=index)
        reasons.extend(p["code"] for p in problems)
        if item.get("playback_observation") != receipt.get("playback_observation"):
            reasons.append("PLAYBACK_OBSERVATION_CHANGED")
        if isinstance(phase, dict) and phase.get("kind") == "experiment_phase" and not phase_allowed:
            reasons.append("EXPERIMENT_SPEED_AUTHORIZATION_MISSING")
        if item.get("presentation_observation") != receipt.get("presentation_observation"):
            reasons.append("PRESENTATION_OBSERVATION_CHANGED")
        if not item.get("multi_shot"):
            reasons.extend(presentation.cut_errors(receipt.get("presentation_observation"),
                window["start"], window["end"]))
        if receipt.get("video_speed") != speed or receipt.get("speed_range_override") != bounds:
            reasons.append("AI_SELECTION_SPEED_CHANGED")
        preferred = item.get("preferred_speed", 1.0)
        if (type(preferred) not in (int, float) or not math.isfinite(preferred) or preferred <= 0
                or receipt.get("preferred_speed") != preferred):
            reasons.append("AI_SELECTION_SPEED_PREFERENCE_CHANGED")
        for key in ("source_start", "source_end", "duration"):
            value = item.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (key == "duration" and value <= 0):
                reasons.append("AI_SELECTION_PLACEMENT_INVALID")
                break
        if abs(round(float(item.get("duration", 0)) * 1e6) - (_window(item)["end"] - _window(item)["start"])) > 2:
            reasons.append("AI_SELECTION_DURATION_CHANGED")
        if (abs(round(float(item.get("source_start", 0)) * 1e6) - _window(item)["start"]) > 2
                or (item.get("source_end") is not None and abs(round(float(item["source_end"]) * 1e6) - _window(item)["end"]) > 2)):
            reasons.append("AI_SELECTION_PLACEMENT_CHANGED")
        if type(receipt.get("time_sensitive")) is not bool:
            reasons.append("AI_SELECTION_TIME_POLICY_MISSING")
        if item.get("sentence_kind", receipt.get("sentence_kind")) != receipt.get("sentence_kind"):
            reasons.append("AI_SELECTION_PURPOSE_CHANGED")
        if item.get("multi_shot"):
            parts = item.get("span_parts")
            if not isinstance(parts, list) or len(parts) < 2:
                reasons.append("AI_SELECTION_PARTS_CHANGED")
            else:
                for part in parts:
                    check = validate_segment_receipt({**part, "text": item.get("text"),
                        "temporary_shot_id": part.get("shot_id"), "window_solution": part},
                        text=text, index=index, verify_source=verify_source, manifest=manifest)
                    reasons.extend(check["reasons"])
        confidence = receipt.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not .6 <= confidence <= 1:
            reasons.append("AI_SELECTION_CONFIDENCE_INVALID")
        if not all(isinstance(receipt.get(k), str) and receipt[k].strip() for k in ("observation", "reason")):
            reasons.append("AI_SELECTION_OBSERVATION_MISSING")
        identity = receipt.get("identity") or {}
        if not identity.get("model"):
            reasons.append("AI_SELECTION_IDENTITY_MISSING")
        recorded_rules = identity.get("editorial_rules")
        context_manifest = manifest if manifest is not None else {"category": (recorded_rules or {}).get("category")}
        if not isinstance(recorded_rules, dict) or {k: recorded_rules.get(k) for k in ("category", "versions")} != rules_identity(context_manifest):
            reasons.append("AI_SELECTION_RULES_CHANGED")
        scenes = editorial_context(context_manifest)["rules"].get("semantic_contracts", [])
        known_scenes = {scene["id"] for scene in scenes}
        if any(not isinstance(receipt.get(key), list) or any(sid not in known_scenes for sid in receipt[key])
               for key in ("scene_ids", "sentence_scene_ids")):
            reasons.append("AI_SELECTION_SCENE_INVALID")
        common = set(receipt.get("scene_ids", [])) & set(receipt.get("sentence_scene_ids", []))
        expected_speed = max((float(scene.get("preferred_speed", 1)) for scene in scenes if scene["id"] in common), default=1.0)
        if preferred != expected_speed:
            reasons.append("AI_SELECTION_SCENE_PREFERENCE_CHANGED")
        points = receipt.get("selling_points")
        if not isinstance(points, list):
            reasons.append("AI_SELECTION_POINTS_INVALID")
        elif receipt.get("sentence_kind") == "selling_point":
            required = {p["id"] for p in points if isinstance(p, dict) and p.get("id") and p.get("text")}
            supported = set(receipt.get("supported_point_ids") or [])
            if (len(required) != len(points) or not required or not supported <= required
                    or not points_supported(required, supported)):
                reasons.append("AI_SELECTION_POINTS_UNCOVERED")
            if item.get("selling_points", points) != points:
                reasons.append("AI_SELECTION_POINTS_CHANGED")
            missing = [p for p in points if p["id"] not in supported]
            if item.get("uncovered_selling_points", []) != missing:
                reasons.append("AI_SELECTION_COVERAGE_CHANGED")
        intervals = receipt.get("evidence_intervals_us")
        window = _window(item)
        if not isinstance(intervals, list) or not intervals:
            reasons.append("AI_SELECTION_EVIDENCE_MISSING")
        else:
            for ev in intervals:
                if (not isinstance(ev, dict) or any(type(ev.get(k)) is not int for k in ("start", "end"))
                        or not window["start"] <= ev["start"] < ev["end"] <= window["end"]):
                    reasons.append("AI_SELECTION_EVIDENCE_CUT_AWAY")
                    break
        if window["start"] < 0 or window["end"] <= window["start"]:
            reasons.append("AI_SELECTION_WINDOW_INVALID")
        if verify_source and receipt.get("basis") == "catalog_window":
            if __package__:
                from .vision.evidence_store import identity as hash_source
            else:
                hash_source = file_sha256
            if hash_source(item["video"]) != receipt["catalog_reference"].get("source_sha256"):
                reasons.append("CATALOG_SOURCE_CONTENT_CHANGED")
        if verify_source and source_identity(item["video"]) != receipt.get("source_identity"):
            reasons.append("AI_SELECTION_SOURCE_CONTENT_CHANGED")
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        reasons.append("AI_SELECTION_RECEIPT_INVALID")
    return {"ok": not reasons, "reasons": reasons}
