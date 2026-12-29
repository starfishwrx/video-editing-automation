# 测试策略

改动逐句选镜时，从活包根运行 `uv run --locked python -X utf8 -m unittest discover -s tests -p test_edit_plan.py -v`。清单绑定、窗口越界、实测音轨、修订和预览隔离需要保留行为验证。改动交付或共享输入合同时继续跑下方的全量验证。

新单只走清单和已定剪时间线。删除旧方案时检查命令行、兼容入口、队列恢复和两套测试。架构边界见 [ADR 0021](adr/0021-retire-automatic-selection.md)。

## 0. 日常按改动范围验证

单模块小改动默认跑对应模块及直接调用方；跨模块、公共合同、正式质量／交付门禁变化才跑完整两套。PR 的 CI 保持全量，发版在最终解压目录跑一次全量。本地已完成对应验证且代码没有再改时，不为提交或安装重复运行同一套全量；发版仍须验证全新解压包。安装后只做入口与依赖回读、必要的实际案例检查。

执行顺序：先准备锁定依赖、FFmpeg/ffprobe 和 UTF-8 控制台；定向检查 → 独立审阅 → 定向修正 → 最终一次全量。新增运行模块/测试辅助文件先加入 Git 索引，再跑 git-tracked-only 冷启动。不要在审阅尚未收敛时提前启动整套；已有最终结果不因 commit、push 或安装而另起同一轮本地全量。

修改自动 BGM 时，按以下命令检查选曲和无头建稿。

```powershell
uv run --frozen python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -p "test_*bgm.py" -q
uv run --frozen python -X utf8 -m unittest discover -s tests -p "test_catalog_intake.py" -q
uv run --frozen python -X utf8 -m tools.check_architecture
```

范围不确定或涉及共享接口时使用全量。失败后先定向验证修复；最终是否重跑全量由新增改动范围决定。

按实际故障决定测试去留。只复述配置、模拟已退出执行链的内部函数或重复相同结果的用例可以删除。同一行为的多种输入可用 `subTest` 共用断言，失败时标出具体输入。会写文件或修改计划的样例需要独立数据。若失败阶段或恢复动作不同，分别验证。

例如修改成稿续验时，同时核对续验复用原片和音轨、缺稿时不会重建、正式验收不接受不一致的证据。

## 1. 完整离线回归（跨模块／门禁／发版）

在活包根执行（必须用 uv）：

```powershell
cd packages/video-v1.7.0
uv sync --frozen
uv run --frozen python -X utf8 -m unittest discover -s tests -q
uv run --frozen python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -q
uv run --frozen python -X utf8 -m tools.check_architecture
```

分别检查两次发现结果、错误、失败与跳过项。两组都通过才完成离线验证。

## 1.1 GitHub 离线 CI 与示例

`.github/workflows/ci.yml` 在 PR、`main` push 和手动触发时使用 Windows / Python 3.11、uv 与冻结锁文件运行上述两套测试，另核对 CLI `--help` 与 `examples/manifest.preview.json` 的 JSON 语法。两套 discover 在独立 Windows job 并行，`fail-fast: false`；两者固定 checkout 同一个事件 SHA。稳定聚合检查名仍为 `Windows Python 3.11`，使用 always 并仅接受整个矩阵 success，失败/取消/意外跳过不放行。三个触发都全量，不以 PR head 或 artifact 自报替代 main 回归，选择与代价见 [ADR 0011](adr/0011-layered-offline-validation.md)。CI 不注入生产密钥，不执行真实模型/TTS、NAS/飞书或生产部署。workflow 文件不等于仓库已开启必须通过检查的分支保护，维护者需在 Settings 中单独设置。

媒体测试前使用已有 `run.py setup-ffmpeg` 准备绿色 FFmpeg/ffprobe，并将路径传入 runner 后续步骤。依赖准备允许下载可执行文件；离线回归指不调用业务模型/服务，不表示 runner 已预装媒体工具。字幕 ASR 为显式注入，模型权重和真实任务数据不进 CI。

文档中的合成视频/`analyze-shots --no-vision` 示例见 `docs/quickstart.md`，可在准备 FFmpeg 后本地验证；它验证素材解析与抽帧，不作为视觉效果验收。模型、prompt 或选镜逻辑变更还需单独记录真实图片观察和人工审阅。

## 2. 定向回归（小改动默认）

队列、正式交付与回读测试在包根 `tests/`。音频、底层媒体、时长和历史稿证据复核测试在 `doubao-jianying-orchestrator/tests/`。

模块边界检查：活包根运行 `uv run --frozen python -X utf8 -m tools.check_architecture`。`tests/test_modular_architecture.py` 验证旧/新导入共享状态、纯合同不加载引擎、中文空格路径副本资源、独立文件加载规则与反向依赖拒绝。`test_closed_loop_entrypoints.py` 覆盖两个旧入口、任意 cwd、importlib 独立命名空间、非 PASS、预览转正式和四项当前证据拦截；`test_queue_contracts.py` 与编排器 `test_media_boundary.py` 覆盖抽出的任务合同和媒体操作。新模块必须进入全新解压包后仍能运行。

