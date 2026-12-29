---
name: doubao-jianying-orchestrator
description: 纸品及通用商品短视频剪辑。根据已知原片逐句选镜，提交批量剪映草稿、独立实播质检和指定句返修。适用于抽纸、卷纸、厨房纸、湿厕纸和参考片复剪。
---

# Doubao/Jianying orchestrator v1.7.0

## 新单统一从查表开始

本品类的订单填写 `category=zhipin`。先读安装包根的 `ACTIVE_VIDEO_RUNTIME.json`（如已部署）与 [Bot 命令说明](../tools/catalog_bot/README.md)。工作目录为完整安装包根。只看到技能联接时，先定位安装根，再从锁定包读取相邻文件。派给其他助手时传本批绝对路径、同版技能、素材表、记录范围及授权范围。

先核对飞书任务表和真实记录 ID、商品、SKU、原文、画面要求、音轨、原片范围、已有草稿和交付状态。仅对新批次按说明填写 orders.json。旧批次从 status 开始，缺少新式批次锁的旧工单按原工作目录和登记合同核验，严禁另建工单重投。先设置本批目录 $batch、同款已核实素材表 $table 及记录 ID $rid。

~~~powershell
uv run --locked python -m tools.catalog_bot init $batch --orders "$batch/orders.json"
uv run --locked python -m tools.catalog_bot bank $batch --source $table
~~~

助手自己读同款表、看候选片段，逐句安排先后顺序和入出点，填写 `picks/<record_id>.json`。检查同批开场前三镜。禁止整库重扫、自动选镜或拿相似商品补缺。缺镜只停止受影响的记录。程序将选镜编译为 `catalog_draft.plan`，按实测音轨生成 `catalog_draft.edl`。保留同款白名单和原始配音。

~~~powershell
uv run --locked python -m tools.catalog_bot check $batch --record $rid
uv run --locked python -m tools.catalog_bot local $batch --record $rid
uv run --locked python -m tools.catalog_bot status $batch --record $rid
~~~

核对预演为 `engine=grouped` 后再执行 local。独立 Codex 子代理逐句审实际裁片与前后衔接，读取 `catalog_agent_qc.json` 及匹配的运行号。失败只改相关句，关联实验整组连看，再在 local 增加 `--repair` 和从 1 开始的句号。未认证、失败或复看证据缺失不准交付。仅在原单为 formal、有本次明确授权且验收通过时运行 `uv run --locked python -m tools.catalog_bot ship $batch --record $rid`。预览只留本地。出现 TABLE_ORDER_CHANGED 先核对原 NAS 回执和表字段，禁止重发、覆盖源文案或沿用旧授权。

后台由 `scripts/run_grouped.ps1` 执行。新 Bot 不直接调用它，也不从实验目录启动旧脚本。入口按单量分成最多四组，每组分配两路制作预算，制作完成后释放制作名额，独立主审和密集复看均请求 Terra（medium），按全机视觉额度并行审核。全机共享制作上限与视觉额度，逐条合格后另走单路交付。直接提交新批次，无需等待其他批次、扫描进程、换槽位目录或删锁。查询读本批 `work/pipeline_runs/`、`work/batch_dispatch_progress.jsonl` 和每单 `done.json`。重复订单查原工作目录，`ORDER_ALREADY_BOUND` 或 `LEGACY_ORDER_USE_ORIGINAL_RUN` 时回原单核对，禁止改 ID 绕过。分组任务中断先查 status，再用原批次和 `--record` 续跑，保留冻结证据和重试次数。质检失败先修稿，交付失败复用通过稿和回执。预览、跳过交付、未通过或缺证据都不能报正式完成。正式结果逐单核对独立 QC、共享草稿及飞书写入和读回。恢复原订单也走分组入口。保留原工单目录、草稿和验收记录。

接单先核对任务表和商品。纸品新单指定 `category: zhipin`，其他已确认的通用商品用 `category: general`。卫品表、卫生巾、护垫或安睡裤的任务直接使用[卫品剪辑](../weipin-video-editing/SKILL.md)。混批逐条分流，恢复旧稿沿用冻结品类。

纸品成片按口播核对实际切片。抽取看纸张从包内抽出，擦拭看接触、擦拭到擦净，湿强看沾湿后受力的过程和结果。返工回报原句、改动秒数及独立质检结论。预览交有声视频，正式工程按订单指定目录交付并回读素材引用和任务状态。
## 新单怎么剪

先读[逐句选镜与返修](references/edit_plan.md)。助手对照订单、同款历史稿和已确认的原片时间点，为每句原文选定一个或多个镜头，写到私有队列的 `catalog_draft.plan`。程序完成配音、按时长放置、字幕、配乐和整段原片建稿，再启动独立 Codex 子代理实审全稿切片和相邻动作。纸品和卫品都用同一份[队列样例](../examples/queue.example.json)。

