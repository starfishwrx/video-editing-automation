# Windows 脚本流水线

整个项目按 Windows 脚本运行。定时任务启动同一个入口，读取本地任务队列，完成素材分析、选镜、配音、剪映草稿、独立视觉 QC 和配置的交付。Python 功能模块用于维护和测试，运行只调用本机程序与 GLM／千问 API。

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

从 `packages/video-v1.5.3/` 执行，先用 uv 建立环境，再复制已有配置模板。模型密钥通过进程或私有配置提供。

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

独立执行 `tools.eval_bootstrap` 冻结输入时，标准队列的 `material_dir` 即为素材目录；只有显式提供 `material_dir_z` 时才优先使用后者。两个字段都为空时直接报 `MATERIAL_DIRECTORY_MISSING`，不会扫描当前工作目录。商品身份仍按原任务的 `material_dir` 核对。

需要固定已有逐句配音时，任务可在 `manifest.segments` 中提供按顺序排列的 `{"text": "原句", "audio": "绝对音频文件路径", "audio_mode": "file"}`；`script` 仍须完整填写，逐句拼接必须与原文一致。每句都须提供真实可读的音频，字段只接受这三项，不导入旧选镜或自报时长。入口在素材视觉分析前校验文件；使用原音频及实测时长，不重新合成。缺失、损坏或文案不一致会明确阻断。

需要固定素材范围时，可在任务中提供非空的 `material_sources` 绝对路径列表；素材准备和建稿共用该列表，目录中后来增加的文件不会自动加入。清单缺失、重复、不可读或与素材索引筛选结果冲突时会阻断，不自动扩大范围。

`delivery_mode` 只能是 `preview` 或 `formal`，省略时按预览处理。预览保留本地草稿和独立质检结果，不进行 NAS 分发或业务表状态回写；预览失败也只记录本地原因。正式模式通过验收后进入配置的 NAS／表格交付；本机留稿可设置 `JY_SKIP_SHIP=1`。NAS 与飞书凭据和路径见包内 `ENVIRONMENT.md`。

单条任务、整批和计划任务都通过上述入口及同一个 dispatcher。`run.py build` 是供诊断和嵌入的底层建稿命令，不单独承担队列的独立质检与交付闭环。任务在付费步骤前因环境预检被阻断时，修好配置可从正常入口重试，不消耗建稿尝试次数。

同一机器已有另一轮运行时，新一轮返回可重试的 `DISPATCH_SUPERVISOR_BUSY_RETRY`，不异步借用对方的配置。当前轮结束后从原入口重试，定时运行也会在下一轮重新选择任务。旧版遗留的异步提交文件会保留并报 `LEGACY_SUBMISSION_REQUIRES_RECOVERY`：需先核对原任务的运行、草稿和阶段收据，再决定恢复或跳过，不能自动重放。

