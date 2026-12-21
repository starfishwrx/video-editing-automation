# 测试策略

改动逐句选镜时，从活包根运行 `uv run --locked python -X utf8 -m unittest discover -s tests -p test_edit_plan.py -v`。清单绑定、窗口越界、实测音轨、修订和预览隔离需要保留行为验证。改动交付或共享输入合同时继续跑下方的全量验证。

目标：让后续 agent 知道「什么算验证完成」，而不是只复制一条命令。

2026-11-11 展示动作窗口增量：最终包级356项、编排器1623项全通过。新增回归覆盖入点/落点、跨句整体证据、父窗口与恢复预算、动态优先、真实裁切核验、动作QC事件隔离及同源修正独立试放。私有历史缓存完成默认建稿、诊断解码与示例动作对照，包含一次人工反馈的局部恢复；原配音/邻句/历史文件保持分别核验。模型阶段时间是采样估计，曾出现开盖结果误判，不把模型PASS或诊断渲染当作人工/正式交付验收。合同见[ADR0013](adr/0013-presentation-action-windows.md)。

同步最新main后的完整Windows回归为包级361项、编排器1653项。最后的短窗候选许可对齐另跑展示39项、AI编辑85项、恢复63项、连续组70项；远端CI对最终提交全量复验。新增独立acceptance加载、定时worker展示组收据、冻结邻句、正向复看但时长仍无解、宽证据失败后的替代动作及≤2倍放置口径回归。

商品变化主体合同收敛后，最终完整Windows回归为包级361项、编排器1655项。展示41项包含指点/相机运动拒绝、前后状态不变拒绝、v1/v2旧收据读取、新v3重裁及父类型/主体约束。语义字段仍由模型观察填写，结构化通过不代表实际动作通过；历史样例需对实际裁切补做画面对照。

动态失败不得被可行静态候选提前覆盖的修复后，最终完整Windows回归为包级361项、编排器1656项；新增行为回归同时验证静态替代确实可行、动态原行未被静默替换且原失败交外层恢复。

主动动态替换及逐句语义收据、Qwen纯文本JSON模式收敛后，完整Windows回归为包级361项、编排器1660项；架构检查通过。新增回归覆盖逐句备注/冻结、数量规格保守保护、已有本句像素事实零调用复用、缺失或否定sentence_fit拒绝、最终组装/收据绑定，以及请求body与缓存身份隔离；实际模型和视频效果另验。

普通展示放置复核限定父像素窗口之后，编排器完整1661项通过；新增0.6秒口播/1.2秒实窗的2倍放置及原句收据用例，原速去重重选37项也通过。缺父窗/超窗保留新语义复核，未放宽去重门禁。

## 0. 日常按改动范围验证

单模块小改动默认跑对应模块及直接调用方；跨模块、公共合同、正式质量／交付门禁变化才跑完整两套。PR 的 CI 保持全量，发版在最终解压目录跑一次全量。本地已完成对应验证且代码没有再改时，不为提交或安装重复运行同一套全量；发版仍须验证全新解压包。安装后只做入口与依赖回读、必要的实际案例检查。

执行顺序：先准备锁定依赖、FFmpeg/ffprobe 和 UTF-8 控制台；定向检查 → 独立审阅 → 定向修正 → 最终一次全量。新增运行模块/测试辅助文件先加入 Git 索引，再跑 git-tracked-only 冷启动。不要在审阅尚未收敛时提前启动整套；已有最终结果不因 commit、push 或安装而另起同一轮本地全量。

修改自动 BGM 时，按以下命令检查选曲和无头建稿。

```powershell
uv run --frozen python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -p "test_*bgm.py" -q
uv run --frozen python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -p test_default_headless.py -q
uv run --frozen python -X utf8 -m tools.check_architecture
```

范围不确定或涉及共享接口时使用全量。失败后先定向验证修复；最终是否重跑全量由新增改动范围决定。

按实际故障决定测试去留。只复述配置、模拟已退出执行链的内部函数或重复相同结果的用例可以删除。同一行为的多种输入可用 `subTest` 共用断言，失败时标出具体输入。会写文件或修改计划的样例需要独立数据。若失败阶段或恢复动作不同，分别验证。

