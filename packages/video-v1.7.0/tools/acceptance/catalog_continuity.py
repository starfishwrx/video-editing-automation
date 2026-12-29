from __future__ import annotations

import json
import math
import os
import re
import subprocess
from pathlib import Path

from orchestrator import rulepack
from orchestrator.policy import continuity, sentence_visuals


def validate_scene_boundaries(task, current):
    enabled = task.get("cue_aligned_scene_changes", False)
    if type(enabled) is not bool:
        raise ValueError("CUE_SCENE_POLICY_INVALID")
    if not enabled:
        return
    boundaries = {cue[key] for cue in current["sentences"] for key in ("start", "end")}
    for left, right in zip(current["cuts"], current["cuts"][1:]):
        continuous = (left["sha256"] == right["sha256"]
                      and abs(left["source_end"] - right["source_start"]) <= 2_000
                      and abs(left["end"] - right["start"]) <= 2_000)
        if not continuous and not any(abs(right["start"] - point) <= 2_000 for point in boundaries):
            raise ValueError("SCENE_CHANGE_INSIDE_NARRATION_CUE")


def _verified_recovery(qc, directory, prompt):
    """Read an independently completed observation without reopening a spent ledger."""
    archive = os.environ.get("JY_CATALOG_VERIFIED_PLAN_ROOT")
    if not archive or not (directory / "plan.call.json").is_file():
        return None
    old = qc._read(directory / "plan.call.json")
    history = old.get("history") or []
    if (old.get("status") != "failed" or old.get("attempts") != 2 or len(history) != 2
            or old.get("attempt_limit") != 2
            or not all(r.get("http_status") == 200 and r.get("error_code") == "SCHEMA_INVALID" for r in history)):
        return None
    other = Path(archive) / directory.name
    if not (other / "plan.call.json").is_file():
        return None
    prior = qc._read(directory / "plan.request.json")
    recovered = qc._read(other / "plan.call.json")
    if (prior != qc._read(other / "plan.request.json") or prior.get("prompt") != prompt
            or prior.get("json_mode") is not True or old.get("identity") != recovered.get("identity")
            or recovered.get("attempt_limit") != 2 or recovered.get("attempts") not in (1, 2)
            or recovered["attempts"] != len(recovered.get("history", []))):
        raise ValueError("CONTINUITY_RECOVERY_MISMATCH")
    return qc._verify_call(other, "plan", expected_prompt=prompt, expected_media=None, expected_kind="text")


def _candidate_prompt(cues, experiments, lines):
    # Escaped line breaks are part of the observed request. Keep them byte-stable.
    reserved = {i for group in experiments for i in group}
    choices = [list(range(i, i + size)) for i in range(1, len(cues))
               for size in (2, 3) if i + size <= len(cues) + 1 and not reserved.intersection(range(i, i + size))]
    return (continuity.EDITORIAL_GROUPS.replace("单句可保留。", "单句不列入 groups。")
            + "\\n硬性格式要求。每个 indices 原样复制下面一个合法数组。"
            "不允许只选一句、跨过实验、写区间端点省略中间句、重复使用编号或输出空动作。"
            "只选有动作推进的相邻组，按首句递增。相邻组不能共享同一句。无合适组则 groups 为空数组。"
            + "\\n可选数组：" + json.dumps(choices, separators=(",", ":"))
            + "\\n已按专门实验处理的句号：" + json.dumps(experiments)
            + "\\n原文：" + json.dumps(lines, ensure_ascii=False))


