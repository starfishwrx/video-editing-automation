# 子系统：编排引擎（orchestrator-engine）

- 代码：`packages/video-v1.5.3/doubao-jianying-orchestrator/orchestrator/application/engine.py`；纯片段模型位于 `orchestrator/domain/clips.py`
- 入口：`application.cli.cmd_build`/`application.cli.cmd_recover` → `OrchestrationEngine(manifest, base_dir, report_dir, ...).run()`
- 相关：`RULES.md`（1.4.1）、`SKILL.md`、`references/*`、`timing_contract.py`

## 1. 职责
把一份任务 manifest 变成可编辑的剪映草稿：素材探测 → 口播/音色选择 → 视觉证据闸门 → 稳定切片与窗口装配 → TTS/音画对齐 → 不变量校验 → 转场/BGM → 安全写草稿。引擎内部统一“整数微秒”（`US=1_000_000`，详见 `timing_contract`）。
不负责：视觉分析本身（`shot_analyzer/vision_analyzer` 在引擎构造前由 CLI 跑完）、队列/表格/分发（`batch_worker` 与 tools）。

## 2. 闸门与阶段顺序（任意一步返回 dict 即提前终止）
1. `self_check()`：环境自检（最低支持 `MIN_SUPPORTED_PACKAGE_VERSION="v1.3.13"`，是“下限”，不是等值）
2. `_resolve_delivery_mode()`：引擎读取 CLI 已明确写入的 formal/preview；正式入口未声明时 CLI 使用 preview，避免自动转正。绕过 CLI 直接构造引擎的旧调用仍按历史规则处理，不作为正式任务入口。
3. `build_clips()` → `_script_segment_length_gate()`（超长口播阻断）
4. 归一化 `delivery_mode` 写回 manifest（CLI 已在选镜前写入；引擎仅读取/归一化）
5. `voiceover_gate()`（本批是否有旁白）→ `audio_selection_gate()`（需要运营确认音色/BGM 时暂停）
6. `decide_voice()`（锁定一次音色；不静默换音色，失败返回 `VOICE_SELECTION_REQUIRED`）
7. `visual_evidence_gate()`（源证据与 AI/人工标签校验；preview 仅记 `preview_uncertified_reasons`）
8. `_upload_videos_and_check_capacity()` → `_background_pressure()`（资源压力）
9. `script_review` → `stabilize` → `score_storyboard` → `synthesize`（必要时 TTS）→ 压力检查
10. `align_audio_video()` → `validate_audio_video_sync()`（需求3/5 的等式校验与容差）→ `_narration_gap_gate()`（纸品五帧）→ `_invariant_gate(stage="plan_complete")` → `final_visual_evidence_gate()`
11. `plan_transitions()` → `prepare_bgm()`（失败返回 `BGM_REQUIRED`）→ `write_draft()`（安全写稿与 post-write 校验）

## 3. 关键不变量
- formal：所有门禁严格；preview：时序未解/证据缺口可出稿，但写入 `preview_uncertified_reasons`，`formal_delivery_allowed=False`。
- 口播段时间等式：`segment_us == audio_duration_us + tail_pad_us`（容差 ≤1 帧，`timing_contract.check_invariants`）
- 源窗口几何链：`0 <= source_start < source_end <= material_duration_us`（零容差；与写入层同尺）
- 最终切片必须覆盖证据区间；证据窗口来自 AI 明确时间段或“审核帧邻域”
- 卫品吸水组三段均可按需加速，写稿须校验动作顺序与实际源窗。普通画面的默认选镜、补选、求解和写稿共用版本化播放政策：非 time_sensitive 的完整放置短窗在已复核窗口内最高 2 倍，不要求先标纯过程；分阶段纯过程优先≤2、最多3倍，关键接触／完成／提起／结果原速。time_sensitive 始终原速，没有过程或完整短窗许可时也原速。旧缓存重验，后端能力不授予加速许可，详见[生产播放规则](../production-playback.md)。
- 预览稿：不得标成正式交付；结果中带 `coverage.certification != CERTIFIED` 与逐条未认证理由。未认证状态以当前报告/交付合同判断，不以历史画面标注代替证据。

## 4. 输入/输出（字段与状态）
- 输入 manifest（默认 AI 模式见 `ai_editor.match_manifest`，legacy 见旧 matcher；共同由 `shot_analyzer.match_manifest` 路由）：
  - AI 模式：`selection_mode=ai_editor`、逐段 `ai_selection` 收据、实际源内容与窗口；引擎保存 `ai_selection_identity.json`，最终 QC v5 重新核对当前切片。
  - 全局：`delivery_mode`（formal/preview）、`temporary_material_analysis`、`preview_unresolved[]`、`visual_missing_matches[]`、`max_source_reuse`、`avoid_adjacent_source_repeat`
  - 段落 `segments[*]`（选镜产物会补齐）
    - 基本：`video` `source_start` `source_end` `duration` `text` `claim_text` `intent/intents`
    - 证据：`visual_requirements` `evidence_tags` `visual_tags` `visual_description/description`
    - 动作语义：`action` `result` `object` `action_complete`
    - 时序契约：`audio_duration_us` `timing_certainty` `video_speed` `window_solution{}` `window_reason`
    - 场景边界：`scene_source_start` `scene_source_end`
    - 多镜：`multi_shot` `span_parts[]`（每段：素材窗口/证据/速度/解）`span_solution{}`
    - 预览占位：`visual_missing` `visual_missing_reason(_code)` `preview_unresolved` `preview_reason` `substitute_reason`
    - 统计/复用：`selection_mode` `degraded_no_match` `selection_score/selection_margin` `source_reuse_count`
    - 其他：`temporary_shot_id` `persist_to_library` `head_waste/tail_waste` `visual_role` `time_sensitive` `cta_visual_evidence{}` `claim_gate{}` `packaging_claim{}`