例如，选镜规则变化和口播间隙超限都应进入冻结配音恢复，两种输入在 `tests/test_selection_stage_resume.py` 中共用阶段断言。调度器是否允许再次建稿由 `tests/test_scheduled_pipeline.py` 验证。预览、质检和正式交付还需分别检查实际结果。

## 1. 完整离线回归（跨模块／门禁／发版）

在活包根执行（必须用 uv）：

```powershell
cd packages/video-v1.6.0
uv sync --frozen
uv run --frozen python -X utf8 -m unittest discover -s tests -q
uv run --frozen python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -q
uv run --frozen python -X utf8 -m tools.check_architecture
```

| 套件 | 覆盖什么 |
|---|---|
| `packages/video-v1.6.0/tests` | 包级工具：交付、NAS portable、合包、环境合同等 |
| `.../doubao-jianying-orchestrator/tests` | 引擎闸门、选镜、场景规则、时序、音画、CLI 合同 |

**通过标准**：两套 discover 退出码 0。两套测试均从当前维护包根目录运行。

## 1.1 GitHub 离线 CI 与示例

`.github/workflows/ci.yml` 在 PR、`main` push 和手动触发时使用 Windows / Python 3.11、uv 与冻结锁文件运行上述两套测试，另核对 CLI `--help` 与 `examples/manifest.preview.json` 的 JSON 语法。两套 discover 在独立 Windows job 并行，`fail-fast: false`；两者固定 checkout 同一个事件 SHA。稳定聚合检查名仍为 `Windows Python 3.11`，使用 always 并仅接受整个矩阵 success，失败/取消/意外跳过不放行。三个触发都全量，不以 PR head 或 artifact 自报替代 main 回归，选择与代价见 [ADR 0011](adr/0011-layered-offline-validation.md)。CI 不注入生产密钥，不执行真实模型/TTS、NAS/飞书或生产部署。workflow 文件不等于仓库已开启必须通过检查的分支保护，维护者需在 Settings 中单独设置。

媒体测试前使用已有 `run.py setup-ffmpeg` 准备绿色 FFmpeg/ffprobe，并将路径传入 runner 后续步骤。依赖准备允许下载可执行文件；离线回归指不调用业务模型/服务，不表示 runner 已预装媒体工具。字幕 ASR 为显式注入，模型权重和真实任务数据不进 CI。

文档中的合成视频/`analyze-shots --no-vision` 示例见 `docs/quickstart.md`，可在准备 FFmpeg 后本地验证；它验证素材解析与抽帧，不作为视觉效果验收。模型、prompt 或选镜逻辑变更还需单独记录真实图片观察和人工审阅。

## 2. 定向回归（小改动默认）

任务验收和草稿包校验集中在 `tests/test_production_eval.py`。队列与验收模块的导入边界在 `tests/test_modular_architecture.py`。纸品逐句审看结论与回执的对应关系在编排器 `test_ai_editor.py` 中验证，预设的审看结论只能验证程序如何处理判断。

模块边界检查：活包根运行 `uv run --frozen python -X utf8 -m tools.check_architecture`。`tests/test_modular_architecture.py` 验证旧/新导入共享状态、纯合同不加载引擎、中文空格路径副本资源、独立文件加载规则与反向依赖拒绝。`test_closed_loop_entrypoints.py` 覆盖两个旧入口、任意 cwd、importlib 独立命名空间、非 PASS、预览转正式和四项当前证据拦截；`test_queue_contracts.py` 与编排器 `test_media_boundary.py` 覆盖抽出的任务合同和媒体操作。新模块必须进入全新解压包后仍能运行。