| 改动面 | 可先跑 |
|---|---|
| 清单、镜头与音频 | `test_edit_plan.py`、`test_catalog_intake.py`、`test_final_bgm.py` |
| 成稿复核 | `test_catalog_cut_qc.py`、`test_catalog_dense_overlap.py`、`test_catalog_decision_qc.py` |
| 队列与续验 | `test_scheduled_pipeline.py`、`test_batch_dispatch.py`、`test_visual_qc_delivery_contract.py` |
| 诊断与工具 | `test_vision_runtime_config.py`、`test_window_catalog.py`、`test_runtime_resources.py` |
| 原片与播放时间 | `test_timing_contract.py`、`test_selection_preview.py`、`test_timeline_render.py` |
| 草稿交付 / 媒体路径 | `test_draft_delivery.py` |
| 安装面诊断 | `test_delivery_runtime.py`；覆盖默认交付范围兼容、全库存同版本漂移、缺候选文件、坏库存及解析后路径逃逸；不加载生产模块 |
| NAS 往返 | `test_nas_portable.py` |
| 单一闸门 | 对应 `test_*gate*` / 模块测试，且必须含「该拦的输入被拦住」 |

普通源码 PR 依据适用离线回归、代码审查与目标 Windows CI 合并；真实成片、GUI 编辑及生产安装另行验收，不要求每次源码修复都先出两条成片。准备发版时才运行第 3 节。

## 2.1 实际媒体与端到端验收

独立时间线的固定输入开发入口见[程序化生产](programmatic-production.md)。`test_edit_timeline.py`、`test_production_timeline.py`、`test_timeline_render.py` 覆盖无草稿预检、重复句与多镜、实际音频和派生资产、CFR/非零 PTS、逐帧像素对应、保护末帧、原声偏移拒绝、字幕边界和失败修订。`tools.production_demo` 在新的包外目录生成三路音轨和可播放合成预览；检查总体保持 UNCERTIFIED，不取代真实商品内容与剪映可编辑性验收。

合成 FFmpeg 测试验证源帧/PTS、变速、结果帧、音频和字幕执行；缺少 FFmpeg 时的 skip 不代表媒体行为通过。准备绿色工具后需把其目录加入当前进程 PATH，并设置 FFMPEG_BIN/FFPROBE_BIN，再运行两套回归。

真实业务验收另行核对订单、完整原片、逐句开头结尾、动作结果、配音气口、剪映打开和实际交付回读。离线回归不触发生产。

## 3. 发版验收（合包命令）

```powershell
cd packages/video-v1.7.0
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

用 `test_runtime_resources.py` 验证从 Git 清单或源码包复制后的资源查找。

## 5. 真机观察看什么 artifact

- `report/` 下本次实际工程的窗口核对与独立质检结果。
- `last_result.json` / `task_log` 终态与未认证理由。
- 剪映打开草稿：媒体不丢、口播轨无异常气口、字幕在画布内、BGM 独立音轨（若启用）。
- 共享交付后：时间轴字面路径仍指向可读文件。

## 6. 改闸门时的强制项

任何放宽或新增闸门：

1. 增加「必拦样例」测试。
2. 不把 formal 降到 preview 语义。
3. 不在回复/PR 中声称「已上线」。

## 7. 纸品配音回归

纸品最终口播时长和气口检查见 `test_narration_preparation.py`、`test_edit_plan.py` 和 `test_catalog_intake.py`。

门禁与共享音频入口变更必须跑两套完整discover和架构检查。冷启动的git-tracked-only测试要求新增模块已加入Git索引；测试台PowerShell输出编码须与测试的UTF-8解码一致，不以乱码失败判断音频行为。真实缓存隔离重放禁止新TTS/视觉请求，保持原音频与生产不变，核对预合成/引擎/写稿计划同字节；数值通过不代表听感或成片验收。

## 8. 测试隔离与性能维护

同一规则的多种输入用 `subTest` 标出差异，逐项检查预期结果。合并前同时核对执行路径和断言。共享模拟素材时，每个用例仍要独立创建临时目录和缓存。视觉识别与缓存用例共用 `doubao-jianying-orchestrator/tests/vision_fixtures.py`。

涉及时间和文字时，核对实际脚本、音频与字幕。用原始失败样例验证边界，删掉只比较固定常量或复述实现的测试。

先按用例计时并统计外部调用，再调整夹具。假字节媒体的逻辑测试不得反复尝试真实解码；只隔离无关识别适配器，重复窗修复、最终组装和门禁断言继续真实执行。需要固定宿主的纯逻辑用例显式使用 `offline_host` 装饰器，不全局 mock subprocess，专门的环境探测和资源策略测试保持独立。

架构故障注入用最小合法图，真实整树至少完整扫描一次；真实抽帧覆盖继续包含带音轨 CFR、VFR、非零 PTS、像素对照与单次批量解码。移除源码字符串/文档数字/退役文件布局断言时，核对仍有实际副作用与拒绝行为覆盖。性能对比使用同机、同工具、同计时口径，披露负载波动及未测 CI 等限制。

## 纸品和卫品的新单

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。 见 [ADR 0029](adr/0029-catalog-bot.md)。验收覆盖跨商品拒绝、指定句返修、独立审片失败、旧单防重、历史包完整性与回填读回。
