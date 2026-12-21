---
name: doubao-jianying-orchestrator
description: 纸品及通用商品短视频剪辑。根据已知原片逐句选镜，提交批量剪映草稿、独立实播质检和指定句返修。适用于抽纸、卷纸、厨房纸、湿厕纸和参考片复剪。
---

# Doubao/Jianying orchestrator v1.6.0

接单先核对任务表和商品。纸品新单指定 `category: zhipin`，其他已确认的通用商品用 `category: general`。卫品表、卫生巾、护垫或安睡裤的任务直接使用[卫品剪辑](../weipin-video-editing/SKILL.md)。混批逐条分流，恢复旧稿沿用冻结品类。

纸品成片按口播核对实际切片。抽取看纸张从包内抽出，擦拭看接触、擦拭到擦净，湿强看沾湿后受力的过程和结果。返工回报原句、改动秒数及独立质检结论。预览交有声视频，正式工程按订单指定目录交付并回读素材引用和任务状态。
## 新单怎么剪

先读[逐句选镜与返修](references/edit_plan.md)。助手对照订单、同款历史稿和已确认的原片时间点，为每句原文选定一个或多个镜头，写到私有队列的 `catalog_draft.plan`。程序完成配音、按时长放置、字幕、配乐和整段原片建稿，再用 `qwen3.8-flash` 独立检查实际切片。纸品和卫品都用同一份[队列样例](../examples/queue.example.json)。

同款批量先共用已确认的素材信息，逐条核对脚本及开场差异。缺画面就指出缺哪句、哪个动作和哪一拍。禁止遍历商品目录、把整库拆成逐文件任务或在失败后自动补扫。返修只换失败句及必要关联组的镜头，复用配音和配乐。保留原稿与复核原判。

## 接单与返工试验

同一批同款开头撞景、动作切断、卖点疑似选错，或预览确认后要求按完整原片交工程时，按[同款批量返工与长素材交付](references/batch_rework.md)对看实播，逐条决定沿用、重切或换源，并核对实际交付版本。

先确认运营指的是哪份稿、哪句原文，希望观众在画面里看见什么。实验只在另存的草稿和独立工作目录中运行，原始素材与已有音轨作为输入。

- **正常建稿。** 按清单建稿。已具备完整可追溯的正式剪辑时间线时，直接用 `catalog_draft.edl` 接入。
- **改已有稿。** 从指定的父稿、成功匹配报告和真实音轨定位目标句。先看当前实际切片，再查本单允许的原片及有来源的观察。根据反馈选择同源重切、换源或指出缺失的画面。提交候选编号、原片起止秒、能支持的画面和还缺什么。若一句与邻句构成连续动作，按关联组复核。由选镜工具重验提议并生成新的匹配凭据，用已核验的配音恢复写稿。在实际新稿中检查目标与组外镜头、音轨、字幕和音乐，并送独立质检。相关入口见[局部补选和写稿恢复](references/runtime_contract.md)与[单句展示预览](../../../docs/shot-selling-point-value.md)。
- **继续中断单。** 读取当前任务最后一次有效的阶段记录。已有合法匹配和冻结音频时从写稿恢复，已有草稿时复核该稿或续做尚未完成的验收。保留原尝试的付费请求和重试记录。

交回可编辑新稿时，列出实际改了哪句、哪几秒、独立质检结果以及需要人看的地方。遇到无解的句子，给出已查素材、缺少的动作或结果，以及原音轨允许的时长。试单质量与人工修剪时间分别记录。

收到“动作重复、卖点没对上”这类意见时，先连看目标句和前后两镜，记下观众已看过的动作。找能在原句时长内看清的一项具体表现，说明原片哪一刻能看到结果，再把新镜头接回原片试听。普通展示句可以通过[实验单句适配器](orchestrator/selection/directed_display.py)提交。相连动作和具体卖点句沿用各自的选镜与复核流程。

用户提供示例成片时，按[参考成片学习与动作组句](references/reference_editing.md)拆出动作阶段、参数展示和语义切点，再映射到本单素材。保留原音轨做新旧试听对照，从实际落稿核对短动作和句首承接；通过预览后仍走正式冻结、独立QC与交付读回。

规范性关键词见[要求用语与适用范围](references/requirement_levels.md)。MUST/MUST NOT用于既有硬约束，SHOULD用于方法偏好，MAY用于可选行为；默认参数及legacy历史规则保持各自范围。

纸品生产规则见包根`docs/PAPER_PRODUCTION_RULES.md`：13类语义视觉合同共用于分析、AI选镜和独立QC；
口播默认1.3倍、清洁画面优先1.3倍、硬切、实际气口不超过5帧、字幕像素X=0/Y=-528。
规则身份改变后旧AI观察和QC不自动复用。分段AI视频生成仅为素材制作规范，本包不新增生成服务。