def _verified_candidate(qc, directory, original, prompt, cues):
    """Optional, read-only second opinion for an exhausted legacy plan, bound to both prompts."""
    archive = os.environ.get("JY_CATALOG_VERIFIED_PLAN_ROOT")
    if not archive or not (directory / "plan.call.json").is_file():
        return None
    peer = Path(archive) / ("continuity-" + qc._digest([qc.MODEL, prompt]))
    if not (peer / "plan.call.json").is_file():
        return None
    old = qc._read(directory / "plan.call.json")
    if (old.get("status") != "failed" or old.get("attempts") != 2 or old.get("attempt_limit") != 2
            or len(old.get("history", [])) != 2
            or not all(r.get("http_status") == 200 and r.get("error_code") == "SCHEMA_INVALID"
                       for r in old["history"])):
        return None
    request = qc._read(directory / "plan.request.json")
    revised = qc._read(peer / "plan.request.json")
    call = qc._read(peer / "plan.call.json")
    body = qc._body("text", original, b"")
    body["response_format"] = {"type": "json_object"}
    if (request.get("prompt") != original or request.get("json_mode") is not True
            or request.get("kind") != "text" or request.get("model") != qc.MODEL
            or revised != dict(request, prompt=prompt)
            or old["identity"] != qc.vision_client._identity(request["endpoint"] + "/chat/completions", body)
            or call.get("attempt_limit") != 2 or call.get("attempts") not in (1, 2)
            or call["attempts"] != len(call.get("history", []))):
        raise ValueError("CONTINUITY_CANDIDATE_MISMATCH")
    answer = qc._verify_call(peer, "plan", expected_prompt=prompt, expected_media=None, expected_kind="text")
    continuity.editorial_groups(answer, len(cues))
    return answer


def planned(task, current, experiments, cache, *, verify=False):
    from . import catalog_cut_qc as qc

    cues = current["sentences"]
    category = rulepack.detect_category(task)[0]
    explicit_paper = category == rulepack.CATEGORY_ZHIPIN and "editorial_groups" in task
    if (category != rulepack.CATEGORY_WEIPIN and not explicit_paper) or len(cues) < 2:
        return []
    if "editorial_groups" in task:
        answer = {"groups": task["editorial_groups"]}
    else:
        lines = [{"index": cue["index"], "text": cue["text"]} for cue in cues]
        prompt = (continuity.EDITORIAL_GROUPS + "\n已按专门实验处理的句号：" + json.dumps(experiments)
                  + "\n原文：" + json.dumps(lines, ensure_ascii=False))
        directory = cache / ("continuity-" + qc._digest([qc.MODEL, prompt]))
        original = prompt
        # A live or spent ledger always keeps its original prompt and cap.
        # Only genuinely new plans may adopt the enumerated format.
        if not any((directory / f).exists() for f in ("plan.call.json", "plan.request.json", "plan.json")):
            prompt = _candidate_prompt(cues, experiments, lines)
            directory = cache / ("continuity-" + qc._digest([qc.MODEL, prompt]))
        recovered = _verified_recovery(qc, directory, prompt)
        if recovered is None and original == prompt:
            recovered = _verified_candidate(qc, directory, original, _candidate_prompt(cues, experiments, lines), cues)
        if recovered is not None:
            answer = recovered
        elif verify:
            answer = qc._verify_call(directory, "plan", expected_prompt=prompt, expected_media=None, expected_kind="text")
        else:
            directory.mkdir(parents=True, exist_ok=True)
            def valid(value):
                try:
                    continuity.editorial_groups(value, len(cues))
                    return True
                except continuity.GroupShapeError as exc:
                    # Do not echo model text or change the request key/attempt budget.
                    raise qc.vision_client.ResponseShapeError(
                        f"{exc} {exc.hint} 每组仅列连续的2或3句，组间不得重复，不单列单句，"
                        "保留所有有效普通组，实验组另验。无普通组时 groups 为 []。"
                    ) from None
            answer = qc._call(directory, "plan", None, prompt, "text", valid, json_mode=True)
    occupied = {index for group in experiments for index in group}
    return [g for g in continuity.editorial_groups(answer, len(cues)) if not occupied.intersection(g["indices"])]


