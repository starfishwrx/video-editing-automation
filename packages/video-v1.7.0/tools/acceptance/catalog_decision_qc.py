"""Compare Flash catalog QC with Qwen decision-model on the same draft cuts."""
from __future__ import annotations

import argparse
import base64
import math
import subprocess
import tempfile
from pathlib import Path

import requests

from . import catalog_cut_qc as flash

MODEL = "decision-model"
SCHEMA = "catalog-decision-qc-comparison-v1"
GRADES = {
    "direct": "画面直接支持本句关键事实。无可见卖点要求的过渡和促销口播可由贴切的同款展示承接。",
    "degraded": "画面和当前商品或部位有关，但仅支持部分事实。",
    "insufficient": "卖点证据缺失、时序或文字无法辨认。普通外观不能证明配方、数量、认证或持续时间。",
    "mismatch": "商品或动作与口播无关，或可见事实和口播矛盾。",
}
PHASES = {
    "pour": "液体从容器倒到当次实验的巾体上",
    "absorb": "从连续画面看清同一巾体上的游离液体减少",
    "press": "纸巾实际接触并压住已吸液的巾体。手掌直接压不算",
    "lift": "同一张纸巾从巾体提起，而非只有手抬起",
    "result": "提起后能看清纸巾接触面和液体残留状态",
    "chain": "同一商品、布景与巾体状态的连续倒液、吸收、纸巾接触和提起，以及可辨结果",
}


def questions(scope: dict) -> dict:
    result = {}
    for index, spoken in zip(scope["indices"], scope["texts"], strict=True):
        result[f"sentence_{index}"] = {
            "type": "choice", "criteria": GRADES,
            "instructions": f"判断口播「{spoken}」在这段真实画面内有什么证据。"
                            "反渗或干爽实验要看纸巾接触及提起。加速画面不证明真实秒数。",
        }
        if scope.get("visual_targets"):
            goals = "；".join(target["show"] for target in scope["visual_targets"])
            result[f"sentence_{index}"]["instructions"] += " 核对此刻应呈现的部位、动作或结果：" + goals
        if focus := scope.get("result_continuation"):
            result[f"sentence_{index}"]["instructions"] += (
                f"前文用于辨认同一纸巾，目标句的结果必须在 {focus['start_s']:.2f} 至 {focus['end_s']:.2f} 秒内仍可见。")
    if scope["kind"] == "group":
        for phase, criterion in PHASES.items():
            result[phase] = {
                "type": "noul",
                "instructions": f"将编号按时间顺序观察。能确认{criterion}吗？看不清或缺失则判否。",
            }
    elif scope["kind"] == "continuity":
        result["continuity"] = {"type": "choice", "criteria": GRADES,
            "instructions": "按各句实际播放先后判断动作是否推进、自然衔接、重播或中断。组意：" + scope["action"]}
    return result


def _call(settings: dict, sheet: Path, checks: dict) -> dict:
    data_url = "data:image/jpeg;base64," + base64.b64encode(sheet.read_bytes()).decode("ascii")
    response = requests.post(
        settings["endpoint"] + "/systemone",
        headers={"Authorization": f"Bearer {settings['key']}"},
        json={"model": MODEL, "image": {"url": data_url}, "questions": checks,
              "state": "画面是剪映草稿的实际剪辑窗口抽帧，使用可见事实判断。"},
        timeout=(10, 90),
    )
    response.raise_for_status()
    result = response.json()
    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, dict) or result.get("model") != MODEL or set(answers) != set(checks):
        raise ValueError("DECISION_MODEL_OR_ANSWER_SET_MISMATCH")
    for name, question in checks.items():
        answer = answers[name]
        if not isinstance(answer, dict) or answer.get("type") != question["type"]:
            raise ValueError("DECISION_ANSWER_TYPE_MISMATCH")
        if question["type"] == "noul":
            confidence = answer.get("noul")
        else:
            probabilities = answer.get("probabilities", {})
            if (not isinstance(probabilities, dict) or set(probabilities) != set(question["criteria"])
                    or answer.get("choice") not in probabilities):
                raise ValueError("DECISION_CHOICE_INVALID")
            confidence = probabilities[answer["choice"]]
        if type(confidence) not in (float, int) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("DECISION_PROBABILITY_INVALID")
    return result