完成标准是能打开草稿、引用完整可读的原片、旁白与画面时长匹配、字幕原文正确。独立视觉质检检查成稿和连续动作组。证据不足时保留待审，源码验证、生产安装和真实成片验收分别记录。
正式质量与故障恢复合同见
[references/production_quality_and_lessons.md](references/production_quality_and_lessons.md)。
formal MUST NOT 用 settled/lead_in/黑屏冒充完整动作；MUST NOT 将派生卖点标签报告成视觉重看。

先给具体卖点安排清楚的动作和结果，再给介绍句安排同款展示。逐句检查备注和承诺，数字与包装文字须在实际画面可读。普通完整短窗沿用不超过两倍的要求，实验组另按品类规则逐相核验。原片有证据而成稿没有播到时，要改入出点再审。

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

执行时核对当前订单、选镜清单、音轨和实际草稿。正式分发前要求明确的 formal 来源、当前输入和运行身份、草稿包、独立质检及 Windows 验收全部通过。预览和未知来源不得转正。版本号从运行时文件读取。

安全继续与恢复：

- 正常队列按记录独立调度，未通过的订单保留失败句和原因。已有草稿继续质检，已通过质检的稿件只续未完成的交付。
- 宿主在私有配置提供千问直连模型、地址及密钥。缺配置时先修预检，不换服务、不扩大选镜范围。
- 旧单步入口遇到没有完整收据的上一个任务时停住，保留原阶段与次数。
- 批量跳过MUST由操作者显式设置 `JY_TASK_SKIP_CURRENT=1`，并先写入
  `DEFERRED` 收据。
- 批量 `done.json` MUST同时带有 `task_id`、`manifest_sha256`、`runtime` 和
  `task_log`；`task_log` 指向的 report 根目录下MUST存在带 `task_finished` 事件的
  `result.json`/`events.jsonl`，否则继续队列会停在当前任务。
- 预检核对版本、脚本、选中的文件和运行环境。没有清单或指定的完整时间线时，新单报 `EDIT_PLAN_REQUIRED`。

历史 JyPoll/JyRun 已退役；`jy_poll.ps1` 与 `run_task.template.ps1` 仅作立即失败的迁移提示。
整个项目通过 `scripts/run_pipeline.ps1` 执行本地队列；`-DryRun` 只检查/规划，不调用生产阶段。配置沿用 `examples/config.example.ps1` 和私有 `work/config.local.ps1`，读取已有 `JY_WORK_ROOT`、`JY_DRAFT_ROOT` 等环境变量；默认配置路径为 `-WorkRoot` 下的 `config.local.ps1`。显式 `-PythonPath`、`-WorkRoot`、`-DraftRoot`、`-QueuePath` 参数优先，可用 `-ConfigPath` 指定本地文件；默认Python为包内 `.venv/Scripts/python.exe`，部署建议显式提供。
Windows 计划任务调用同一个完整流水线入口；`scripts/install_pipeline_task.ps1` 仅在明确执行注册时设置任务，源码更新不会自动注册、启用或替换已有生产脚本。并发运行通过文件锁互斥，运行状态和收据保留在所配置工作根的 `pipeline_state.json` 与 `pipeline_runs/`。
旧稿只使用与原订单绑定的证据做诊断和定向恢复。单文件观察命令仅接收一条明确指定的原片。

命令、运行路径和验收合同见 [references/runtime_contract.md](references/runtime_contract.md)。

旧场景剪辑规则（legacy / v1.5.3；全局配音默认值仍适用）：

- 通用规则从 `orchestrator/rules/global.json` 读取，纸品另加载 `zhipin.json`。
- 默认硬切、不加转场；配音去首尾静音，全局不留句间气口（`max_gap_frames=1` / `tail_pad_s=0`）。
- 同一任务的不同版本尽量不用同一批镜头；台账在 `work/.cache/shot_usage_*.json`。

旧预览降级（legacy / v1.5.1）：

- 正式模式仍按 `DIRECT → ACCEPTABLE_DEGRADED → MATERIAL_GAP`。降级镜不能抢走已有直证。具体规格、性能或数量口播没有直证就保持缺口，不能用包装特写冒充。
- 预览可以先按规则留下最多 3 句黑屏。超出 3 句的，只用还没出现过的已就绪镜头补上。剩下的黑屏再用和图文相关的镜头或产品展示镜填上。没有未用过的源文件时，才允许重复最合适的那条，并标成 `REUSE`。这些补镜不是证据，草稿仍是未认证预览。
- 自动预览不得把表格改成已完成。操作者看过效果、明确接受后，才可以替换上一版链接。之后的本地重跑不得把已完成改回生成失败。
