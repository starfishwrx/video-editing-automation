from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

from ..audio import bgm_selector
from .. import rulepack
from ..selection import shot_analyzer
from ..selection import timing_contract
from ..audio import voice_catalog
from ..audio import voice_tts
from ..audio.library_resources import RuntimeCatalogError
from ..runtime.platform_env import clear_environment_cache, environment_report, find_ffmpeg


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _emit(obj: dict, code: int = 0) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return code


def _production_environment_report(base_report: dict, manifest: dict | None = None, *, require_vision: bool = False) -> dict:
    from ..runtime.headless import production_environment_report
    from ..audio.bgm_request import normalize
    from ..audio.library_resources import catalog_report
    from ..runtime import vision_config
    report = production_environment_report(base_report, manifest)
    catalogs = catalog_report(require_music=not normalize((manifest or {}).get("bgm")).get("path"))
    report["runtime_catalogs"] = catalogs
    report["hints"].extend(catalogs["errors"])
    report["ready"] = report["ready"] and catalogs["ready"]
    try:
        missing = vision_config.missing_required(manifest)
    except ValueError as exc:
        missing = [str(exc)]
    report["vision_configuration"] = {"required": require_vision, "missing": missing}
    if require_vision and missing:
        report["ready"] = False
        report["hints"].append("VISION_CONFIGURATION_MISSING: " + ", ".join(missing))
    report["status"] = "READY" if report["ready"] else "ENV_ERROR"
    if not report["ready"]:
        report["reason"] = (next(iter(catalogs["errors"]), None) or
                            report["draft_backend_check"].get("reason") or
                            ("VISION_CONFIGURATION_MISSING: " + ", ".join(missing) if require_vision and missing else None) or
                            "BASE_ENVIRONMENT_NOT_READY")
    return report


def _run_command(command, args) -> int:
    try:
        return command(args)
    except RuntimeCatalogError as exc:
        return _emit({"status": "ENV_ERROR", "failure_class": "environment", "reason": str(exc)}, 1)


def cmd_env(args) -> int:
    profile = getattr(args, "profile", "production")
    input_file = getattr(args, "input", None)
    try:
        manifest = _read(Path(input_file).expanduser().resolve()) if input_file else {}
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be an object")
    except (OSError, ValueError, TypeError) as exc:
        return _emit({"ready": False, "profile": profile, "status": "ENV_ERROR",
                      "reason": "ENV_MANIFEST_INVALID", "error": str(exc)}, 1)
    report = environment_report(refresh=True)
    if profile == "production":
        report = _production_environment_report(report, manifest, require_vision=True)
    else:
        report = {**report, "profile": "base"}
    return _emit(report, 0 if report.get("ready") else 1)


def cmd_setup_ffmpeg(args) -> int:
    from ..media.ffmpeg_bootstrap import bootstrap_ffmpeg
    with contextlib.redirect_stdout(sys.stderr):
        result = bootstrap_ffmpeg(force=bool(getattr(args, "force", False)))
    clear_environment_cache()
    code = 0 if result.get("status") in ("READY", "ALREADY_READY") else 1
    return _emit(result, code)


def cmd_list_voices(_args) -> int:
    return _emit({"voices": voice_catalog.list_voices()})


def cmd_recommend_voice(args) -> int:
    rec = voice_catalog.recommend_voices(args.text or "", style=args.style or "",
                                         persona=args.persona or "", topk=args.topk)
    return _emit({"recommended": rec[0] if rec else None, "alternatives": rec,
                  "hint": "首选为自动匹配；如需更换，把 voice 设为候选 key 后重新生成"})