def scopes(task, current, groups, roles=()):
    from . import catalog_cut_qc as qc

    result = []
    for group in groups:
        item = qc._scope(task, current, group["indices"], "continuity")
        item["continuity_protocol"] = "ordinary-narration-v4"
        if task.get("cue_aligned_scene_changes") is True:
            item["continuity_protocol"] = "ordinary-narration-cue-onset-v2"
            item["cue_aligned_scene_changes"] = True
        item["action"] = group["action"]
        item["members"] = []
        for index in group["indices"]:
            cue = current["sentences"][index - 1]
            member = {"index": index, "text": cue["text"],
                      "start_s": (cue["start"] - item["start"]) / 1e6,
                      "end_s": (cue["end"] - item["start"]) / 1e6}
            approval = sentence_visuals.approved(task, index, cue["text"])
            if approval:
                member["approved_visual"] = approval["show"]
            elif roles and roles[index - 1].get("visual_targets"):
                member["suggested_visuals"] = [target["show"] for target in roles[index - 1]["visual_targets"]]
            item["members"].append(member)
        if rulepack.detect_category(task)[0] == rulepack.CATEGORY_WEIPIN:
            prices = [m["index"] for m in item["members"]
                      if "approved_visual" not in m and _price_question(m["text"])]
            if prices:
                item["price_question_indices"] = prices
            if _subjective_reaction(item["members"][-1], item["action"]):
                item["reaction_index"] = item["members"][-1]["index"]
                # Preserve the planner receipt. Do not feed its invented acting directions to the reviewer.
                item["action"] = ("逐句核对原话中的实物和明确操作，观察同款组合展示怎样承接末句评价。"
                                  if re.search(r"划算|合算|实惠", item["members"][-1]["text"]) else
                                  "逐句核对可辨巾体及原话明确的操作，观察巾体材质细节或接触动作如何承接末句感受。")
            context = _subjective_offer(item["members"])
            if context:
                item["price_context"] = context
                # A proposed editorial action cannot introduce a price assertion.
                item["action"] = ("先看同款单包展示，再看组合产品陈列、数量和摆放推进。"
                                  "中间句的包数和总量必须分别核实。没有报价，勿要求价签、表情或实体店镜头。")
            last = item["members"][-1]
            if ("approved_visual" not in last and not last.get("suggested_visuals")
                    and re.fullmatch(r"(?:品质|质量)(?:真|很|确实|真的)?(?:好|不错|靠谱)[。！]?", last["text"].strip())
                    and re.search(r"拉远|全貌|全景|远景|整体平铺|整体平整", item["action"])):
                item["quality_summary_index"] = last["index"]
        if qc._rapid_release(item):
            item["continuity_protocol"] = "ordinary-narration-release-v1"
        result.append(item)
    return result


def _subjective_reaction(member, action):
    if ("approved_visual" in member or member.get("suggested_visuals")
            or not re.search(r"表情|皱眉|情绪|撇嘴|不适感|拉扯衣物", action)):
        return False
    return bool(re.fullmatch(
        r"(?:(?:真是|简直|真的|太|太过|特别|很)?(?:划算|实惠|合算)(?:到姥姥家|到家|极|得很)?了?"
        r"|(?:以往|以前|之前|过去)(?:用|穿|垫)?(?:的)?(?:卫生巾|姨妈巾|安睡裤)?(?:总是|总|会|很)?"
        r"(?:闷得慌|闷热|闷|[粘黏]糊糊|[粘黏]腻){1,2}的?)[！。]?", member["text"].strip()))


def _subjective_offer(members):
    if len(members) != 3 or any("approved_visual" in m for m in members):
        return None
    first, offer, question = members
    if (first.get("suggested_visuals") or question.get("suggested_visuals")
            or not _price_question(question["text"])):
        return None
    if not re.fullmatch(r"(?:平时|以前)?(?:线下|店里|超市)?(?:一|单|1)包(?:太|好)?贵(?:的|得)?"
                        r"(?:我)?(?:都)?(?:舍不得买|不舍得买|不敢买|买不起)[！。]?", first["text"]):
        return None
    if not re.fullmatch(r"(?:现在|今天)?(?:到手|拿下)\s*\d+包\s*\d+(?:条|片)"
                        r"(?:的)?(?:[\u4e00-\u9fffA-Za-z0-9°]{2,12})?"
                        r"(?:萌睡裤|安睡裤|卫生巾)[！。]?", offer["text"]):
        return None
    return [first["index"], question["index"]]


def _price_question(text):
    return re.fullmatch(r"(?:你们?)?(?:看(?:看)?)?(?:现在|到手)?(?:都)?(?:才|要)?(?:啥价|什么价|多少钱)(?:呢|啊|呀)?[？?。！!]?", text.strip())


