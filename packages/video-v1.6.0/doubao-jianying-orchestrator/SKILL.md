---
name: doubao-jianying-orchestrator
description: 接收正常剪辑单、已有剪映稿的定向返工及中断恢复。适用于同款批量对看开头、动作与卖点复核，以及从确认版预览交付引用完整原片的剪映工程。按业务反馈选用现有 Windows 工具，从实际落稿画面核验结果。
---

# Doubao/Jianying orchestrator v1.6.0

## 接单与返工试验

同一批同款开头撞景、动作切断、卖点疑似选错，或预览确认后要求按完整原片交工程时，按[同款批量返工与长素材交付](references/batch_rework.md)对看实播，逐条决定沿用、重切或换源，并核对实际交付版本。

先确认运营指的是哪份稿、哪句原文，希望观众在画面里看见什么。实验只在另存的草稿和独立工作目录中运行，原始素材与已有音轨作为输入。

- **正常建稿。** 有确认过的商品、文案、素材清单和制作要求时，委托现有 Windows 流水线建稿，使用流水线的时间计算、写稿和独立成稿质检。
- **改已有稿。** 从指定的父稿、成功匹配报告和真实音轨定位目标句。先看当前实际切片，再查本单允许的原片及有来源的观察。根据反馈选择同源重切、换源或指出缺失的画面。提交候选编号、原片起止秒、能支持的画面和还缺什么。若一句与邻句构成连续动作，按关联组复核。由选镜工具重验提议并生成新的匹配凭据，用已核验的配音恢复写稿。在实际新稿中检查目标与组外镜头、音轨、字幕和音乐，并送独立质检。相关入口见[局部补选和写稿恢复](references/runtime_contract.md)与[单句展示预览](../../../docs/shot-selling-point-value.md)。
- **继续中断单。** 读取当前任务最后一次有效的阶段记录。已有合法匹配和冻结音频时从写稿恢复，已有草稿时复核该稿或续做尚未完成的验收。保留原尝试的付费请求和重试记录。

交回可编辑新稿时，列出实际改了哪句、哪几秒、独立质检结果以及需要人看的地方。遇到无解的句子，给出已查素材、缺少的动作或结果，以及原音轨允许的时长。试单质量与人工修剪时间分别记录。

收到“动作重复、卖点没对上”这类意见时，先连看目标句和前后两镜，记下观众已看过的动作。找能在原句时长内看清的一项具体表现，说明原片哪一刻能看到结果，再把新镜头接回原片试听。普通展示句可以通过[实验单句适配器](orchestrator/selection/directed_display.py)提交。相连动作和具体卖点句沿用各自的选镜与复核流程。

用户提供示例成片时，按[参考成片学习与动作组句](references/reference_editing.md)拆出动作阶段、参数展示和语义切点，再映射到本单素材。保留原音轨做新旧试听对照，从实际落稿核对短动作和句首承接；通过预览后仍走正式冻结、独立QC与交付读回。

规范性关键词见[要求用语与适用范围](references/requirement_levels.md)。MUST/MUST NOT用于既有硬约束，SHOULD用于方法偏好，MAY用于可选行为；默认参数及legacy历史规则保持各自范围。

纸品生产规则见包根`docs/PAPER_PRODUCTION_RULES.md`：13类语义视觉合同共用于分析、AI选镜和独立QC；
口播默认1.3倍、清洁画面优先1.3倍、硬切、实际气口不超过5帧、字幕像素X=0/Y=-528。
规则身份改变后旧AI观察和QC不自动复用。分段AI视频生成仅为素材制作规范，本包不新增生成服务。

完成标准：产出可打开、媒体可读、旁白与画面时长匹配、字幕内容正确的剪映草稿，
并记录独立视觉 QC 的结果。当前产物必需的视觉判断失败或证据不足时保留待审状态，不虚报正式完成；候选失败与素材准备的有界排除按下文分别处理。
整个项目使用 Windows 完整流水线入口 `scripts/run_pipeline.ps1`，由 `tools/workflow/scheduled.py` 调用现有 dispatcher，串起素材理解、选镜、TTS、建稿、独立视觉 QC、Windows 检查和合格交付。定时脚本运行这条完整流水线，不另建人工交接或审核子流程。
源码合并以代码审查和离线回归为准，生产安装与真实成片验收分别记录。
哈希只用于需要复用的缓存或运输完整性，不要求源码、模型快照、提示词、拼图和收据逐层签名。