- 终态 result（常见状态码）：
  - 环境/前置：`ENV_ERROR` `TASK_ALREADY_RUNNING` `MODE_CONFIRMATION_REQUIRED`
  - 口播/选择：`NEED_VOICEOVER` `AUDIO_SELECTION_REQUIRED` `VOICE_SELECTION_REQUIRED` `BGM_REQUIRED` `BGM_PREVIEW_UNAVAILABLE`
  - 视觉/证据：`VISUAL_EVIDENCE_REQUIRED` `VISUAL_MISSING`
  - 时序/不变量：`TIMING_INFEASIBLE` `AUDIO_VIDEO_MISMATCH` `TIMING_INVARIANT_VIOLATION` `PREVIEW_BLOCKED_BY_INVARIANTS`
  - 写稿：`DRAFT_ROOT_MISMATCH` `DRAFT_NOT_CREATED` `DRAFT_INVALID`
  - 成功：`SUCCESS`（可能带 `delivery_mode=preview` 与 `coverage.uncertified_reasons`）
  - 这些状态经 `task_log.result_contract` 归一化为：`terminal_state`（SUCCESS/UNCERTIFIED/BLOCKED/ERROR/DEFERRED）、`failure_class`、`retryable`、`safe_to_continue`、`next_action`

## 5. 依赖模块
`audio_loudness` `bgm_selector` `capacity` `draft_safety` `script_polish` `semantic_gate` `stability` `timing_contract` `voice_tts` `visual_match` `platform_env` `resource_profile` `video_encode` `voice_catalog`；草稿写入依赖 `jianying-editor/scripts/**`。

## 6. 测试
`packages/video-v1.5.3/doubao-jianying-orchestrator/tests/`：`test_capacity_and_sync`、`test_task_control`、`test_timing_contract`、`test_video_decode`、`test_video_encode`、`test_visual_matching_governance`（时序/窗口/复用/预览语义覆盖）。

## 7. 改动检查单
- [ ] 不改变闸门相对顺序；若调整，PR 必须说明理由与回归用例
- [ ] 新状态码同步到本文“4.输入/输出”和 `task_log.result_contract`
- [ ] 预览路径不得产出 PASS；成片/结果带未认证理由
- [ ] 两套测试全绿；必要时补“必拦样例”参数化测试

## 8. 已知坑

默认 `write_draft` 走 `application/headless_production`；可显式选择 `draft_backend=legacy`。
使用 `JY_BACKGROUND_DRAFTS_ONLY=1` 的宿主默认走旧版写稿器，预检和写稿都拒绝显式指定的原生后端。
无头构建的四类明确媒体兼容错误还会以新草稿名自动尝试旧写稿器，准确范围见
[ADR 0005](../adr/0005-writing-qc.md)；不覆盖原稿。其他 `HEADLESS_BUILD_BLOCKED`、
`HEADLESS_TARGET_EXISTS`、`DRAFT_BACKEND_INVALID` 与 `BGM_REQUIRED` 进入阻断合同。
按句验证音频切片从0连续覆盖最终配音末端；一帧容差不能吞掉句尾。画面尾留白
可保留，实际音频长于该句画面时返回时长冲突，不能默默用 `min` 截短。
- 版本闸门必须“下限”判断（见 `LESSONS.md#L-SEED-01`）
- 选镜前必须在 CLI 写入 `delivery_mode`（见 `LESSONS.md#L-SEED-03`）
- 4K HEVC CUDA 解码需 `-threads 1`，否则 NVDEC 静默退回 CPU（见 `LESSONS.md#L-SEED-02`）


## 9. 纸品最终音频闸门

纸品正常选镜入口在预合成阶段完成最终变速/响度/保守边缘处理、真实定长和气口预检；引擎 synthesize 复用同一最终资产。直接引擎构建同样在对齐前完成处理；保留配音只允许既有固定时长处理，不在写稿恢复裁短。

第10步在音画同步检查之后、不变量和最终视觉检查之前执行 _narration_gap_gate。纸品规则 acceptance_max_gap_frames=5 保持不变，量实际音频切片首尾与时间轴间距；空证据、缺音、全静音、探测故障均不放行。headless与legacy写稿器复用已检查的音频，不第二次增益或淡变；检查后音频变化拒绝写入。

状态：NARRATION_GAP_EXCEEDED→timing/replan_narration；NARRATION_AUDIO_UNVERIFIED→timing/replan_narration；NARRATION_GAP_UNVERIFIED及NARRATION_PREPARATION_FAILED→environment/fix_environment。均阻断，retryable=false，不整任务重试。具体选择、代价及冻结边界见 [ADR 0010](../adr/0010-final-narration-gate.md)。

同一句跨多个子镜头时，先按父句合并连续首尾静音，再量句间气口；整段静音子片和时间轴间距都计入。单个静音子片不等于整句全静音，但所有子片均静音仍阻断。