def cmd_audition(args) -> int:
    keys = [k.strip() for k in args.keys.split(",") if k.strip()] if args.keys else None
    out_dir = Path(args.out_dir).expanduser().resolve()
    samples = voice_tts.generate_audition(
        script=args.script or "", out_dir=out_dir, topn=args.topn,
        gender=args.gender or None, keys=keys, all_voices=args.all)
    ok = all(s.get("ok") for s in samples)
    return _emit({"hint": "按 order 逐个播放试听，选定后把该 key(speaker id) 填到 manifest 的 voice；都不合适可加大 --topn(上限10)、加 --gender，或让助手从全库再找",
                  "samples": samples}, 0 if samples and ok else 1)


def cmd_list_library(args) -> int:
    from ..audio import voice_library as vl
    voices = vl.load_library()
    gender = {"男": "male", "女": "female", "童": "child"}.get(args.gender or "", args.gender or None)
    rows = []
    for v in voices:
        if gender and v.gender != gender:
            continue
        if args.kw and args.kw not in v.name and args.kw not in v.speaker_id:
            continue
        rows.append(v.to_dict())
    return _emit({"total_library": len(voices), "shown": len(rows), "voices": rows})


def cmd_recommend_bgm(args) -> int:
    cands = bgm_selector.select_bgm(args.mood or "", music_id=args.id or "",
                                    topk=args.topk, min_duration=args.min_dur,
                                    script=args.script or "")
    moods = cands[0]["moods"] if cands else bgm_selector.detect_bgm_moods(args.script or "")
    return _emit({"detected_moods": moods, "candidates": cands,
                  "hint": "按随包曲库排序；建稿时按 music_id 实时取链下载，bgm 为空则自动选曲，也可指定本地 path。"})


def _analyze_source(inputs, base, report_dir, *, vision, **options):
    from ..vision import material_cache, material_catalog, source_library, window_catalog
    paths = shot_analyzer.manifest_sources(inputs, base)
    if len(paths) != 1 or not paths[0].is_file():
        return {"ok": False, "shots": [], "pending_items": [{"type": "SINGLE_VIDEO_FILE_REQUIRED"}]}
    collect = material_catalog.enabled(inputs) and vision
    if collect:
        known, unseen, _ = source_library.partition(inputs, base)
        if known and not unseen:
            return window_catalog.combine_sources(known, None, report_dir, inputs)
    env = environment_report()
    result = material_cache.analyze_source(inputs, base, report_dir, ffmpeg=env.get("ffmpeg"),
                                           ffprobe=env.get("ffprobe"), vision=vision, **options)
    return window_catalog.publish(result, report_dir, inputs) if collect else result


_PROBE_CACHE: dict = {}


def _audio_probe():
    if "probe" in _PROBE_CACHE:
        return _PROBE_CACHE["probe"]
    from ..runtime.platform_env import find_ffmpeg
    ffmpeg, ffprobe = find_ffmpeg()[:2]
    if not ffprobe:
        _PROBE_CACHE["probe"] = None
        return None

    from ..audio.narration_probe import probe_audio
    def probe(path: str) -> dict:
        return probe_audio(path, ffprobe=str(ffprobe))

    _PROBE_CACHE["probe"] = probe
    return probe


def _apply_operator_voice_input(manifest: dict) -> dict:
    out = dict(manifest)
    voice = out.get("voice")
    if voice is None or (isinstance(voice, str) and not voice.strip()):
        env_voice = os.environ.get("JY_OPERATOR_VOICE", "").strip()
        if env_voice:
            out["voice"] = env_voice
    return out


def _lock_voice_once(manifest: dict) -> tuple[object | None, dict | None]:
    manifest = _apply_operator_voice_input(manifest)
    sentences = timing_contract.split_sentences(manifest)
    script = " ".join(timing_contract.sentence_text(s) for s in sentences).strip()
    try:
        preset = voice_catalog.resolve_voice_once(
            None, script=script, manifest=manifest, persist=True)
    except RuntimeCatalogError as exc:
        return None, {"status": "ENV_ERROR", "failure_class": "environment", "reason": str(exc)}
    except voice_catalog.VoiceResolutionError as exc:
        detail = getattr(exc, "voice_detail", None)
        detail = detail if isinstance(detail, dict) else {}
        return None, {
            "status": "VOICE_SELECTION_REQUIRED",
            "message": str(exc),
            "voice_input": detail.get("voice_input") or str(manifest.get("voice", "")),
            "voice_candidates": detail.get("candidates", []),
        }
    return preset, None


