# RFC — 架构与关键设计决策

> 纸卫查表新单使用 [轻量独立审片](adr/0030-lean-review.md)。正式单先 local 审片，授权后用 ship 发货。旧模型、数字判定和恢复入口不适用于新单。

按 [ADR 0028](adr/0028-terra-review.md) 将纸卫新稿的制作、媒体准备与独立审片分开限流。

本文记录已经定案、后续 agent 不应重新争论的边界。实现细节见 `docs/architecture.md` 与 `docs/subsystems/`；决策背景、状态及证据见 [ADR 索引](adr/README.md)。

## 1. 仓库形态

纸品和卫品新单按 [ADR 0023](adr/0023-grouped-bot-entry.md) 分组。原 Windows 定时调度使用同一监督进程管理制作与交付两个执行池。交付按已经通过的冻结版本继续，见 [ADR 0022](adr/0022-parallel-editing-delivery.md)。

| 决策 | 选择 | 理由 |
|---|---|---|
| 包布局 | 工作树只保留当前维护包；旧包和索引实验留在 Git 历史 | 减少重复源码，历史内容可按固定提交恢复到独立目录，见 [ADR 0018](adr/0018-historical-package-archive.md) |
| 活代码目录名 | `packages/video-v1.7.0/` | 目录对齐当前维护版，包内 `VERSION` 供工具读取，见 [ADR 0001](adr/0001-runtime-identity.md) |
| 真实版本 | 只读 `VERSION` / `release-manifest.json` | 禁止在提示词或代码里手写版本号做等值闸门 |
| 生产真相 | 部署机器的 `ACTIVE_VIDEO_RUNTIME.json` + 实际安装文件 | 候选 worktree ≠ 已部署 |
| 开发入口 | 干净 worktree 跟踪 `origin/main` | 勿把带大量未提交覆盖的 fork 检出当主树 |

## 2. 端到端流水线

按 [ADR 0020](adr/0020-sentence-cut-plan.md) 执行。剪辑助手用同款历史信息和指定片段核对口播，填写[逐句选镜清单](../packages/video-v1.7.0/doubao-jianying-orchestrator/references/edit_plan.md)。队列接收 `catalog_draft.plan` 或已定剪的正式时间线。新单缺清单就停在该记录。

```
订单与逐句原片窗口 → scheduled / batch_dispatch 校验清单与环境
  → edit_plan 取得真实逐句配音和背景音乐，计算每镜播放时长
  → catalog_intake 写入完整原片、出入点、音轨和字幕
  → catalog_draft 回读原片与实际剪口
  → catalog_cut_qc 逐句和跨句独立复核
  → 正式工程通过四项验收后按订单交付，预览保留在本机
```

仅未绑定且明确标记纸品或卫品的新单默认由独立 Codex 子代理主审，其他品类保留原质检，同一资源目录内按稿串行审片，按 [ADR 0026](adr/0026-independent-cut-agent.md) 重放证据。历史合同由分组入口按 [ADR 0027](adr/0027-frozen-runtime-routing.md) 固定原包。商品目录只作路径边界，不作为素材清单。无论首次运行、纠错还是恢复，都不枚举商品目录。单片诊断只接受一条明确指定的文件。通用客户端配置和历史证据说明见[模型说明](model-and-vision.md)。

## 3. Formal vs Preview

新建稿、已有稿续验和单片诊断的边界见 [ADR 0021](adr/0021-retire-automatic-selection.md)。

- **formal**：只接受完整证据与 `PASS`；动作放不下记 `unmet`，不得用 `settled` / `lead_in` / `pool_fill` 冒充正式完整动作。
- **preview** 只供核对切点、配音和字幕。保留缺陷和待审结论，不自动写成正式完成。

## 4. 规则分层

- 视觉业务政策：`RULES.md` + `WINDOWS_VIDEO_CLOSED_LOOP_RULES_*.json`（版本 **1.4.1**）。
- 品类剪辑规则：`orchestrator/rules/global.json` + `weipin.json` / `zhipin.json`。
- 助手按商品规则挑镜和标出入出点。程序读取本单选中的原片。每句可用多个镜头，对应一段真实口播。
- 包装文字和数字须可读，动作与结果须在实际切片中可见。跨句连续实验按同一次实拍检查。更换镜头时一起检查前后切点。
- 单片观察与历史草稿只提供可查证的事实。正式判断使用当前成稿的独立复核。

## 5. 写稿与交付边界

- 机器人新单从 `scripts/run_grouped.ps1` 进入。`tools/workflow/catalog_intake.py` 获取输入，`tools/acceptance/catalog_draft.py` 核对媒体和剪口，按完整原片写工程。
- 缺配音、输入无效或成稿验收失败时保留失败阶段及原因。已有稿件可继续质检和分发。需要换镜时修订原计划，原版工程和原判留存。
- 当前输入、运行环境、工程与独立复核均须通过。授权交付后核对远端引用和表格状态。

## 6. 依赖与发布