| 改动面 | 可先跑 |
|---|---|
| BGM选曲／准备 | `test_*bgm.py` + `test_default_headless.py` |
| 无头建稿／字幕 | `test_default_headless.py`、`test_meeting_caption_integration.py`、`test_timeline_export.py` |
| 阶段恢复／环境检查 | `test_task_control.py`、`test_default_headless.py`；覆盖成功阶段串接、匹配提前失败、旧任务/文案/来源拒绝和env退出码 |
| 音频运行资源／干净拉取 | 编排器 `test_runtime_catalogs.py`、包级 `test_runtime_resources.py` 和 `test_release_version.py`；真实名称／倍速、缺表坏表阻断、Git 已跟踪文件或解压库存冷启动、私有缓存排除 |
| AI选镜 | `test_ai_editor*.py`、`test_selection_recovery.py`；至少一个具体卖点/未覆盖项、小窗重新观察、只改失败句；涉及卖点证据时加 `test_visual_qc_response_contract.py` |
| 选镜阶段续跑 | 包级 `test_selection_stage_resume.py`、`test_queue_contracts.py`、`test_scheduled_pipeline.py` 和编排器 `test_task_control.py`。检查原配音和句长、输入变化、预算耗尽与已有匹配的恢复 |
| 时间窗求解 | `test_timing_contract.py`；纸品动作另加 `test_paper_action_windows.py` |
| 草稿交付 / 媒体路径 | `test_draft_delivery.py` |
| 安装面诊断 | `test_delivery_runtime.py`；覆盖默认交付范围兼容、全库存同版本漂移、缺候选文件、坏库存及解析后路径逃逸；不加载生产模块 |
| NAS 往返 | `test_nas_portable.py` |
| 单一闸门 | 对应 `test_*gate*` / 模块测试，且必须含「该拦的输入被拦住」 |

普通源码 PR 依据适用离线回归、代码审查与目标 Windows CI 合并；真实成片、GUI 编辑及生产安装另行验收，不要求每次源码修复都先出两条成片。准备发版时才运行第 3 节。

## 2.1 实际媒体与端到端验收

独立时间线的固定输入开发入口见[程序化生产](programmatic-production.md)。`test_edit_timeline.py`、`test_production_timeline.py`、`test_timeline_render.py` 覆盖无草稿预检、重复句与多镜、实际音频和派生资产、CFR/非零 PTS、逐帧像素对应、保护末帧、原声偏移拒绝、字幕边界和失败修订。`tools.production_demo` 在新的包外目录生成三路音轨和可播放合成预览；检查总体保持 UNCERTIFIED，不取代真实商品内容与剪映可编辑性验收。

合成 FFmpeg 测试验证源帧/PTS、变速、结果帧、音频和字幕执行；缺少 FFmpeg 时的 skip 不代表媒体行为通过。准备绿色工具后需把其目录加入当前进程 PATH，并设置 FFMPEG_BIN/FFPROBE_BIN，再运行两套回归。

无头媒体修复的定向验证运行编排器 `test_headless_media.py`、`test_default_headless.py`、`test_ai_editor_qc.py` 和包级 `test_headless_media_coldstart.py`。媒体用例包含非整毫秒 48kHz 配音、旧格式和截断缓存、真实缺音拒绝、旧恢复来源迁移，以及 8/10bit 旋转后的解码像素/原声/帧时钟一致性。冷启动仅复制 Git 跟踪文件或解压库存，使用空用户目录的新解释器禁网执行真实 FFmpeg；CI 中只有外置无头后端被替代，不证明已安装的剪映或真实 native 草稿通过。

真实缓存恢复须另外在隔离输出目录通过正常 `recover --stage draft_write` 和已授权后端验证：保留配音、选镜与句长缓存，禁用新增 TTS/视觉请求，复用已处理 BGM，写出后读回 native 时间轴、媒体及源窗。缓存替代范围和未运行的独立视觉 QC 必须如实披露，不把草稿写入成功称为成片验收。

当前有 CLI、调度、草稿/交付夹具和合成媒体集成测试；真实商品从自动选镜到专业编辑接受的完整端到端质量，不由离线套件认证。纸品隔离验证保留已有失败，详情见[动作帧域窗口](paper-action-windows.md)和[回放说明](paper-selection-replay.md)。独立时间线方案的阶段验收见[实施方案](plans/20261101-programmatic-production.md)。

## 3. 发版验收（合包命令）

```powershell
cd packages/video-v1.6.0
uv run --frozen python -X utf8 -m tools.release_package build --output $releaseOutput --checks full
```

- `--checks delivery`：只跑交付相关，适合本机迭代。
- `--checks full`：异目录解压后跑完整两套测试，产出发布收据。
- 输出目录必须是**包外且尚不存在**的新路径；失败后换新目录，不要覆盖。