from ..audio.narration_preparation import NarrationError


def _paper_opening_speech(text, script):
    """Use the unstripped brief to disambiguate an opening count from a number."""
    import re
    match = re.match(r"^\s*(1(?:[ \t　]+[2-9]){2,8})(?=\s*[,，、。！!？?：:；;]|\s*$)", script or "")
    if not match:
        return text
    digits = "".join(match[1].split())
    if digits != "123456789"[:len(digits)]:
        return text
    prefix = re.match(r"^\s*" + r"\s*".join(digits) + r"(?=[，,、。！!？?：:；;\s]|$)", text)
    if not prefix:
        return text
    return "，".join("一二三四五六七八九"[:len(digits)]) + text[prefix.end():]


def _pre_synthesize_narration(manifest: dict, report_dir: Path, preset) -> dict:
    sentences = timing_contract.split_sentences(manifest)
    rows: list[dict] = []
    tts_items: list[dict] = []
    for i, s in enumerate(sentences, 1):
        key = timing_contract.sentence_key(s, i)
        text = timing_contract.sentence_text(s)
        seg = s if isinstance(s, dict) else {}
        declared_audio = str(seg.get("audio") or "").strip()
        declared_us = int(seg.get("audio_duration_us") or 0)
        rows.append({
            "key": key, "text": text, "tts_path": declared_audio,
            "audio_duration_us": declared_us,
            "timing_certainty": str(seg.get("timing_certainty") or ""),
        })
        if text and not declared_audio and declared_us <= 0:
            tts_items.append({"key": key, "text": text})

    from ..audio import narration_preparation
    paper = rulepack.for_manifest(manifest).get("category") == "zhipin"
    if paper and tts_items and tts_items[0]["key"] == rows[0]["key"]:
        original = manifest.get("full_script") or manifest.get("script") or ""
        spoken = _paper_opening_speech(tts_items[0]["text"], original)
        if spoken != tts_items[0]["text"]:
            tts_items[0]["text"] = spoken
            manifest["opening_count_speech"] = spoken
    final_options = {"final_narration": manifest.get("narration_loudness") or {}} if paper else {}
    paths: dict[str, str] = {}
    tts_error = ""
    if tts_items:
        try:
            _, paths = voice_tts.generate_batch(
                tts_items, report_dir / "tts", voice_spec=preset, concurrency=4,
                tempo=manifest.get("voice_tempo"),
                edge_trim=bool(manifest.get("voice_edge_trim", True)), **final_options)
        except Exception as exc:  # noqa: BLE001
            if paper:
                if isinstance(exc, narration_preparation.NarrationError):
                    raise
                raise narration_preparation.NarrationError("NARRATION_PREPARATION_FAILED:" + str(exc),
                    status="NARRATION_PREPARATION_FAILED") from exc
            tts_error = f"{type(exc).__name__}: {exc}"
    for row in rows:
        resolved = paths.get(row["key"])
        if resolved:
            row["tts_path"] = resolved

    if paper:
        retained = {str(Path(p).resolve()) for p in manifest.get("retained_tts_audio", [])}
        fixed = dict(manifest.get("_paper_fixed_narrations") or {})
        ffmpeg, ffprobe = find_ffmpeg()[:2]
        for row in rows:
            path = str(Path(row["tts_path"]).resolve()) if row.get("tts_path") else ""
            if path in retained and (manifest.get("narration_loudness") or {}).get("enabled") is not False:
                try:
                    record = narration_preparation.frozen(path, loudness=manifest.get("narration_loudness"))
                    record = record or narration_preparation.prepare(path, report_dir / "fixed-narration",
                        loudness=manifest.get("narration_loudness"), edge_trim=False,
                        ffmpeg=str(ffmpeg or "ffmpeg"), ffprobe=str(ffprobe or "ffprobe"))
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    raise NarrationError("NARRATION_PREPARATION_FAILED:" + str(exc),
                        status="NARRATION_PREPARATION_FAILED") from exc
                fixed[path] = record
                row["tts_path"] = record["path"]
        if fixed:
            manifest["_paper_fixed_narrations"] = fixed
    timing = timing_contract.narration_timing(rows, ffprobe=_audio_probe(), manifest=manifest)
    timing["tts_error"] = tts_error
    timing["tts_attempted"] = len(tts_items)
    timing["voice"] = str(manifest.get("voice", ""))
    (report_dir / "narration_timing.json").write_text(
        json.dumps(timing, ensure_ascii=False, indent=2), encoding="utf-8")
    if paper:
        narration_preparation.preflight(timing, report_dir, fps=float(manifest.get("fps") or 30),
            max_frames=int((rulepack.for_manifest(manifest).get("voice") or {})["acceptance_max_gap_frames"]),
            ffmpeg=str(find_ffmpeg()[0] or "ffmpeg"))
    return timing


