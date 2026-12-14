# Windows 脚本流水线

整个项目按 Windows 脚本运行。定时任务启动同一个入口，读取本地任务队列，完成素材分析、选镜、配音、剪映草稿、独立视觉 QC 和配置的交付。Python 功能模块用于维护和测试，运行只调用本机程序与 GLM／千问 API。

## 查表初稿的正式交付

新稿和定点返修可以直接提交剪辑时间线。在 `catalog_draft.edl` 中给出 EDL 的绝对路径，省略 `draft`。每个 `shots[].source` 指向完整入选视频，`source_start_us`、`source_end_us` 是该文件上的入点和出点，`start_us`、`duration_us` 是在主轨上的位置和时长，单位均为微秒。例如 12 秒素材取第 3 至第 5 秒，放在主轨上播放 1 秒，写稿器保留 12 秒素材并设置两倍速。收稿人可在前后剩余范围内调整剪口。需要转正的素材沿用全片转正缓存，旁白、配乐和字幕沿用时间线。历史 `origin` 中的估算位置只作溯源。

先用 `orchestrator.cli analyze-shots` 单独入库并生成 `material_catalog.json`。单独分析只看素材。已入库的同一原片可以按内容摘要复用。剪辑任务读取当次文案、配音时长、素材表和同商品使用记录来编排，再产出可编辑稿。素材事实看不清时保留对应区间及疑点，后续可按原片时间点补录。[素材入库与选镜](adr/0016-window-catalog.md)

已完成查表剪辑的订单可沿用同一个 Windows 入口。保留原订单的 `record_id`、标题、文案、音色和配乐选择，设 `delivery_mode` 为 `formal`，在 `catalog_draft.draft` 和 `catalog_draft.edl` 中分别给出可编辑草稿目录与对应剪辑时间线的绝对路径。时间线记录每段入选视频的来源区间和放置时间、逐句字幕、旁白、配乐及其订单来源。