def prompt(scope):
    approval_rule = ""
    onset_rule = ("本组要求句首即进入相应对象、参数或操作阶段；动作可以继续推进，结果不必在首帧完成。"
                  "从每句的起点检查 fit，不能只因后半句才出现所需画面就判 yes。"
                  "同一个清楚结果可自然承接后句；新的参数在同一画面中已清楚可见时无需强行换镜。"
                  "普通促销或购买号召允许同商品贴切展示，不要求促销/CTA画面展示价格。"
                  "新的具体数量、明确性能和数值比较仍须可看清的对应证据，不能当作普通收尾省略。"
                  if scope.get("cue_aligned_scene_changes") is True else "")
    if any("approved_visual" in member for member in scope["members"]):
        approval_rule = ("带 approved_visual 的句子，按这项事先确认的画面要求核对部位和动作。"
                         "画面清楚符合时 fit 为 yes，数字未实测只记入观察；动作缺失仍不可通过。")
    if any("suggested_visuals" in member for member in scope["members"]):
        approval_rule += ("suggested_visuals 是按口播推断的选镜示例，等价的可见实物状态或动作也可承接。"
                          "只有原文或 approved_visual 明确要求的操作才必须出现。"
                          "如原话仅描述独立包装，几片独立小包清楚可见即可承接，不能增加必须撕开包装的动作。")
    if scope.get("reaction_index"):
        approval_rule += (f"第{scope['reaction_index']}句只说主观评价或以往感受。组意自行建议的手势、表情、"
                          "人物或表演不属于原文要求。评价划算需看到同款商品的数量或组合展示延续，"
                          "回忆贴身不适需看到相关巾体和材质细节或接触动作。缺实物或错对象不通过。"
                          "感受无法实证写入 limits，前句的具体数字、部位、操作要求仍各自独立核对。")
    if scope.get("quality_summary_index"):
        approval_rule += (f"第{scope['quality_summary_index']}句是对前句的主观品质评价。若同一部位和状态"
                          "仍清楚，镜头自然延续即可，组意建议的拉远或切全景不是原文要求。"
                          "看不到相关部位、重复播放动作或对象变更仍须指出，未实证的品质写在 limits。")
    if scope.get("price_context"):
        approval_rule += (f"第{scope['price_context']}句是主观消费感受与询价，没有任何金额。"
                          "首句核单包，尾句核同款组合的陈列推进，价格是否存在只记入 limits。"
                          "中间句单独核实数量，缺包、读不清规格或错品仍须如实指出。")
    if scope.get("price_question_indices"):
        approval_rule += (f"第{scope['price_question_indices']}句仅为促销反问。同商品贴切展示可承接，"
                          "组意推测的价签、优惠字幕或特效均非必需，无法验证价格写入 limits。"
                          "其他句的实际数量、规格、明确比较、动作和画面要求仍须逐项核对。")
    return ("你是独立剪辑审片者。按正常速度看这整段实际成片，结合每句出现的相对秒数。"
            "说明前句的动作怎样接到后句，是否换到错误对象、反复重播同一动作，或者每换一句就让动作从头开始。"
            "同一动作在相邻句推进或保留清晰结果即可；动作分镜或自然换角也可以。"
            "每句须能认出相关部位或当前阶段，无需每句重做完整演示。"
            "fit 判断这一句是否自然接住画面的主题和阶段。前句展示具体动作、后句接主观感受时，"
            "保留同一可辨对象及动作结果可以承接该感受。区分镜头衔接与宣称实证："
            "如仪器读数不能验证肤质适用、材料透光不能验证过夜穿着，须在观察中写清局限；"
            "若后句只是主观感受，不因缺少该项人体实测而降低衔接评价。"
            "后句如提出新的具体部位、动作或实验，必须在它自己的时间范围看得见。"
            "整组中若选择了拆包、掀盖或从包装中取出，应看到打开或取出后的结果。只捏封边、等待或还未打开就切走，判该动作不完整。"
            "只有看见同款外包装、镜头重播或只用口播补出动作不能通过。按实际观察判断，计划仅供识别叙事目的。"
            + approval_rule + onset_rule + "\n组意：" + scope["action"] + "\n口播与时间：" + json.dumps(scope["members"], ensure_ascii=False)
            + '\n每句分两栏回答。fit 仅回答该句时段内“上述有关的镜头、实物状态或等价表达出现在画面中吗？”'
              '看到相应状态即 yes，缺少该状态为 no，画面本身难辨为 uncertain。'
              'limits 单列镜头无法验证的性能、使用人群或体感。看到约定的展示而无法实证性能时，两栏可同时是 yes 和有局限。'
              '整组主问题是这些画面是否连贯。只给JSON：{"flow":"continues|complementary|restarts|unrelated|uncertain",'
              '"transition":"实际镜头怎样衔接","members":[{"index":1,"fit":"yes|no|uncertain",'
              '"at_s":0.1,"observed":"这一句实际看得见的物体及其状态或动作","limits":"未被实拍证实的口播含义，没有则填空"}]}。'
              "逐句按原编号填写，at_s 取该句范围内实际观察时刻。")