def cmd_analyze_shots(args) -> int:
    input_path = Path(args.input).expanduser().resolve()
    manifest = _read(input_path)
    report_dir = Path(args.report_dir).expanduser().resolve()
    from ..vision import material_catalog, window_catalog
    inputs = material_catalog.inputs(manifest)
    result = _analyze_source(inputs, input_path.parent, report_dir, threshold=args.threshold,
                                       min_shot_s=args.min_shot_s, vision=not args.no_vision)
    if result.get('ok') and material_catalog.enabled(inputs) and not args.no_vision:
        result["catalog_file"] = str(report_dir / window_catalog.FILENAME)
    ready = bool(result.get("ok")) and bool(result.get("shots"))
    result.update({"status": "SHOT_ANALYSIS_READY" if ready else "SHOT_ANALYSIS_PENDING",
                   "candidate_file": str(report_dir / "shot_candidates.json"),
                   "prompt_file": str(report_dir / "shot_analysis_prompt.md")})
    return _emit(result, 0 if ready else 1)


def cmd_diagnose_timeline(args) -> int:
    from ..quality.diagnostics import diagnose_timeline
    result = diagnose_timeline(Path(args.draft), expect_external_package=bool(args.expect_external_package))
    if args.report_dir:
        out = Path(args.report_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        path = out / "timeline_diagnosis.json"
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["report"] = str(path)
    return _emit(result, 0 if result.get("status") == "DIAGNOSIS_OK" else 1)


def cmd_migrate_encrypted(args) -> int:
    from ..delivery.migration import migrate_encrypted
    result = migrate_encrypted(Path(args.source_draft), args.new_name,
                               wait_seconds=args.wait_seconds)
    return _emit(result, 0 if result.get("status") in {"MIGRATION_VERIFIED", "MIGRATION_NOT_REQUIRED"} else 1)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="jianying-orchestrator",
                                     description="剪辑环境、配音、单片诊断与草稿工具")
    sub = parser.add_subparsers(dest="command", required=True)

    env_parser = sub.add_parser("env", help="环境自检，默认包含所选建稿后端")
    env_parser.add_argument("--profile", choices=("production", "base"), default="production",
                            help="production 检查默认生产；base 仅检查通用工具链")
    env_parser.add_argument("--input", help="按任务 manifest 的写稿后端和字体配置检查")
    env_parser.set_defaults(func=cmd_env)

    sf = sub.add_parser("setup-ffmpeg",
                        help="缺ffmpeg或被公司禁装时，自动下载绿色版到bin并复验（不安装）")
    sf.add_argument("--force", action="store_true", help="已存在也强制重新下载")
    sf.set_defaults(func=cmd_setup_ffmpeg)

    sub.add_parser("list-voices", help="列出可选 TTS 音色").set_defaults(func=cmd_list_voices)

    rv = sub.add_parser("recommend-voice", help="按剧情推荐音色（可二次选择）")
    rv.add_argument("--text", default="", help="脚本文案/剧情内容")
    rv.add_argument("--style", default="")
    rv.add_argument("--persona", default="")
    rv.add_argument("--topk", type=int, default=5)
    rv.set_defaults(func=cmd_recommend_voice)

    au = sub.add_parser("audition", help="按脚本推荐Top音色并用固定样词生成试听")
    au.add_argument("--script", default="", help="脚本/AI剧情文本，用于相关性推荐；空则按通用带货")
    au.add_argument("--topn", type=int, default=5, help="试听条数，默认5、上限10")
    au.add_argument("--gender", default="", help="可选：男/女/童")
    au.add_argument("--keys", default="", help="手动指定音色key/id，逗号分隔，优先于推荐")
    au.add_argument("--all", action="store_true", help="对全库生成（一般不用）")
    au.add_argument("--out-dir", default=".voice_audition")
    au.set_defaults(func=cmd_audition)

    ll = sub.add_parser("list-library", help="浏览剪映全量音色库(约164)，可筛选")
    ll.add_argument("--gender", default="", help="男/女/童")
    ll.add_argument("--kw", default="", help="名称或id关键词，如 解说/妈妈/广告")
    ll.set_defaults(func=cmd_list_library)

    rb = sub.add_parser("recommend-bgm", help="基于脚本/剧情从曲库排序推荐BGM Top5")
    rb.add_argument("--script", "--text", dest="script", default="", help="脚本文案/AI剧情，用于情绪识别与相关性排序")
    rb.add_argument("--mood", default="", help="显式指定情绪(轻快/舒缓/动感/可爱/大气/治愈/国风)，权重更高")
    rb.add_argument("--id", default="")
    rb.add_argument("--min-dur", type=float, default=0.0)
    rb.add_argument("--topk", type=int, default=5)
    rb.set_defaults(func=cmd_recommend_bgm)

    sa = sub.add_parser("analyze-shots", help="只对一条点名原片分镜抽帧")
    sa.add_argument("--input", required=True, help="仅含一条原片的 manifest.json")
    sa.add_argument("--report-dir", default=".jy_run")
    sa.add_argument("--threshold", type=float, default=0.30, help="ffmpeg 场景切换阈值")
    sa.add_argument("--min-shot-s", type=float, default=0.45, help="最短候选镜头秒数")
    sa.add_argument("--no-vision", action="store_true",
                    help="仅生成原始抽帧清单，不调用自动视觉分析（仅诊断用）")
    sa.set_defaults(func=cmd_analyze_shots)

    dt = sub.add_parser("diagnose-timeline", help="只读诊断草稿导入/时间线状态")
    dt.add_argument("--draft", required=True, help="草稿目录")
    dt.add_argument("--report-dir", default=".jy_run")
    dt.add_argument("--expect-external-package", action="store_true",
                    help="核验当前命令是否来自标准豆包 Skills 交付包")
    dt.set_defaults(func=cmd_diagnose_timeline)

    me = sub.add_parser("migrate-encrypted", help="通过剪映官方副本流程迁移加密草稿（不解密、不覆盖）")
    me.add_argument("--source-draft", required=True, help="明确的源草稿目录，禁止猜测最近草稿")
    me.add_argument("--new-name", required=True, help="全新的目标草稿名")
    me.add_argument("--wait-seconds", type=int, default=0,
                    help="等待官方副本出现并验证，最多300秒；默认0表示只打开客户端并返回指引")
    me.set_defaults(func=cmd_migrate_encrypted)

    if argv is None:
        argv = sys.argv[1:]
    if argv in (["-h"], ["--help"]):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    return _run_command(args.func, args)


if __name__ == "__main__":
    raise SystemExit(main())
