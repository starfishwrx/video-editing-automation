# Windows 脚本流水线

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。

单条、批量、定时与恢复均从 `scripts/run_grouped.ps1` 读取本机队列。先由剪辑助手按[逐句选镜清单](../packages/video-v1.7.0/doubao-jianying-orchestrator/references/edit_plan.md)提交原片和时间点，程序按真实口播安排镜头，写入完整原片并独立检查成稿。仅提供脚本与目录的新单报 `EDIT_PLAN_REQUIRED`。参见 [ADR 0020](adr/0020-sentence-cut-plan.md)。

## 旧稿继续使用绑定的运行包

隔离候选的普通批次、定时、单条和返修共用分组入口。不要直接启动并排旧包。按 [ADR 0027](adr/0027-frozen-runtime-routing.md) 核对历史工单注册表，恢复旧版仅允许使用已核实的原工单目录。独立安装时由宿主维护 local/runtime-routes.json 和 ACTIVE 的 runtime_routes_sha256。配置与机器绑定，禁止提交到仓库。

- schema 为 1。registry 是所有安装面共用的工单归属目录绝对路径，沿用既有 group_records。packages 以完整 package_sha256 为键，每项给出 root 绝对路径和 engine，后者为 grouped 或 scheduled。目录应为复核过的独立只读代码副本，保留原包所需的可写工作区。禁止用 VERSION 猜测对应关系。
- orders 沿用 grouped.digest(table, record_id.casefold())。每项包含 record_id、task_id、category、work、draft_root 和 state。archived 表示已核实完成，hold 表示保留待处理，open 允许按原规则核验。要核对原稿及 script_revisions 下各修订的 active_contract、task、done 和交付回读。不得用外层汇总自动判定未完成。
- open 的 pins 将相对原工作根的修订路径映射至完整指纹，原目录用点号，路径用斜杠。paused 列出暂停的相对路径。只有全新显式修订才可在没有旧目录时继承 revision_runtime。需要重绑定或资料不完整时停下核实，不能改旧合同或重置计数。
- DryRun 的 pinned 仅表示找到了绑定的入口，具体可复验、可交付或拒绝仍由原包判定。旧 scheduled 的原生预演会写本地摘要，仅在快照上单独验证。恢复前核对对应账号、锁目录和 uv 依赖，确保无绕开公共锁启动的旧进程。退回旧安装前须保留新单的冻结环境。

## 逐句建稿和返修

可一次提交多条任务。每批最多四组，每组两路，全机默认最多 9 条并行制作、1 条独立交付。已有交付重试和新稿能在同一轮并行。需要调整时按[调度设置](production-throughput.md)分别配置，不开多个监督进程。

默认使用 `catalog_draft.plan`。每句提供 `text` 和 `shots`。每个镜头写 `source` 和 `start_s`，可用 `weight` 分配时长，用 `end_s` 锁定原片出点或用 `speed` 指定倍速。每句都给 `audio` 时使用现有音频。每句都省略时才配音。运行时保留 `work/<record_id>/plans/` 下的时间线、配音和音乐凭据。

改未分发稿时只换目标句及必要关联组的镜头，沿用原订单和音轨。确认试跑计划为 `CATALOG_NEW_DRAFT_REVISION` 后查看新旧版的实际切片。普通预览只在本地保存。正式交付单独按 formal 订单执行。

## 查表初稿的正式交付

新稿和定点返修可以直接提交剪辑时间线。在 `catalog_draft.edl` 中给出 EDL 的绝对路径，省略 `draft`。每个 `shots[].source` 指向完整入选视频，`source_start_us`、`source_end_us` 是该文件上的入点和出点，`start_us`、`duration_us` 是在主轨上的位置和时长，单位均为微秒。例如 12 秒素材取第 3 至第 5 秒，放在主轨上播放 1 秒，写稿器保留 12 秒素材并设置两倍速。收稿人可在前后剩余范围内调整剪口。需要转正的素材沿用全片转正缓存，旁白、配乐和字幕沿用时间线。历史 `origin` 中的估算位置只作溯源。

单片取证仅用于点名原片。命令 `analyze-shots` 拒绝目录和多文件，不参与队列调度。已有时间表可供选镜时查阅。

已完成查表剪辑的订单可沿用同一个 Windows 入口。保留原订单的 `record_id`、标题、文案、音色和配乐选择，设 `delivery_mode` 为 `formal`，在 `catalog_draft.draft` 和 `catalog_draft.edl` 中分别给出可编辑草稿目录与对应剪辑时间线的绝对路径。时间线记录每段入选视频的来源区间和放置时间、逐句字幕、旁白、配乐及其订单来源。