这条路径跳过商品素材池准备。程序从成稿回读轨道和媒体，绑定当前订单与实际剪辑，然后用 `qwen3.8-flash` 检查每句话的画面及跨句实验。检查失败时可以只修指定句或同一次实验，提交新版草稿和时间线。检查通过的订单进入已有的 Windows 验收、归档和飞书写回流程。[验收决策](adr/0005-writing-qc.md#2026-12-03-查表初稿进入正式验收)

纸品正式稿的剪映显示名和 NAS 目录名按[纸品交付命名](../packages/video-v1.6.0/docs/PAPER_PRODUCTION_RULES.md#正式交付命名)生成。填写订单商品字段及任务编号 `row` 以生成稿名。

### 千问决策模型复检

卫品查表稿先按原文和品类规则确定逐句的画面目标。复核会记录当前实际切片呈现了哪些目标。例如，讲面层触感时要看清手和内面接触，讲腿口时要能分辨松紧边的位置。普通品牌介绍可以用同款陈列。有明确指定画面的句子沿用该订单的确认记录，体重和倍数没有实测时另记为未覆盖。复检读取同一份逐句目标。

在包目录加载当前查表任务的千问配置后，用任务目录内的 `task.json` 和原位置的 `catalog_cut_qc.json` 运行。程序读取 Flash 复核过的实际切片，按时间编号抽帧，询问逐句证据以及实验组的倒液、吸收、纸巾接触、提起与结果。若 Flash 当时直接看了视频，两边观察的是同一切片，输入形式分别为视频和抽帧。

```powershell
uv run --locked python -m tools.acceptance.catalog_decision_qc --task D:/example/task.json --flash-report D:/example/report/draft/catalog_cut_qc.json --output D:/example/decision-qc.json
```

复检通过千问配置的 `/systemone` 接口，返回模型、请求回包、分类和概率。结果写入独立的本地文件。正式交付沿用原 Flash 验收和读回流程。

```mermaid
flowchart LR
    A[Windows 计划任务或手动运行] --> B[run_pipeline.ps1]
    B --> C[scheduled: 选择本轮任务与限制重试]
    C --> D[dispatcher: 素材分析与制作]
    D --> E[worker: 草稿与独立视觉 QC]
    E --> F[Windows 四项验收]
    F --> G[formal 通过后按配置分发与回写]
    E --> H[预览或失败: 本地结果与原因]
```

## 运行一轮

从 `packages/video-v1.6.0/` 执行，先用 uv 建立环境，再复制已有配置模板。模型密钥通过进程或私有配置提供。

```powershell
uv sync --frozen
New-Item -ItemType Directory -Force work | Out-Null
if (-not (Test-Path work/config.local.ps1)) { Copy-Item examples/config.example.ps1 work/config.local.ps1 }
if (-not (Test-Path work/batch_queue.json)) { Copy-Item examples/queue.example.json work/batch_queue.json }

# 在私有队列中填写真实素材和任务后，先查看本轮计划。
pwsh -NoProfile -File scripts/run_pipeline.ps1 -DryRun

# 执行完整一轮。
pwsh -NoProfile -File scripts/run_pipeline.ps1

# 只处理队列中的一条；仍经过相同的调度、建稿、独立质检和交付门禁。
pwsh -NoProfile -File scripts/run_pipeline.ps1 -RecordId example-product-a
```

配置副本保存在忽略的 `work/config.local.ps1`。已有私有配置不要用示例覆盖。默认 Python 为包内 `.venv/Scripts/python.exe`，可用 `-PythonPath` 指定；`-WorkRoot`、`-DraftRoot`、`-QueuePath` 和 `-ConfigPath` 接受绝对路径，支持中文和空格。默认队列是 `<WorkRoot>/batch_queue.json`，默认配置是 `<WorkRoot>/config.local.ps1`。显式参数优先。

队列是 JSON 任务列表，或 `{"tasks": [...]}`。沿用既有 worker 字段：`record_id`、`title`、`script`、`product`、`category`、`sku`、`material_dir`、`count`、`voice`、`bgm` 等。素材目录必须对运行账号可读，支持本机目录和已可访问的共享目录；脚本不依赖宿主私有的挂载辅助文件。任务获取方负责把任务写入此本地队列，本入口不自行拉取飞书任务。

需要固定已有逐句配音时，任务可在 `manifest.segments` 中提供按顺序排列的 `{"text": "原句", "audio": "绝对音频文件路径", "audio_mode": "file"}`；`script` 仍须完整填写，逐句拼接必须与原文一致。每句都须提供真实可读的音频，字段只接受这三项，不导入旧选镜或自报时长。入口在素材视觉分析前校验文件；使用原音频及实测时长，不重新合成。缺失、损坏或文案不一致会明确阻断。

需要固定素材范围时，可在任务中提供非空的 `material_sources` 绝对路径列表；素材准备和建稿共用该列表，目录中后来增加的文件不会自动加入。清单缺失、重复、不可读或与素材索引筛选结果冲突时会阻断，不自动扩大范围。

`delivery_mode` 只能是 `preview` 或 `formal`，省略时按预览处理。预览保留本地草稿和独立质检结果，不进行 NAS 分发或业务表状态回写；预览失败也只记录本地原因。正式模式通过验收后进入配置的 NAS／表格交付；本机留稿可设置 `JY_SKIP_SHIP=1`。NAS 与飞书凭据和路径见包内 `ENVIRONMENT.md`。

查表任务可用 `manifest.allow_partial_selling_points: true` 请求预览。当每句都已选到可审计且顺序有效的原片窗时，资料未证实的主张留在报告中，稿件继续进入本地回看和独立质检。任何缺镜、非法时序或正式交付仍按各自的证据要求处理。

单条任务、整批和计划任务都通过上述入口及同一个 dispatcher。`run.py build` 是供诊断和嵌入的底层建稿命令，不单独承担队列的独立质检与交付闭环。任务在付费步骤前因环境预检被阻断时，修好配置可从正常入口重试，不消耗建稿尝试次数。

同一机器已有另一轮运行时，新一轮返回可重试的 `DISPATCH_SUPERVISOR_BUSY_RETRY`，不异步借用对方的配置。当前轮结束后从原入口重试，定时运行也会在下一轮重新选择任务。旧版遗留的异步提交文件会保留并报 `LEGACY_SUBMISSION_REQUIRES_RECOVERY`：需先核对原任务的运行、草稿和阶段收据，再决定恢复或跳过，不能自动重放。

## 默认建稿与音乐（1.6.0）

正常入口沿用现有素材分析、选镜、配音、对齐和独立 QC，`engine.write_draft`
默认调用无头后端。BGM 空值统一自动选曲，显式路径、ID、标题优先；依据最终
画面时长生成独立音乐轨，保留选曲记录，正常成功回填同时写入 `BGM名称`。
旧音色确认保留，音乐不再要求试听确认。缺曲或有效源太短会明确阻断。

本机配置需提供 `JIANYING_HEADLESS_ROOT`、`JIANYING_INSTALL_DIR`、
`JY_HEADLESS_FONT`；`JY_DRAFT_ROOT` 指向不占用剪映首页的私有原生草稿库。
队列调度在每条任务调用配音或视觉服务前，按任务实际设置检查后端、字体、媒体工具和配置；`python -m tools.headless_runtime check` 也可单独检查默认后端。
配置示例仍需填写本机路径，不携带官方 DLL、业务缓存或凭据。

每次任务的结果记录实际版本、选镜策略及配置来源。显式 `JY_SELECTION_MODE` 若覆盖默认 `ai_editor`，运行时会提示；`legacy` 只按显式配置使用，新策略失败不会自动切回。素材诊断命令 `analyze-shots --no-vision` 不是正式建稿入口。

草稿使用原生加密时间轴及字体资源，QC、包验收、NAS 复制、重试和版本归档均
读取当前活动镜像。分发只改新副本内的素材／字体路径，源稿不动；原有正式
四项 PASS 门禁保留。旧加密编辑会话不被该新流程自动接管。明确检测到旋转媒体元数据等无头后端不兼容时，自动尝试一次 legacy writer；缺素材、磁盘、锁或质检失败不触发回退。

只用后台兼容写稿器时，在本机私有配置中设 `$env:JY_BACKGROUND_DRAFTS_ONLY = '1'`，并移除显式的 `JY_DRAFT_BACKEND=headless`。预检和实际写稿都会拒绝冲突的原生设置。保留可写的草稿目录和媒体工具。关掉此开关后，默认仍用原生后端。

## 注册定时执行

下面的安装脚本把同一个完整入口注册到 Windows 任务计划程序，默认每 5 分钟一轮，可用 `-IntervalMinutes` 修改。运行身份为当前登录用户，使用隐藏窗口，重复触发时忽略并发实例；需要用户保持登录。安装脚本不会立即启动任务。

```powershell
pwsh -NoProfile -File scripts/install_pipeline_task.ps1 -TaskName VideoAutomationPipeline -IntervalMinutes 5
```

安装脚本支持与运行脚本相同的路径参数。执行它会注册或更新指定名称的任务；源码更新和离线测试不会修改本机计划任务。历史 JyPoll/JyRun 入口维持退役状态。

## 状态与恢复

冻结输入、任务级次数与阶段恢复预算的架构选择见 [ADR 0009](adr/0009-frozen-input-recovery.md)；下文维护实际运行合同。

| 文件 | 用途 |
|---|---|
| `work/pipeline_runs/<run>.json` | 每轮任务计划、跳过原因、阶段结果和异常 |
| `work/pipeline_state.json` | 每条输入的制作与 QC 恢复次数 |
| `work/<record_id>/done.json` | 当前任务结果与交付状态 |
| `work/<record_id>/report/` | 分析、选镜、独立 QC 与失败证据 |
| `work/<record_id>/eval/` | 当前输入、草稿与自动验收结果 |

操作系统锁防止多进程重入。已完成、正在执行、普通预览和确定性失败会跳过；明确可重试的制作最多尝试两次，保留草稿的 QC／交付最多自动恢复两次，每条任务在实际启动素材准备或 worker 前持久化一次尝试次数；共享素材的等待任务不预扣。恢复按已有阶段复用素材、配音和草稿，交付恢复复用已通过质检并走现有 finalizer。同一记录的输入变化不能重置次数，必须使用新记录或显式定向恢复。不要删除整个状态文件来重放全部任务。

选镜服务超时/限流的制作重试改为阶段恢复：复用冻结的配音、句长、素材分析及完成的候选观察，仅补失败调用。每次原始运行持久记录一次恢复预算，中断也不清零；缓存缺失、输入变化或预算耗尽直接停止，不回到完整build。选镜完成后的BGM/写稿超时保留匹配结果。恢复产物和原始运行身份见[运行时与恢复](subsystems/runtime-and-recovery.md)。

指定配音和音乐在选镜及建稿期间按文件字节核对，变化时停止而不自动重建。旧的选镜恢复快照若指定音乐却没有音乐身份，需人工核对并显式处理，不会自动把当前文件冒充原曲。

有明确修复后，可使用现有入口定向恢复：`python -m tools.batch_dispatch resume --queue <queue.json> --work-root <work> --record-id <id> --stage qc`。制作缺失才使用 `--stage build`，不会因定时器重复触发而无限重建。

## 自动验收边界

剪辑、合成、看样和视觉质检均通过程序完成。看样视频应包含实际素材、原声、配乐、字幕及最终播放速度。需要人工交接时导出可编辑的剪映工程。

卫品查表编排先通读口播，规划相邻 2–3 句能共同表现的动作。时间线质检按整组的实际播放顺序检查有无重播、跳错部位或错过动作，再核对每句的实帧。吸收和反渗段另按同次实验的顺序检查。

实验末句承接干爽结果时，复核图同时标出上文和目标句的实际帧。前文用于辨认先按压再提起的同一张纸，结果必须在目标句自己的时间范围内仍然看得清。普通组的记录分别说明镜头怎样承接，以及实拍能证明哪些口播内容。

`tools/acceptance` 验证当前输入、运行时身份、草稿包和独立视觉 QC。四项都必须 PASS；正式报告必须明确来自 formal 构建并绑定当前草稿及实际源素材。超时、降级、缺失／非法模式和旧状态字符串均不能放行。NAS 分发、归档和表格成功回写之前都会检查，配置观察标签也不能绕过。

Mac 交接、人工 prepare/collect、Gold 对照放行和旧批准文件已退出运行链。旧合同不能自动转为新合同；缺少构建模式或源绑定的历史报告需要补本次独立 QC，不能手改字段伪造正式来源。离线句级反馈工具仍可用于维护规则，与自动交付无关。

人工审阅只按具体任务要求执行；任务明确要求时MUST完成相应审阅并记录结果，MUST NOT将人审恢复为所有任务的默认分发前提，也MUST NOT用四项自动PASS冒认已完成实际人工审阅。上述关键词按[要求用语与适用范围](../packages/video-v1.6.0/doubao-jianying-orchestrator/references/requirement_levels.md)解释。

运行时身份绑定当前包内文件字节、配置的无头后端及策略元数据，仍不证明成片质量。离线测试和合成草稿验证同样不替代真实画面、声音与剪映可编辑性的观察。

### 夜间故障恢复补充

已确认静态图与少量不可审计镜头按[ADR0012](adr/0012-bounded-material-recovery.md)有界处理；共享商品交接保留排除输入绑定且累计预算。素材准备错误摘要提供实际缺项与候选报告，任务终态保留时序/语义等阶段代码。局部QC可自动优先补看同镜头遗漏区间，原音轨和独立QC保持不变。已用完预算或没有足够动作证据时仍停止，参见[失败映射与验证边界](plans/20261110-overnight-recovery.md)。

## 恢复同一个任务

- 选镜进程中断后，先用 `-DryRun` 确认 `RESUME_INTERRUPTED_SELECTION`。只有原进程已退出、原合同和进度仍匹配并有剩余次数时才续跑。
- 缺少指定配乐时，只有原任务停在配乐预检、还没开始制作、业务明确同意改为自动选曲，才可按 `tools/workflow/bgm_preflight_recovery.py` 构造恢复请求。在原任务目录保留原合同和延期回执，补充 `bgm_preflight_recovery_contract.json` 与 `bgm_preflight_recovery_request.json`，并将 `JY_OPERATOR_BGM_AUTO_RECORD` 设为本单记录号。确认计划为 `OPERATOR_BGM_AUTO_AFTER_PREFLIGHT`。其他输入或素材变化不能使用该入口。
- 少量分类与卖点冲突可用 `JY_OPERATOR_CLASSIFICATION_REPAIR_RECORD` 指定记录，按 `tools/workflow/selection_recovery.py` 核对失败收据、缓存及安装版本。只用原回答，无法核实时停止。三种恢复均沿用原预算，之后仍需完整质检。
