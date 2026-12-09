from __future__ import annotations

import json
import math
import os
import subprocess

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
        if verify:
            answer = qc._verify_call(directory, "plan", expected_prompt=prompt, expected_media=None, expected_kind="text")
        else:
            directory.mkdir(parents=True, exist_ok=True)
            def valid(value):
                try:
                    continuity.editorial_groups(value, len(cues))
                    return True
                except ValueError:
                    return False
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
        if qc._rapid_release(item):
            item["continuity_protocol"] = "ordinary-narration-release-v1"
        result.append(item)
    return result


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
