# 子系统：命令行（orchestrator-cli）

- 代码：`packages/video-v1.5.3/doubao-jianying-orchestrator/orchestrator/application/cli.py`；旧 `orchestrator/cli.py` 仅兼容导入与命令入口
- 运行：进入 `doubao-jianying-orchestrator` 后 `python -m orchestrator.cli <subcommand>`
- 说明：stdout 仅输出机器可读 JSON；详细运行日志写入 `report/tasks/<run_id>/events.jsonl`

## 1. 子命令与退出码
- `env [--profile production|base] [--input manifest.json]`：默认检查通用工具链与所选写稿后端；任务可覆盖后端与字体，base显式只查通用工具链。0=ready，非0=未就绪，输出含 `profile`、`base_ready` 和 `draft_backend_check`（后两项限production）。
- `setup-ffmpeg [--force]`：Windows 绿色 FFmpeg 自动引导；成功返回 `READY/ALREADY_READY`。
- `list-voices`：列出可选音色（供运营二选一）。
- `recommend-voice [--text --style --persona --topk]`：按脚本/人设推荐音色。
- `audition [--script --topn --gender --keys --all --out-dir]`：按剧情生成试听 MP3（固定样词）；返回可播放文件列表。
- `list-library [--gender --kw]`：浏览剪映全量音色库。
- `recommend-bgm [--script --mood --id --min-dur --topk]`：BGM 推荐与试听。
- `scan --input --report-dir`：仅扫描素材元数据并落盘 `asset_metadata.json`。
- `analyze-shots --input --report-dir [--threshold --min-shot-s --no-vision]`：仅做本批素材抽帧/描述/标签 → `shot_candidates.json`。
- `match-shots --input --analysis --report-dir [--topk]`：默认调用 `ai_editor` 重新看图并编排，写 `shot_match_report.json` 和成功时的 `matched_manifest.json`；显式 legacy 才按旧 Top3 策略。
- `review-script --input --report-dir`：口播确认单（逐句字数/预估时长/衔接覆盖体检），并对有口播的分镜做一次“源证据闸门”体检。
- `build --input --report-dir [--strict-script] [--delivery-mode formal|preview]`：生成草稿。0=SUCCESS，非 0=其他状态（JSON 内含 `terminal_state/next_action`）。
- `diagnose-timeline --draft --report-dir [--expect-external-package]`：只读诊断草稿结构/媒体/导入状态（不驱动 UI）。
- `recover --input --report-dir [--stage preflight|semantic_match|draft_write|ui_acceptance] [--draft]`：分阶段恢复；不覆盖原稿。
- `migrate-encrypted --source-draft --new-name [--wait-seconds]`：调用剪映官方“副本迁移”并在本地验证（仅 Windows UI 环境可做真实迁移）。
- `calibrate-capacity --input --test-root --report-dir [--step --max-sources --profile-path]`：隔离增量压测，标定“每条成片安全素材上限”（持久化 profile）。

注意：未提供子命令时，兼容旧用法 `--input` 语义；“智能编排/开启智能模式”短语会路由到 `build --trigger-phrase`。

## 2. 输出合同（精简版）
- `build` 的 stdout 是 `_compact_build_result(result)`：在 `SUCCESS` 时仅列出草稿名称/路径/关键文件与 `task_log`；在阻断/未认证/待确认时，保留 `status`、`failure_class`、`retryable`、`next_action`、`report` 等关键字段，便于对话面板渲染。
- `recover` 的 stdout 是 `_compact_control_result(result)`：保留 `status/next_action/recovery_stage/reason`、`match_report`、`matched_manifest(_sha256)`、`task_log`。

## 3. 关键约束与口径
- 默认选镜模式为 `ai_editor`，优先级为 manifest 字段 → `JY_SELECTION_MODE` → 默认值；`rule_then_ai` 和 `legacy` 选镜策略保留。所有策略只使用 GLM（`volc_glm` / `glm` / `volc`）或 Qwen（`qwen` / `qwen_compatible`）直连。旧通道和未知值明确拒绝，不再配置视觉 profile/provider。默认模型完整名称为 GLM-5.3-Flash（`glm-5.3-flash`），见[模型与视觉流程](../model-and-vision.md)。
- `delivery_mode` 必须在选镜之前就写入 manifest（`cmd_build` 会归一化并注入）—— `match_manifest` 要用它决定预览黑屏/补镜与“未解出窗口”的处置；引擎仅读取并在结果里报告。
- 音色仅在 `cmd_build` 里唯一决议并回写 manifest（`voice_catalog.resolve_voice_once`）；引擎后续只读锁定结果。
- 选镜前的 `pre_synthesize_narration` 只用于拿逐句真实音频时长真值（命中同一缓存，不额外花钱），并据此跑候选窗口求解。
- 任何“输入素材不存在/环境未就绪”都作为 `ENV_ERROR` 在真正开销前停止，不得被包装成可重试的“模型失败”。

## 4. 依赖与缓存
- 通过 `platform_env.environment_report()` 解析剪映根、草稿目录、FFmpeg/ffprobe、包签名、依赖状态。
- `headless.production_environment_report(base_report, manifest)` 复用基础报告，并即时检查后端/原生运行时/字体/媒体工具；CLI env、build和recover preflight共用。基础报告缓存不缓存后端失败或成功。
- `match-shots` 与 `semantic_match` 的完整结果均落 `shot_match_report.json`，含 `ok`、嵌套 `manifest` 和匹配开始前的原始 `input_manifest`。裸 `matched_manifest.json` 仍供后续build直接输入，不充当成功匹配凭证。`draft_write` 仅接受当前输入绑定相同的完整成功报告；匹配失败或异常会令当前恢复缓存失效，不能回退旧成功。无绑定旧报告须基于已有分析显式恢复semantic_match，不重合成配音或隐式扫描全库。
- `semantic_match` 恢复选镜检查点时，缓存目录和锁等待计时可变化。旧摘要包含缓存路径时，须先核验已有分析快照，再比对素材观察和实际边界。正常入口复验通过后从已有选镜恢复。[缓存迁移](../adr/0009-frozen-input-recovery.md#2026-12-03-视觉缓存迁移后的选镜恢复)
- 视觉理解缓存：`vision_analyzer` 将帧描述、标签、动作确认的稳定投影写入跨任务 `.cache/material_vision.json`；键绑定素材、窗口、模型、端点与协议。历史兼容字段固定为 `profile="volc"`，不接受配置，不会仅因删除旧通道触发全库重识别。
- 旁白/TTS 批量合成缓存：`voice_tts` 的缓存键仅包含“文本+音色+后端+后处理版本”，与视频速度/窗口无关，命中即复用字节。

## 5. 测试与示例
- 参见 `packages/video-v1.5.3/doubao-jianying-orchestrator/tests/test_task_control.py` 等，覆盖 `result_contract`、阶段路由、恢复阶段与错误路径。