- 依赖合同：`pyproject.toml` + `uv.lock`；宿主与包统一 uv。
- 发版入口：`python -m tools.release_package build|verify`（见 `references/validated_fix_to_release.md`）。
- 历史手工 `PACKAGE_CONTENTS.sha256` PowerShell 流程仅适用于旧包说明；当前包走合包命令。
- 旧版本冻结在 Git 历史，需要时[恢复到独立目录](release-process.md#恢复历史源码到独立目录)，不覆盖维护包。

## 7. 文档分层（对齐鸭哥脚手架）

| 文件 | 职责 |
|---|---|
| `docs/prd.md` | 目标用户、成功标准、非目标 |
| `docs/rfc.md` | 本文件：架构边界与定案 |
| `docs/working.md` | 按日 changelog + 指向 `LESSONS.md` |
| `docs/test.md` | 什么算验证完成 |
| `AGENTS.md` | Agent 路由表（先读） |
| `docs/subsystems/*` | 模块级实现合同 |
| 包内 `references/*` | 运行时合同、交付恢复、质量课 |

子系统文档里的代码路径一律指向 `packages/video-v1.7.0/...`；若标题仍写历史版本号，以 `VERSION` 为准。

## 8. Windows 脚本运行与迁移

- 2026-10-30：采用技能内部功能包布局，保留双技能安装组件。50 个模块迁入 9 个功能包，Clip 数据模型独立为 domain；旧路径仅兼容导入，使用同一模块对象保持缓存/锁/patch 身份。按文件加载的证据合同、规则包和独立分发器保留位置。约束和已知留存耦合见 `docs/modular-development.md`。
- 闭环以 `tools/workflow/closed_loop.py` 为单一实现，两条旧脚本统一执行Windows 自动验收与分发身份合同；worker 的纯任务合同进入 `tools/queueing/contracts.py`。整体运行由 Windows 定时脚本复用 dispatcher，不恢复历史 Agent 调度链。

- 外部调度与现有 pipeline 联接保留；升级先备份再换 ACTIVE 指针。
- 分析缓存键变更（如 `product-visual-v2`）会触发素材重分析，属预期成本。
- Windows 复用原片时长依赖当前源文件内容和媒体探测实现。独立质检跨句并行取帧，按时间线顺序合并证据。[ADR 0012](adr/0012-bounded-material-recovery.md)
- 成稿质检可共享同源切片的解码并重叠独立模型请求。按已验证的轨道时钟和真实解码帧验收取帧，每批收齐所需审核后才裁决。[ADR 0012](adr/0012-bounded-material-recovery.md)
- Mac 交接、人工 prepare/collect 和批准标记已删除。`tools/acceptance` 只验证四项核心：输入身份、运行时身份、草稿包、独立视觉 QC；历史人工批准文件不参与运行。

## 9. 纸品最终配音

最终变速、响度和一次有界连续边缘修复先于真实音频定长及选镜。纸品五帧上限、写稿前实际切片闸门、视觉证据与冻结恢复边界均保留；检测失败不能冒充零静音，内部停顿不能并入尾静音。见 [ADR 0010](adr/0010-final-narration-gate.md)。

## 10. 离线验证的执行层次

查表初稿可由 Windows 正式队列直接接入。调度器冻结该单的原文、已剪源窗及音轨，逐句审当前时间线；失败句换镜后复核受影响的句子和实验组。通过的稿沿用现行分发、归档及飞书回读。见 [ADR 0005](adr/0005-writing-qc.md)。

只有已定剪辑时间线时，队列按每个入选视频的完整素材与源窗建稿。主轨保留其余画面，剪口和倍速由时间线确定。[长素材写稿](windows-pipeline.md#查表初稿的正式交付)

卫品查表质检按口播要求核对相应部位、动作和结果。普通动作按相邻句连看，吸收与反渗实验按阶段复看，并核对结果出现在哪一句。[卫品验收决策](adr/0005-writing-qc.md)

千问决策模型在显式复检时读取 Flash 已核验的实际剪辑片段，按句和实验阶段返回独立判断，作为本地对照记录。该对照仅适用于旧版 Flash 报告，不授权正式交付。[复检入口](windows-pipeline.md#千问决策模型复检)

开发按模块定向检查，独立审阅收敛后对最终代码全量一次；发版在干净解压候选完成该轮，安装仅验证必要执行面。CI 两套完整 discover 并行并以稳定检查名失败关闭聚合，PR/main/手动均保留全量。详见 [ADR 0011](adr/0011-layered-offline-validation.md)。

## 纸品与卫品共用的生产入口（2026-12-14）

[按商品选择剪辑规则](adr/0019-editing-skills-by-category.md)，两类任务共用 Windows 队列、配音、建稿、独立质检和交付。纸品句间验收按 [0010](adr/0010-final-narration-gate.md) 的最新决定执行。仅后台建稿由[同一个后端选择函数](adr/0005-writing-qc.md)负责预检和写稿。恢复沿用[原任务及其预算](adr/0009-frozen-input-recovery.md)。

## 剪辑反馈学习

[ADR 0024](adr/0024-material-learning.md) 在清单前增加独立候选检索与配对验证，保留正式入口和逐句质检。

## 统一装机与启动

按 [ADR 0025](adr/0025-one-runtime.md) 统一分组启动。仅使用已核对的整包版本，禁止为回退保留另一套可执行旧入口。

## 纸品和卫品的新单

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。 见 [ADR 0029](adr/0029-catalog-bot.md)。验收覆盖跨商品拒绝、指定句返修、独立审片失败、旧单防重、历史包完整性与回填读回。