合包与库存校验均拒绝缺少必需音频表，即使重新生成库存也不能放行。冷启动测试不读取安装过的 Skill 或用户配置、不联网、不合成配音；它证明运行资源齐全及查询链可用，云端服务和真实素材质量仍需单独验证。

合包成功只证明源码包可重建；**不**等于渲染机已部署或生产验收通过。

## 4. 集成 / 真机（opt-in，不在默认 CI）

需要真实环境变量与素材，默认跳过：

- Windows 上运行真实任务，分别检查独立视觉 QC、剪映可编辑性和共享交付结果。
- 自动验收始终要求四项核心 PASS，无需观察收据或人工 prepare/collect。
- 凭据缺失必须有界失败，禁止硬编码兜底。

定时入口的离线回归覆盖防重入、重复触发、预览跳过、有限重试与任务间故障隔离；不会注册真实计划任务或调用真实视觉 API。

音频资源修复需检查三个入口。`tests/test_runtime_resources.py` 在新解释器和空用户目录中，仅用 Git 跟踪文件或解压包库存，离线检查真实音色、倍速、自动选曲及下载 ID。`test_batch_dispatch.py` 用好坏任务混批验证前置阻断、后续继续、运行记录完成及修正后恢复，覆盖名称后缀、独立倍速和 `voice_tempo_status`。`test_runtime_catalogs.py` 覆盖缓存预热后的删表、坏表和修复，并验证建稿与恢复都在付费阶段前阻断。

## 5. 真机观察看什么 artifact

- `report/` 下选镜、场景规则、视觉 QC JSON。
- `last_result.json` / `task_log` 终态与未认证理由。
- 剪映打开草稿：媒体不丢、口播轨无异常气口、字幕在画布内、BGM 独立音轨（若启用）。
- 共享交付后：时间轴字面路径仍指向可读文件。

## 6. 改闸门时的强制项

任何放宽或新增闸门：

1. 增加「必拦样例」测试。
2. 不把 formal 降到 preview 语义。
3. 不在回复/PR 中声称「已上线」。

## 7. 纸品配音回归

新增 test_narration_preparation.py，使用真实PCM和FFmpeg覆盖连续边缘保护、末尾有声的内部停顿、五帧边界、时间轴缺口、静音/损坏、禁止过裁、精确tempo与源内容缓存身份、同资产并发、先定长后选择、最终写稿资产一致和冻结恢复。异常分类分别验证真实超限、工具缺失和TTS准备故障；非纸品保持原入口。test_paper_production.py继续覆盖最终闸门失败关闭。

门禁与共享音频入口变更必须跑两套完整discover和架构检查。冷启动的git-tracked-only测试要求新增模块已加入Git索引；测试台PowerShell输出编码须与测试的UTF-8解码一致，不以乱码失败判断音频行为。真实缓存隔离重放禁止新TTS/视觉请求，保持原音频与生产不变，核对预合成/引擎/写稿计划同字节；数值通过不代表听感或成片验收。

## 8. 测试隔离与性能维护

同一规则的多种输入用 `subTest` 标出差异，逐项检查预期结果。合并前同时核对执行路径和断言。共享模拟素材时，每个用例仍要独立创建临时目录和缓存。视觉识别与缓存用例共用 `doubao-jianying-orchestrator/tests/vision_fixtures.py`。

分句规则集中在 `test_sentence_planning.py`，字幕计数和排版在 `test_caption_layout.py`，原始帧时间戳在 `test_temporal_samples.py`。包级版本和库存检查在 `tests/test_release_version.py`，失败回执和写入核对在 `tests/test_table_readback.py`。

先按用例计时并统计外部调用，再调整夹具。假字节媒体的逻辑测试不得反复尝试真实解码；只隔离无关识别适配器，重复窗修复、最终组装和门禁断言继续真实执行。需要固定宿主的纯逻辑用例显式使用 `offline_host` 装饰器，不全局 mock subprocess，专门的环境探测和资源策略测试保持独立。

架构故障注入用最小合法图，真实整树至少完整扫描一次；真实抽帧覆盖继续包含带音轨 CFR、VFR、非零 PTS、像素对照与单次批量解码。移除源码字符串/文档数字/退役文件布局断言时，核对仍有实际副作用与拒绝行为覆盖。性能对比使用同机、同工具、同计时口径，披露负载波动及未测 CI 等限制。
