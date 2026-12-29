# 文档索引

> 纸卫查表新单使用 [轻量独立审片](adr/0030-lean-review.md)。正式单先 local 审片，授权后用 ship 发货。旧模型、数字判定和恢复入口不适用于新单。

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。

文档分层对齐 [grapeot/context-infrastructure](https://github.com/grapeot/context-infrastructure) 的项目脚手架：`prd` / `rfc` / `working` / `test`，再加本仓库已有的子系统与发版说明。

## 初次使用

- [逐句选镜清单与局部返修](../packages/video-v1.7.0/doubao-jianying-orchestrator/references/edit_plan.md)给出新单字段和例子。
- [Windows 整体脚本与定时运行](windows-pipeline.md)：完整流水线、配置、状态和恢复。
- [快速开始](quickstart.md)：安装、离线验证、合成抽帧示例与真实任务预览入口。
- [模型与视觉流程](model-and-vision.md)：独立子代理成稿复核、单片诊断和服务配置。
- [环境配置](../packages/video-v1.7.0/ENVIRONMENT.md)：本地依赖、模型/API、路径与生产集成变量。
- [贡献与分支约定](../CONTRIBUTING.md)：功能分支、PR、CI、tag/Release 的职责。
- [字幕安全区与居中](subtitle-layout.md)：自动换行、位置保护、无头后端依赖和验证边界。
- [参考成片学习与动作组句](../packages/video-v1.7.0/doubao-jianying-orchestrator/references/reference_editing.md)：从示例拆动作、映射本单素材、试听新旧稿，以及预览到正式交付的边界。

当前维护包是 `video-v1.7.0/`，实际版本读取[包内 VERSION](../packages/video-v1.7.0/VERSION)；1.5.4/1.5.5 隔离索引实验和更早版本保留在 Git 历史，可[恢复到独立目录](release-process.md#恢复历史源码到独立目录)。
下载包与生产安装分别核对，见根 README 的[版本与下载](../README.md#版本与下载)。

## 当前边界与接续位置

1.7.0 默认建稿已接无头后端及空 BGM 自动选曲，并贯通当前原生稿 QC、NAS 与版本恢复；正式质量门禁继续生效。实际本机启用状态读取 ACTIVE_VIDEO_RUNTIME.json；独立时间线与完整原生导出验收的边界见程序化生产页面。

- 新稿经 Windows 队列处理逐句清单或完整时间线。已有稿可按原证据续做质检与交付。
- [当前生成入口与已删除的旧实现](adr/0021-retire-automatic-selection.md)
- 显式开发入口：[独立时间线与无草稿工作预览](programmatic-production.md)已实现固定选镜、音频/字幕准备、独立渲染与检查骨架；技术结果保持未认证。动作自动接入、内容/观看验收、末端导出与调度恢复仍按[实施方案](plans/20261101-programmatic-production.md)推进。
- 验证入口：[测试策略](test.md)区分离线程序检查、真实视频效果和剪映可编辑性；本轮具体结果见[开发记录](working.md)。

## 维护与 Agent 入口

| 文件 | 给谁 | 内容 |
|---|---|---|
| [`../AGENTS.md`](../AGENTS.md) | AI Agent | 路由表、禁令、本地验证命令 |
| [`prd.md`](prd.md) | 人 / Agent | 目标、用户、成功标准 |
| [`rfc.md`](rfc.md) | 人 / Agent | 架构边界与定案 |
| [ADR 索引](adr/README.md) | 人 / Agent | 重要决策、证据与状态 |
| [`working.md`](working.md) | Agent | 按日 changelog |
| [`test.md`](test.md) | Agent | 什么算验证完成 |
| [`../LESSONS.md`](../LESSONS.md) | Agent | 错题本（可晋升硬规则） |

## 体系与规范

| 文件 | 内容 |
|---|---|
| [`architecture.md`](architecture.md) | 端到端数据流 |
| [`modular-development.md`](modular-development.md) | 架构审计、功能包边界、旧入口与新增功能开发规则 |
| [`code-standards.md`](code-standards.md) | 微秒口径、闸门形态、凭据、依赖 |
| [`agent-loops.md`](agent-loops.md) | Issue/反馈/夜间审计三类循环提示词 |
| [`release-process.md`](release-process.md) | 合包发版流程 |
| [`RELEASES.md`](RELEASES.md) | 各版本归档与 ZIP 收据 |

## 会议与功能计划

- [独立时间线、生产验收与末端剪映导出](plans/20261101-programmatic-production.md)：基于 `feat/paper-shot-retiming` 的分期方案，保留可编辑草稿交付；当前实现和剩余边界见[开发入口](programmatic-production.md)，生产未切换。

| 文件 | 内容与状态 |
|---|---|
| [2026-10-26 会议功能计划](plans/20261026_feature_plan.md) | 原计划与验收标准；功能源码候选已提交，部署和完整成片验收待完成 |
| [会议功能实现记录](meeting-features-20261026.md) | F01–F08行为、配置、无头验证及未完成验收项 |
| [2026-11-06 卫品正式批复盘](plans/20261106-weipin-formal-retro.md) | 修复已随 PR #51 合入，含正常入口实样验收记录；部署和剪映桌面验收分别核验 |
| [卫品与纸品自动剪辑一次成功率优化方案](plans/20261119-first-pass-editing.md) | 对照两品类的真实返工，说明首轮选镜、实验取证与局部重剪的改法，列出本地候选已验证的范围和下一批验收口径 |

## 诊断与验收

- [点名单片与现有草稿诊断](subsystems/orchestrator-cli.md)
- [逐句画面复核](subsystems/visual-matching.md)
- [纸品动作时间窗](paper-action-windows.md)

## 子系统

- [默认生产播放规则](production-playback.md)：完整短窗与过程加速各自许可、旧计划重验、局部重选，以及已接入默认 AI 的单源分相、连续句组和跨文件实验组；实际部署及真实成片验收另核验。

路径一律相对活包 `packages/video-v1.7.0/`（真实版本见该目录 `VERSION`）。

| 文件 | 主题 |
|---|---|
| [`subsystems/orchestrator-engine.md`](subsystems/orchestrator-engine.md) | 引擎闸门与状态 |
| [`subsystems/orchestrator-cli.md`](subsystems/orchestrator-cli.md) | CLI 子命令 |
| [`subsystems/visual-matching.md`](subsystems/visual-matching.md) | 选镜与视觉证据 |
| [`subsystems/audio-voice.md`](subsystems/audio-voice.md) | TTS / BGM / 响度 |
| [`subsystems/timing.md`](subsystems/timing.md) | 时序契约 |
| [`subsystems/media-codec.md`](subsystems/media-codec.md) | 编解码 / ffmpeg / GPU |
| [`subsystems/runtime-and-recovery.md`](subsystems/runtime-and-recovery.md) | 容量、诊断、恢复 |
| [`subsystems/jianying-editor.md`](subsystems/jianying-editor.md) | 草稿写入边界 |
| [`subsystems/package-tools.md`](subsystems/package-tools.md) | 队列、闭环、评估工具 |

## 包内说明（随 VERSION 走）

| 路径 | 内容 |
|---|---|
| `packages/video-v1.7.0/README.md` | 候选包说明与 uv 命令 |
| `packages/video-v1.7.0/ENVIRONMENT.md` | 环境变量合同 |
| `packages/video-v1.7.0/RULES.md` | 视觉业务规则 1.4.1 |
| [纸品与通用剪辑](../packages/video-v1.7.0/doubao-jianying-orchestrator/SKILL.md) | 纸品与通用商品接单、批量剪辑和返工 |
| [卫品剪辑](../packages/video-v1.7.0/weipin-video-editing/SKILL.md) | 卫品接单、卖点选镜、吸收与反渗实验复核 |
| `.../doubao-jianying-orchestrator/references/` | 运行时合同、交付恢复、质量课、合包技能 |
| `packages/video-v1.7.0/docs/` | 选镜审稿、阶段性更新、卫品历史踩坑 |

- [素材学习库操作与验收](material-learning.md)