素材分析中的无效请求、鉴权或余额错误保持不可自动重试；只有明确的限流、网络或超时等暂态错误才可恢复，并继续遵守原调用账本。服务商提供格式安全的错误代码时，调用记录会保留该代码；对已知错误消息只记录固定的诊断提示，不保存自由文本错误或响应正文。提示仅用于定位，不能代替核实或改变重试预算。千问请求日志的适用范围和不包含响应正文的限制见[官方错误说明](https://platform.qianwenai.com/docs/api-reference/preparation/error-messages)。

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

正式单稿任务在选镜中进程退出、来不及留下终态回执时，原调度入口可以报告 `RESUME_INTERRUPTED_SELECTION`。它核对原输入和运行身份，确认 worker 和选镜进程都已退出，并要求已有无终态的选材检查点、完整素材分析和配音快照。实际恢复绑定原 worker run，记入同一制作账本，仅从冻结选镜阶段继续。坏回执、已消耗的恢复或尝试回到素材准备都会阻断。草稿、独立质检、归档和飞书回写照常验收。

独立质检遇到千问内容审核拦截时，质检报告把该批次标为 `CONTENT_INSPECTION_BLOCKED`，记录该请求的不可重试状态并保留原草稿。该批次仍缺独立证据，须先核实素材或服务商处理结果，再进行新的正式质检。错误含义见[千问错误说明](https://platform.qianwenai.com/docs/api-reference/preparation/error-messages)。

有明确修复后，可使用现有入口定向恢复：`python -m tools.batch_dispatch resume --queue <queue.json> --work-root <work> --record-id <id> --stage qc`。制作缺失才使用 `--stage build`，不会因定时器重复触发而无限重建。

## 自动验收边界

`tools/acceptance` 验证当前输入、运行时身份、草稿包和独立视觉 QC。四项都必须 PASS；正式报告必须明确来自 formal 构建并绑定当前草稿及实际源素材。超时、降级、缺失／非法模式和旧状态字符串均不能放行。NAS 分发、归档和表格成功回写之前都会检查，配置观察标签也不能绕过。

Mac 交接、人工 prepare/collect、Gold 对照放行和旧批准文件已退出运行链。旧合同不能自动转为新合同；缺少构建模式或源绑定的历史报告需要补本次独立 QC，不能手改字段伪造正式来源。离线句级反馈工具仍可用于维护规则，与自动交付无关。

人工审阅只按具体任务要求执行；任务明确要求时MUST完成相应审阅并记录结果，MUST NOT将人审恢复为所有任务的默认分发前提，也MUST NOT用四项自动PASS冒认已完成实际人工审阅。上述关键词按[要求用语与适用范围](../packages/video-v1.5.3/doubao-jianying-orchestrator/references/requirement_levels.md)解释。

运行时身份绑定当前包内文件字节、配置的无头后端及策略元数据，仍不证明成片质量。离线测试和合成草稿验证同样不替代真实画面、声音与剪映可编辑性的观察。

### 夜间故障恢复补充

已确认静态图与少量不可审计镜头按[ADR0012](adr/0012-bounded-material-recovery.md)有界处理；共享商品交接保留排除输入绑定且累计预算。素材准备错误摘要提供实际缺项与候选报告，任务终态保留时序/语义等阶段代码。局部QC可自动优先补看同镜头遗漏区间，原音轨和独立QC保持不变。已用完预算或没有足够动作证据时仍停止，参见[失败映射与验证边界](plans/20261110-overnight-recovery.md)。

### 素材准备与交付排查

| 现象 | 处理与边界 |
| --- | --- |
| 标准任务已有 `material_dir`，冻结输入却找不到素材 | 检查运行版本是否已支持 `material_dir`；新版优先显式 `material_dir_z`，其次使用 `material_dir`，两者均空时明确失败。身份核对仍以原单为准。 |
| 素材请求返回 HTTP 400，却被标成可重试 | 保留调用账本与服务商请求 ID，按终态处理；新版可记录安全格式的服务商错误代码，或将已知错误消息映射成固定提示，不能根据 HTTP 400 猜测具体原因。旧记录若没有这些信息，不会凭空补出。 |
| 包装读字返回空对象或缺少镜头编号 | 新提示词要求完整对象，并在允许的校验重试中带上准确编号；仍无法得到合法回答时按既有有界排除规则处理，超预算或缺少必需证据时阻断。 |
| 相关镜头的重叠证据区间超过单句时长 | 卫品中角色为 `other` 且未绑定连续组的卖点，可先对一个有短窗线索的候选重新定位并复看；仅新观察通过原求解与最终质检后才可使用。不能直接裁掉旧证据。 |
| 多句候选扩展中断后，已完成的句子没有及时保存 | 逐句保存完成的观察与覆盖情况，同时持久化必须重新编辑的状态；恢复时继续未完成的句子，不能跳过完整候选池的二次审阅。 |
| 完整倒液的稀疏首看把已开始的倒液标为背景 | 不能直接删除背景或沿用旧起点；只有前段能以有界密集源帧覆盖时，才在既有格式重问预算内重新观察。仍需整组动作、时序和独立质检通过。 |
| 密集观察将杯子入镜误当作液体开始流入 | 要求以实际可见液流或液滴接触为起点，无法看清时保持不确定；未展示的边界仍阻断，不凭提示词认定事实。 |
| 实验组观察使用未定义的证据类型 | 在模型提示中列出合同允许的精确类型；继续验证每句真实画面、实验对应关系及所有证据区间，未知类型仍拒绝。 |
| 配对观察将提起过程和结果展示填成重叠区间 | 提示观察者按实际可见帧分别标注动作及结果的边界；看不清则保留不确定，继续使用原有阶段顺序校验和调用预算。 |
| 商品介绍句被同时标为介绍和具体卖点 | 保留模型列出的全部卖点，将该句按卖点要求做真实画面复核；不得因分类冲突直接删去卖点或视为质检通过。 |
| 已冻结任务因上述分类冲突阻断 | 操作者可针对单条任务提交绑定原回执、模型答复、素材报告和已安装修复版本的恢复请求；原输入和阶段预算必须未变，库存答复仅可读缓存，后续仍走完整匹配、质检与交付。其他语义失败不因此获得重试资格。 |
| 原单指定音乐在曲库中没有匹配 | 保留原单并停止该任务；取得可核实的曲目 ID/文件，或由任务方明确允许自动选曲后按新输入冻结。若原轮只在音乐预检阻断且尚未开始制作，可走下述定向恢复；不得静默换曲或清零次数。 |
| 成功后的业务反馈中仍留有旧失败回执 | 先核对该记录的原始反馈和实际失败通知收据；保留人工修改。读取和更新不是原子操作，没有条件更新能力时不要声称可安全自动清除并发写入。 |

这些源码修复经过针对性离线回归；实际部署、真实任务的成功率和成片验收应分别记录，不能由测试通过推断。

### 原指定音乐缺失后的授权恢复

仅当业务方明确同意改为自动选曲，且原轮的唯一调度结果是 `bgm` 阶段的 `BGM_REQUIRED_NO_MATCHING_TRACK`、任务已显式 `DEFERRED`、原制作、质检及交付尝试数均为零、未产生草稿和交付，才可申请此恢复。新任务与原 `task.json` 除 `bgm: null` 和指向该 `DEFERRED` 回执的 `parent_run_id` 外必须完全一致；重新冻结后的素材路径和哈希必须与原冻结合同逐项相同。操作者在任务目录放置新冻结合同副本 `bgm_preflight_recovery_contract.json` 和 `bgm_preflight_recovery_request.json`：后者包含 `schema: bgm_preflight_recovery_v1`、`record_id`、`authorization: operator_approved_auto_bgm`、原任务文件、延期回执、父调度结果、原冻结合同和新冻结合同的 SHA-256（分别为 `original_task_sha256`、`deferred_receipt_sha256`、`parent_summary_sha256`、`original_contract_sha256`、`revised_contract_sha256`），以及新任务规范 JSON 的 SHA-256 `revised_input_key`。显式设置 `JY_OPERATOR_BGM_AUTO_RECORD` 为该记录号后先 DryRun；只有 `OPERATOR_BGM_AUTO_AFTER_PREFLIGHT` 才表示满足准入，实际启动时会再验一次并把前后输入哈希及父回执写入原调度账本。原回执、冻结合同和重试预算继续保留，后续仍须通过完整质检与正式交付。缺失或变更任一证据时不得以此入口恢复。