def valid(answer, scope):
    if (not isinstance(answer, dict) or answer.get("flow") not in
            {"continues", "complementary", "restarts", "unrelated", "uncertain"}
            or not isinstance(answer.get("transition"), str) or not answer["transition"].strip()):
        return False
    rows = answer.get("members")
    if not isinstance(rows, list) or len(rows) != len(scope["members"]):
        return False
    for row, cue in zip(rows, scope["members"]):
        if (not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != cue["index"]
                or row.get("fit") not in {"yes", "no", "uncertain"}
                or not isinstance(row.get("observed"), str) or not row["observed"].strip()
                or type(row.get("at_s")) not in (int, float) or not math.isfinite(row["at_s"])
                or not cue["start_s"] - .05 <= row["at_s"] <= cue["end_s"] + .05):
            return False
    return True


def _matching_motion(frames, first, second, stride):
    from PIL import ImageChops, ImageStat

    def distance(i, j):
        return ImageStat.Stat(ImageChops.difference(frames[i], frames[j])).mean[0]

    matched = []
    for i in range(first[0], first[1], stride):
        if ImageStat.Stat(frames[i]).stddev[0] < 12:
            continue
        if matched and distance(matched[-1][0], i) < 4:
            continue
        lo = matched[-1][1] + 1 if matched else second[0]
        hi = min(second[1], lo + 3 * (i - matched[-1][0]) + 1) if matched else second[1]
        j = next((j for j in range(lo, hi) if distance(i, j) < 1.5), None)
        if j is None:
            matched = []
            continue
        matched.append((i, j))
        if len(matched) >= 4 and matched[-1][1] - matched[0][1] >= 2 * stride:
            return {"first_frames": [i for i, _ in matched], "second_frames": [j for _, j in matched]}
    return None


def replayed_motion(video, scope, fps):
    from PIL import Image

    windows = scope["windows"]
    pairs = [(i, j) for j, right in enumerate(windows) for i, left in enumerate(windows[:j])
             if left["sha256"] != right["sha256"]]
    if not pairs:
        return []
    raw = subprocess.run([os.environ.get("JY_FFMPEG") or "ffmpeg", "-v", "error", "-i", str(video),
                          "-vf", "scale=32:48:flags=area,format=gray", "-fps_mode", "passthrough",
                          "-f", "rawvideo", "-threads", "1", "pipe:1"], check=True, capture_output=True,
                         timeout=60).stdout
    size = 32 * 48
    if not raw or len(raw) % size:
        raise ValueError("CONTINUITY_FRAME_EXTRACTION_FAILED")
    frames = [Image.frombytes("L", (32, 48), raw[i:i + size]) for i in range(0, len(raw), size)]

    def interval(window):
        return tuple(max(0, min(len(frames), round((window[key] - scope["start"]) * fps / 1e6)))
                     for key in ("target_start", "target_end"))

    intervals = [interval(w) for w in windows]
    stride = max(1, round(fps / 5))
    results = []
    for i, j in pairs:
        match = _matching_motion(frames, intervals[i], intervals[j], stride)
        if match:
            results.append({"first_cut": i + 1, "second_cut": j + 1, **match})
    return results


def status(answer, scope, repeated_motion=()):
    if repeated_motion:
        return "FAIL"
    fits = [m["fit"] for m in answer["members"]]
    cuts = scope["windows"]
    for index, right in enumerate(cuts):
        for left in cuts[:index]:
            overlap = min(left["source_end"], right["source_end"]) - max(left["source_start"], right["source_start"])
            shorter = min(left["source_end"] - left["source_start"], right["source_end"] - right["source_start"])
            if left["sha256"] == right["sha256"] and overlap >= max(200_000, shorter / 2):
                return "FAIL"
    if "no" in fits or answer["flow"] in {"restarts", "unrelated"}:
        return "FAIL"
    if "uncertain" in fits or answer["flow"] == "uncertain":
        return "UNCERTIFIED"
    return "PASS"