def compare(task: dict, report_path: Path, output: Path) -> dict:
    report = flash._read(report_path)
    if (report.get("model") != flash.MODEL or report.get("schema") != flash.SCHEMA
            or not isinstance(report.get("draft"), str) or not Path(report["draft"]).is_absolute()):
        raise ValueError("INVALID_FLASH_REPORT")
    draft = Path(report["draft"])
    current = flash._load_current(draft, task)
    if any(report.get(key) != current[key] for key in ("timeline_sha256", "script_sha256", "sources")):
        raise ValueError("FLASH_REPORT_DOES_NOT_MATCH_DRAFT")
    units = report["sentences"] + report["groups"] + report.get("continuity_checks", [])
    cache = report_path.parent.parent.parent / "catalog_cut_cache"
    roles = flash._verified_roles(cache, current, task, report)
    scopes = [flash._scope(task, current, [s["index"]], "sentence", roles) for s in current["sentences"]]
    scopes += [flash._scope(task, current, indices, "group") for indices in report["group_coverage"]]
    ordinary = flash.catalog_continuity.planned(task, current, report["group_coverage"], cache, verify=True)
    if ordinary != report.get("continuity_plan", []):
        raise ValueError("FLASH_CONTINUITY_PLAN_CHANGED")
    scopes += flash.catalog_continuity.scopes(task, current, ordinary, roles)
    if [unit["scope"] for unit in units] != scopes:
        raise ValueError("FLASH_REPORT_SCOPE_CHANGED")
    settings = flash._settings()
    results = []
    for unit in units:
        scope = unit["scope"]
        row = {"kind": scope["kind"], "indices": scope["indices"], "flash_status": unit["status"]}
        if unit.get("error") or not flash._verify_unit(unit, cache):
            results.append(dict(row, error="FLASH_CUT_EVIDENCE_UNAVAILABLE"))
            continue
        directory = cache / unit["key"]
        video = directory / unit.get("video_file", "actual-cut.mp4")
        try:
            with tempfile.TemporaryDirectory() as temporary:
                frames = unit.get("short_frames")
                if frames and unit["calls"][0].startswith("short-review"):
                    sheet = directory / f"short-sheet{flash._proxy_suffix(video)}.jpg"
                else:
                    sheet, frames = flash._short_sheet(Path(temporary), video, scope)
                receipt = _call(settings, sheet, questions(scope))
                results.append(dict(row, frame_sha256=flash._file_hash(sheet), frames=frames, response=receipt))
        except (OSError, ValueError, subprocess.SubprocessError, requests.RequestException) as exc:
            results.append(dict(row, error=type(exc).__name__))
    if flash._load_current(draft, task) != current:
        raise ValueError("DRAFT_OR_REFERENCED_SOURCE_CHANGED_DURING_QC")
    evidence = {"schema": SCHEMA, "model": MODEL, "flash_status": report["status"],
                "timeline_sha256": current["timeline_sha256"], "script_sha256": current["script_sha256"],
                "formal_delivery_authorized": False, "units": results}
    flash._write(output, evidence)
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True, help="Task JSON with catalog_draft")
    parser.add_argument("--flash-report", type=Path, required=True, help="Existing catalog cut QC report")
    parser.add_argument("--output", type=Path, required=True, help="New local comparison JSON")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = compare(flash._read(args.task), args.flash_report.resolve(), args.output.resolve())
    complete = sum("response" in row for row in result["units"])
    print(f"{MODEL}: {complete}/{len(result['units'])} compared; {args.output}")
    return 0 if complete == len(result["units"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