同款批量先共用已确认的素材信息，逐条核对脚本及开场差异。缺画面就指出缺哪句、哪个动作和哪一拍。禁止遍历商品目录、把整库拆成逐文件任务或在失败后自动补扫。返修只换失败句及必要关联组的镜头，复用配音和配乐。保留原稿与复核原判。

## 接单与返工试验

同一批同款开头撞景、动作切断、卖点疑似选错，或预览确认后要求按完整原片交工程时，按[同款批量返工与长素材交付](references/batch_rework.md)对看实播，逐条决定沿用、重切或换源，并核对实际交付版本。

先确认运营指的是哪份稿、哪句原文，希望观众在画面里看见什么。实验只在另存的草稿和独立工作目录中运行，原始素材与已有音轨作为输入。

- **正常建稿。** 按清单建稿。已具备完整可追溯的正式剪辑时间线时，直接用 `catalog_draft.edl` 接入。
- **改已有稿**　先找出父稿中目标句的实际切片和音轨。对照本单可用原片，修订 `plan` 对应句或提交修订后的完整 `edl`。回看前后切点，核对其余镜头、音轨、字幕和配乐。新版本重新质检。
- **继续中断单**　先核对任务、原稿和当前收据。已有草稿时只续未完成的质检或交付。没有草稿时先核对选镜清单或完整时间线。缺少画面依据时指出缺口并停止该单。

交回可编辑新稿时，列出实际改了哪句、哪几秒、独立质检结果以及需要人看的地方。遇到无解的句子，给出已查素材、缺少的动作或结果，以及原音轨允许的时长。试单质量与人工修剪时间分别记录。

收到“动作重复、卖点没对上”的意见时，连看目标句和前后两镜，确认哪些动作已经出现。找能在原句时长内看清的另一项具体表现，记录原片中看见结果的时间，修订对应镜头后连贯试听。

用户提供示例成片时，按[参考成片学习与动作组句](references/reference_editing.md)拆出动作阶段、参数展示和语义切点，再映射到本单素材。保留原音轨做新旧试听对照，从实际落稿核对短动作和句首承接；通过预览后仍走正式冻结、独立QC与交付读回。

规范性关键词见[要求用语与适用范围](references/requirement_levels.md)。MUST/MUST NOT用于既有硬约束，SHOULD用于方法偏好，MAY用于可选行为；默认参数及legacy历史规则保持各自范围。

纸品的动作、画面和数字要求见包根 [纸品生产规则](../docs/PAPER_PRODUCTION_RULES.md)。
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
不使用 ASR 回写口播。完整保留必要动作和结果。调整播放速度后，按实际配音重新核对可用窗口、动作完整性和字幕时长。
原素材中后段取段和去重不得挤掉唯一卖点证据。通过程序剪辑、合成并播放有声带字幕的视频，按实际口播时间逐帧核对卖点。需要人接手时导出可编辑剪映工程，字幕写统一原生轨。标准任务一文案一视频。人工参考字段评价保持 unknown。

历史稿的检查报告只适用于原版本。目标画面、规则或原片有变化时，重新核对受影响的实际输出。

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
- 使用队列账号登录的 Codex CLI。核对 catalog_agent_qc.json 中的逐句帧号、时间码、节奏及返修位置。调用失败保留未认证，核实原因后从原目录续审。
- 旧单步入口遇到没有完整收据的上一个任务时停住，保留原阶段与次数。
- 批量跳过MUST由操作者显式设置 `JY_TASK_SKIP_CURRENT=1`，并先写入
  `DEFERRED` 收据。
- 批量 `done.json` MUST同时带有 `task_id`、`manifest_sha256`、`runtime` 和
  `task_log`；`task_log` 指向的 report 根目录下MUST存在带 `task_finished` 事件的
  `result.json`/`events.jsonl`，否则继续队列会停在当前任务。
- 预检核对版本、脚本、选中的文件和运行环境。没有清单或指定的完整时间线时，新单报 `EDIT_PLAN_REQUIRED`。

旧的轮询脚本和单任务模板已移除。
新 Bot 从本文开头的统一命令接单。程序内部参数和已绑定的历史工单恢复见包内 `ENVIRONMENT.md`。
计划任务统一使用分组脚本。开发验证不注册计划任务。
旧稿只使用与原订单绑定的证据做诊断和定向恢复。单文件观察命令仅接收一条明确指定的原片。

命令、运行路径和验收合同见 [references/runtime_contract.md](references/runtime_contract.md)。