这条路径跳过商品素材池准备。程序从成稿回读轨道和媒体，绑定当前订单与实际剪辑，然后由独立 Codex 子代理连看实际裁片、口播时间和相邻镜头，核对跨句实验。检查失败时可以只修指定句或同一次实验，提交新版草稿和时间线。检查通过的订单进入已有的 Windows 验收、归档和飞书写回流程。[验收决策](adr/0005-writing-qc.md#2026-12-03-查表初稿进入正式验收)

纸品正式稿的剪映显示名和 NAS 目录名按[纸品交付命名](../packages/video-v1.7.0/docs/PAPER_PRODUCTION_RULES.md#正式交付命名)生成。填写订单商品字段及任务编号 `row` 以生成稿名。

### 千问决策模型复检

卫品查表稿先按原文和品类规则确定逐句的画面目标。复核会记录当前实际切片呈现了哪些目标。例如，讲面层触感时要看清手和内面接触，讲腿口时要能分辨松紧边的位置。普通品牌介绍可以用同款陈列。有明确指定画面的句子沿用该订单的确认记录，体重和倍数没有实测时另记为未覆盖。复检读取同一份逐句目标。

在包目录加载当前查表任务的千问配置后，用任务目录内的 `task.json` 和原位置的 `catalog_cut_qc.json` 运行。程序读取 Flash 复核过的实际切片，按时间编号抽帧，询问逐句证据以及实验组的倒液、吸收、纸巾接触、提起与结果。若 Flash 当时直接看了视频，两边观察的是同一切片，输入形式分别为视频和抽帧。

```powershell
uv run --locked python -m tools.acceptance.catalog_decision_qc --task D:/example/task.json --flash-report D:/example/report/draft/catalog_cut_qc.json --output D:/example/decision-qc.json
```

复检通过千问配置的 `/systemone` 接口，返回模型、请求回包、分类和概率。结果写入独立的本地文件。此命令只复检旧版报告，默认队列的交付依据见[独立质检](subsystems/visual-matching.md)。

```mermaid
flowchart LR
    Bot[纸品或卫品新单] --> Group[run_grouped.ps1 按工单分组] --> E
    A[Windows 计划任务] --> B[run_grouped.ps1]
    B --> C[grouped + ledger 选择工单并限制重试]
    C --> D[dispatcher 校验清单与运行环境]
    D --> E[按口播时长放置镜头并独立质检]
    E --> F[Windows 四项验收]
    F --> G[formal 通过后按配置分发与回写]
    E --> H[预览或失败: 本地结果与原因]
```

## 运行一轮

从 `packages/video-v1.7.0/` 执行，先用 uv 建立环境，再复制已有配置模板。模型密钥通过进程或私有配置提供。

```powershell
uv sync --locked
New-Item -ItemType Directory -Force work | Out-Null
if (-not (Test-Path work/config.local.ps1)) { Copy-Item examples/config.example.ps1 work/config.local.ps1 }
if (-not (Test-Path work/batch_queue.json)) { Copy-Item examples/queue.example.json work/batch_queue.json }

# 在私有队列中填写真实素材和任务后，先查看本轮计划。
uv run --locked --no-sync pwsh -NoProfile -File scripts/run_grouped.ps1 -DryRun

# 执行完整一轮。
uv run --locked --no-sync pwsh -NoProfile -File scripts/run_grouped.ps1

# 只处理队列中的一条；仍经过相同的调度、建稿、独立质检和交付门禁。
uv run --locked --no-sync pwsh -NoProfile -File scripts/run_grouped.ps1 -RecordId paper-demo-701
```

配置副本保存在忽略的 `work/config.local.ps1`。已有私有配置不要用示例覆盖。默认 Python 为包内 `.venv/Scripts/python.exe`，可用 `-PythonPath` 指定；`-WorkRoot`、`-DraftRoot`、`-QueuePath` 和 `-ConfigPath` 接受绝对路径，支持中文和空格。默认队列是 `<WorkRoot>/batch_queue.json`，默认配置是 `<WorkRoot>/config.local.ps1`。显式参数优先。

队列是 JSON 任务列表，或 `{"tasks": [...]}`。沿用既有 worker 字段：`record_id`、`title`、`script`、`product`、`category`、`sku`、`material_dir`、`count`、`voice`、`bgm` 等。素材目录必须对运行账号可读，支持本机目录和已可访问的共享目录；脚本不依赖宿主私有的挂载辅助文件。任务获取方负责把任务写入此本地队列，本入口不自行拉取飞书任务。

`material_dir` 只用于定位和限制本单允许的文件。可用 `material_sources` 绝对路径白名单进一步收窄范围。任务只读取清单点名的文件。

`delivery_mode` 只能是 `preview` 或 `formal`，省略时按预览处理。预览保留本地草稿和独立质检结果，不进行 NAS 分发或业务表状态回写；预览失败也只记录本地原因。正式模式通过验收后进入配置的 NAS／表格交付；本机留稿可设置 `JY_SKIP_SHIP=1`。NAS 与飞书凭据和路径见包内 `ENVIRONMENT.md`。

分组批次独立执行，跨批共享资源额度。维护原任务时必须使用原工作目录和身份。`run.py build` 是供诊断和嵌入的底层建稿命令，不单独承担队列的独立质检与交付闭环。任务在付费步骤前因环境预检被阻断时，修好配置可从正常入口重试，不消耗建稿尝试次数。

不同批次可以并行。工单锁防止重复执行，资源槽限制全机并发。

## 默认建稿与音乐（1.6.0）

正常入口沿用配音、对齐、完整原片写稿和独立质检。配乐留空自动选曲，显式路径、ID 或名称优先。按实际画面时长生成独立音乐轨，保留选曲记录，正常成功回填同时写入 `BGM名称`。
旧音色确认保留，音乐不再要求试听确认。缺曲或有效源太短会明确阻断。

本机配置需提供 `JIANYING_HEADLESS_ROOT`、`JIANYING_INSTALL_DIR`、
`JY_HEADLESS_FONT`；`JY_DRAFT_ROOT` 指向不占用剪映首页的私有原生草稿库。
队列调度在每条任务调用配音或视觉服务前，按任务实际设置检查后端、字体、媒体工具和配置；`python -m tools.headless_runtime check` 也可单独检查默认后端。
配置示例仍需填写本机路径，不携带官方 DLL、业务缓存或凭据。

独立成稿复核默认使用队列账号登录的本机 Codex CLI。启动前检查[运行配置](../packages/video-v1.7.0/ENVIRONMENT.md)。调用失败、材料缺失、响应无效均不授权分发。

草稿使用原生加密时间轴及字体资源，QC、包验收、NAS 复制、重试和版本归档均
读取当前活动镜像。分发只改新副本内的素材／字体路径，源稿不动；原有正式
正式交付保留四项验收。剪映旧编辑会话不会自动接管。旋转素材在输入准备时单独核对，写稿失败或证据不足时保留错误。

只用后台兼容写稿器时，在本机私有配置中设 `$env:JY_BACKGROUND_DRAFTS_ONLY = '1'`，并移除显式的 `JY_DRAFT_BACKEND=headless`。预检和实际写稿都会拒绝冲突的原生设置。保留可写的草稿目录和媒体工具。关掉此开关后，默认仍用原生后端。

## 注册定时执行

下面的安装脚本把同一个完整入口注册到 Windows 任务计划程序，默认每 5 分钟一轮，可用 `-IntervalMinutes` 修改。运行身份为当前登录用户，使用隐藏窗口，重复触发时忽略并发实例；需要用户保持登录。安装脚本不会立即启动任务。

```powershell
pwsh -NoProfile -File scripts/install_pipeline_task.ps1 -TaskName VideoAutomationPipeline -IntervalMinutes 5
```

安装脚本支持与运行脚本相同的路径参数。执行它会注册或更新指定名称的任务；源码更新和离线测试不会修改本机计划任务。历史 JyPoll/JyRun 入口维持退役状态。

## 状态与恢复

冻结输入与已成稿恢复见 [ADR 0021](adr/0021-retire-automatic-selection.md)。

| 文件 | 用途 |
|---|---|
| `work/pipeline_runs/<run>.json` | 每轮任务计划、跳过原因、阶段结果和异常 |
| `work/pipeline_state.json` | 每条输入的制作与 QC 恢复次数 |
| `work/<record_id>/done.json` | 当前任务结果与交付状态 |
| `work/<record_id>/report/` | 当前工程、剪口与独立质检记录 |
| `work/<record_id>/eval/` | 当前输入、草稿与自动验收结果 |

操作系统锁防止多进程重入。普通预览留在本地，执行中的任务和已交付任务跳过。可重试的制作最多自动尝试两次，已有草稿的质检或交付最多自动恢复两次。每次启动 worker 前记录尝试次数。

缺镜、窗口越界或质检不通过时，保留原错误和有效产物。核对具体句子后定向修订。不要删除调度状态来重放整批。

单条恢复沿用原队列和工作目录，运行 pwsh -NoProfile -File scripts/run_grouped.ps1 -RecordId <record>。

## 自动验收边界

剪辑、合成、看样和视觉质检均通过程序完成。看样视频应包含实际素材、原声、配乐、字幕及最终播放速度。需要人工交接时导出可编辑的剪映工程。

卫品查表编排先通读口播，规划相邻 2–3 句能共同表现的动作。时间线质检按整组的实际播放顺序检查有无重播、跳错部位或错过动作，再核对每句的实帧。吸收和反渗段另按同次实验的顺序检查。

实验末句承接干爽结果时，复核图同时标出上文和目标句的实际帧。前文用于辨认先按压再提起的同一张纸，结果必须在目标句自己的时间范围内仍然看得清。普通组的记录分别说明镜头怎样承接，以及实拍能证明哪些口播内容。

`tools/acceptance` 验证当前输入、运行时身份、草稿包和独立视觉 QC。四项都必须 PASS；正式报告必须明确来自 formal 构建并绑定当前草稿及实际源素材。超时、降级、缺失／非法模式和旧状态字符串均不能放行。NAS 分发、归档和表格成功回写之前都会检查，配置观察标签也不能绕过。

Mac 交接、人工 prepare/collect、Gold 对照放行和旧批准文件已退出运行链。旧合同不能自动转为新合同；缺少构建模式或源绑定的历史报告需要补本次独立 QC，不能手改字段伪造正式来源。离线句级反馈工具仍可用于维护规则，与自动交付无关。

人工审阅只按具体任务要求执行；任务明确要求时MUST完成相应审阅并记录结果，MUST NOT将人审恢复为所有任务的默认分发前提，也MUST NOT用四项自动PASS冒认已完成实际人工审阅。上述关键词按[要求用语与适用范围](../packages/video-v1.7.0/doubao-jianying-orchestrator/references/requirement_levels.md)解释。

运行时身份绑定当前包内文件字节、配置的无头后端及策略元数据，仍不证明成片质量。离线测试和合成草稿验证同样不替代真实画面、声音与剪映可编辑性的观察。

## 恢复同一个任务

- 已有草稿时读取当前合同和实际媒体，续做质检或交付。制作步骤不提供素材重扫选项。
- 缺少指定配乐时，只有原任务停在配乐预检、还没开始制作、业务明确同意改为自动选曲，才可按 `tools/workflow/bgm_preflight_recovery.py` 构造恢复请求。在原任务目录保留原合同和延期回执，补充 `bgm_preflight_recovery_contract.json` 与 `bgm_preflight_recovery_request.json`，并将 `JY_OPERATOR_BGM_AUTO_RECORD` 设为本单记录号。确认计划为 `OPERATOR_BGM_AUTO_AFTER_PREFLIGHT`。其他输入或素材变化不能使用该入口。

纸卫新单并行审核见 [ADR 0028](adr/0028-terra-review.md)。启动独立主审时释放建稿名额，保留同单锁和审片证据，交付仍逐个执行。

## 仅补交付字段

原表与制作输入不一致时保留 TABLE_ORDER_CHANGED。先核对正式验收、NAS 两处路径及引用、原单全部字段和授权范围。普通新单无需配置下面的两个变量。审批凭据由操作人按本次授权保存在私有主机上，禁止从任务队列、历史聊天或其他批次复制。仅限单条原记录恢复，不重发 NAS。

- `JY_CATALOG_ORDER_EVIDENCE` 可指向原表快照索引。按原表和本单配乐回执核验空曲名对应的本地曲目，卫品另支持附带行号的本地标题。其他变动继续拦截。
- 需要在原表文案或曲名与制作内容不同、或已确认旧稿换版时，从已授权原单使用 `JY_CATALOG_TABLE_APPROVAL` 指向 JSON。按 `orders[record_id]` 给出原拒绝回执中的 `record_id`、`task_identity`、`target_identity`，原运行 `run_id`，本单授权凭据编号 `authorization`，完整原表字段对象 `original`，拒绝字段列表 `fields`，以及回执中草稿文件的实际路径 `destination`。只能处理脚本文案、BGM名称和草稿文件这三类明确差异。再次读取原表两次并比对，其他变化停止。仅写草稿文件、任务状态、成片状态，核对读回。保留原拒绝回执和审批附件，收到写入确认后只能重试读取。结束后移除进程级参数。
- 历史合同支持 `packages[摘要]` 使用 `engine`、绝对路径 `archive` 和 `archive_sha256`。受控包 ZIP 从包根展开，带发布清单。加载失败时保留原单并核对备份，禁止转交当前版本重新从头执行。