正式质量与故障恢复合同见
[references/production_quality_and_lessons.md](references/production_quality_and_lessons.md)。
formal MUST NOT 用 settled/lead_in/黑屏冒充完整动作；MUST NOT 将派生卖点标签报告成视觉重看。

新任务默认使用`ai_editor`：先安排具体卖点，再用同商品包装、拆包及本体展示承接
普通介绍/钩子，后者正常匹配。体验表达允许贴切展示，明确性能结果及数值比较仍须
画面支持。具体卖点句MUST至少有一个具体卖点成立，其他项只备注；零支持MUST拒选。旧词表不裁决新模式语义，最终切片使用当前独立视觉质检合同，旧报告需按当前草稿和规则重新核验。
调用链、逐轮8候选、缓存及显式legacy回滚见包根`docs/AI_EDITOR.md`。

新队列的备注编号及复用策略MUST按[AI编辑合同](../docs/AI_EDITOR.md#新队列与ai编辑的规则边界)冻结；素材复用默认每源2次，任务MAY以显式正整数覆盖，旧冻结恢复不强加新默认。普通 AI 窗口须遵守显式任务速度上限。可选排序观察、局部补看窗口和混合补选分别按该合同处理，MUST NOT借辅助排序或组内合格绕过最终独立QC。

卫品吸水实验必须按顺序看清同一次实验的倒液、液体被吸收、纸巾接触巾体后提起并展示是否沾液。三个阶段均可按配音时长加速，无固定倍速上限。
单句和跨句共用这项规则。缺段、顺序不符、纸巾验证被手掌代替或成片看不清时，应重新选材；仍无可用镜头就报缺。
默认使用已有GLM/Qwen图片调用；MUST在写稿前重验、写后回读，独立QC MUST完整同组复核。
跨文件实验组的定向修复MUST重新确认组关系并锁定已接受邻句的实际切片；普通连续组替换成员时按现有合同重规划整组。无解MUST停止，MUST NOT降级成独立句拼接。
普通完整放置短窗保留≤2倍许可及原卖点结论继承。

卫品实验配对与局部变速的显式预览入口仍是`python -m tools.weipin_experiment optimize`。
复用配对、固定时间线和已复核motion，或用`phase-template`保存定向复核的动作区间；
同一次实验可跨文件。复核实际输出帧，吸收状态至少可见 300 毫秒，提纸结果至少可见 15 帧。普通完整短窗按自身≤2倍放置许可处理。
程序保留配音/句长/字幕/BGM及组外画面，输出源窗变化和实际帧倍率；逐句相位滞后仍需复核。
此入口不会启用生产队列或授予正式交付，参数与阶段规格见包根`docs/AI_EDITOR.md`。

会议功能：先按音色表锁定 speaker，再应用一次 TTS 倍速（显式1.0有效）；兼容“真人播客女1.2”和“真人播客女1.2倍速”，裸整数不从名称拆走。
新 AI 草稿字幕MUST沿用原文，按完成倍速、静音和响度处理后的每句 TTS 音频真实时长写入。
同一句跨多个镜头MUST只显示一次；长口播先规划成可读句段，再合成，MUST NOT按字数伪造词级时间。
不使用 ASR，不下载识别模型，也不把识别错字写回文案。普通画面共用版本化生产播放规则：已复看纯过程优先≤2倍、最高3倍，关键动作/结果/未知阶段原速；旧计划重验并仅重选受影响句，不重识别素材；
原素材中后段取段和去重不得挤掉唯一卖点证据。通过程序剪辑、合成并播放有声带字幕的视频，按实际口播时间逐帧核对卖点。需要人接手时导出可编辑剪映工程，字幕写统一原生轨。标准任务一文案一视频。人工参考字段评价保持 unknown。

近期人工审稿对应的打分、选镜与实验组句行为见包根
`docs/SELECTION_REVIEW_20261022.md`。语义观察和实际窗口先于去重；包装标称只支持对应标称，不替代功能实验。

legacy 的 QC v3 响应、旧场景重排复验及历史人工反馈回放见包根
`docs/QUALITY_CONTRACT_FIXES.md` 和 `docs/sentence-review.md`。
旧 QC 报告不能自动获得新合同认证；未定义合同先校准判据，不直接要求补拍。

这是视频自动化执行引擎，不包含业务账号、机器路径或生产日志。

草稿素材丢失、NAS/ZIP 交付或加密历史稿恢复，先读
[草稿分发与生成版恢复](references/draft_delivery_and_recovery.md)。
相对运输包MUST先import到最终位置才能作为可直接使用的本地稿；共享交付MUST检查实际绝对路径。旧加密编辑会话的时间轴MUST NOT自动换成旧明文，
仅在用户确认恢复原始生成版并满足恢复合同后，才MAY使用包内 `tools.draft_delivery restore-generated`；当前原生稿按自身codec合同处理。

正常分发MUST走 `ship_one` 的官方收集流程与授权 finalizer；多版本归档MUST使用自身最终媒体路径。安装后MUST运行 `tools.delivery_runtime` 对 pipeline 与 skills 两个执行面逐文件核对，MUST NOT仅凭 VERSION 或目录存在报告分发成功。行为和恢复边界见包根 `docs/NAS_DELIVERY_STABILITY.md`。

用户确认修复有效并要求合入包时，读
[已验证修复合入发布包](references/validated_fix_to_release.md)，
使用包内 `tools.release_package` 完成清单、ZIP 和全新解压验收。
局部交付修复选 `--checks delivery`；发版 PR 选 `--checks full`，
无需每次局部改动都运行全量测试。

部署时由宿主环境提供：

- `JY_SKILL_ROOT`、`JY_DRAFT_ROOT`、`JY_INSTALL_ROOT`
- `JY_NAS_SHARE`、`JY_NAS_USER`、`NAS_PASSWORD`
- `LARK_BASE_TOKEN`

引擎职责：素材理解、语义分段、证据匹配、稳定切片、字幕写入、草稿结构校验和可回放证据生成。它不负责把视觉业务规则升级为通用 Diaodu/RDM 规则。

执行边界：

1. MUST先生成素材理解和匹配证据，再写入草稿。
2. 当前产物必需的视觉判断失败、证据不足或独立QC未通过时，MUST阻断正式 `PASS`。候选调用失败MUST保持unknown。素材准备中少量不可审计回答、或两次 HTTP 200 均有 JSON 语法或字段错误的初识与读字回答，MAY 按包根[AI编辑合同](../docs/AI_EDITOR.md#素材准备的有界恢复)带警告排除对应镜头。输入错误、传输失败及超预算仍须阻断。
3. MUST保留已完成稿和 deferred indices，仅重做失败语义段及其合同要求重验的关联组；跨文件实验组与普通连续组分别按上述恢复边界处理。
4. 正式分发和表格成功回写前MUST验证明确formal来源、当前输入、运行身份、草稿包、当前草稿真实独立QC PASS及完整Windows检查；预览或来源未知MUST NOT转正。明确授权的未认证预览另按预览合同交付。
5. 版本号MUST从运行时实际文件回读，MUST NOT在提示词中手写版本。

安全继续与恢复：

- 编排器默认单任务运行；上一个任务没有完整结束收据，或结果不是
  `SUCCESS`，就停在当前任务，不自动进入下一条。
- `result.json` / `last_result.json` 使用固定的 terminal_state、failure_class、
  retryable、safe_to_continue、next_action 和 parent_run_id 合同；失败后的新
  attempt MUST关联父 run。
- 环境失败只重做预检；语义失败只消费已有分析做匹配或人工确认；写稿和桌面验收
  分别从对应阶段恢复，不重新做视觉分析。
- 视觉服务瞬态错误的调用级重试MUST遵守现有最多一次预算；凭据、路径、编码和余额错误MUST直接停机。素材不可审计回答的额外重问与原始运行的阶段恢复分别按各自合同计数，MUST NOT混成同一预算或通过重启清零。
- 视觉默认直连火山 Ark `glm-5.3-flash`（`JY_VISION_TRANSPORT=volc_glm`），密钥放
  `ARK_API_KEY`（或 `JY_VOLC_API_KEY`）。批次与槽位并发默认 20。GLM 别名为 `glm` / `volc`；
  千问使用 `qwen` / `qwen_compatible` 及 `JY_QWEN_*`。所有选镜策略只走这两类直连，
  Codex CLI、Anthropic 与 CCSwitch 调用已移除；旧通道和未知值直接拒绝。
  文字复核和 `JY_AI_EDITOR_QWEN` 保留，配置见包根 `ENVIRONMENT.md`。
  完整默认型号是 GLM-5.3-Flash，不是 GLM-5.3 或 ChatGLM3。媒体解码默认全部走 GPU（`JY_GPU_DECODE_CODECS=*`，
  单帧默认开启），显存不足或槽位超时仍回退 CPU。
- `draft_write` 只接受 `semantic_match` 产生的成功嵌套结果；原始 manifest 或损坏缓存
  MUST NOT作为恢复输入。桌面诊断失败保持 `DESKTOP_IMPORT_BLOCKED` / `PACKAGE_NOT_ACTIVE`。
- 批量跳过MUST由操作者显式设置 `JY_TASK_SKIP_CURRENT=1`，并先写入
  `DEFERRED` 收据。
- 批量 `done.json` MUST同时带有 `task_id`、`manifest_sha256`、`runtime` 和
  `task_log`；`task_log` 指向的 report 根目录下MUST存在带 `task_finished` 事件的
  `result.json`/`events.jsonl`，否则继续队列会停在当前任务。
- 队列选择后的生成前预检会验证包版本、素材目录与视频池、草稿根目录父路径和脚本；
  预检失败MUST直接写 `ENVIRONMENT_PRECHECK_FAILED`，MUST NOT触发 TTS、视觉分析或建稿。

历史 JyPoll/JyRun 已退役；`jy_poll.ps1` 与 `run_task.template.ps1` 仅作立即失败的迁移提示。
整个项目通过 `scripts/run_pipeline.ps1` 执行本地队列；`-DryRun` 只检查/规划，不调用生产阶段。配置沿用 `examples/config.example.ps1` 和私有 `work/config.local.ps1`，读取已有 `JY_WORK_ROOT`、`JY_DRAFT_ROOT` 等环境变量；默认配置路径为 `-WorkRoot` 下的 `config.local.ps1`。显式 `-PythonPath`、`-WorkRoot`、`-DraftRoot`、`-QueuePath` 参数优先，可用 `-ConfigPath` 指定本地文件；默认Python为包内 `.venv/Scripts/python.exe`，部署建议显式提供。
Windows 计划任务调用同一个完整流水线入口；`scripts/install_pipeline_task.ps1` 仅在明确执行注册时设置任务，源码更新不会自动注册、启用或替换已有生产脚本。并发运行通过文件锁互斥，运行状态和收据保留在所配置工作根的 `pipeline_state.json` 与 `pipeline_runs/`。
单条隔离任务仍可使用 manifest CLI；素材或模型失败从相应阶段恢复，保留已有TTS和选镜证据，不把旧预览来源默认改成formal。

命令、运行路径和验收合同见 [references/runtime_contract.md](references/runtime_contract.md)。
预览留空补镜和这次生产踩过的坑见 [references/preview_gap_and_pitfalls.md](references/preview_gap_and_pitfalls.md)。
卫品 1.5.2 历史踩坑（含旧 preview/settled 口径）见包内 `docs/WEIPIN_1.5.2_PITFALLS.md`，仅作历史参考。

旧场景剪辑规则（legacy / v1.5.3；全局配音默认值仍适用）：

- 规则分两层：`orchestrator/rules/global.json` 所有品类都守，`weipin.json` / `zhipin.json` 只放该品类自己的指令。品类按 `category` 字段，没有时按商品名识别。卫品指令只用于卫品。
- 默认硬切、不加转场；配音去首尾静音，全局不留句间气口（`max_gap_frames=1` / `tail_pad_s=0`）；卫品配音 1.2 倍速。
- 卫品场景（吸水实验、撕包装、透灯光、荧光测试、正面指产品、背标、面层）在选镜后按动作相位重新定窗，结果看 `scene_rules_report.json`。
- 同一任务的不同版本尽量不用同一批镜头；台账在 `work/.cache/shot_usage_*.json`。

旧预览降级（legacy / v1.5.1）：

- 正式模式仍按 `DIRECT → ACCEPTABLE_DEGRADED → MATERIAL_GAP`。降级镜不能抢走已有直证。棉、一条顶多片、侧漏、囤货量感这些硬口播没有直证就保持缺口，不能用包装特写冒充。
- 预览可以先按规则留下最多 3 句黑屏。超出 3 句的，只用还没出现过的已就绪镜头补上。剩下的黑屏再用和图文相关的镜头或产品展示镜填上。没有未用过的源文件时，才允许重复最合适的那条，并标成 `REUSE`。这些补镜不是证据，草稿仍是未认证预览。
- 自动预览不得把表格改成已完成。操作者看过效果、明确接受后，才可以替换上一版链接。之后的本地重跑不得把已完成改回生成失败。
