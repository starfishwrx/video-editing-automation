# RFC — 架构与关键设计决策

本文记录已经定案、后续 agent 不应重新争论的边界。实现细节见 `docs/architecture.md` 与 `docs/subsystems/`；决策背景、状态及证据见 [ADR 索引](adr/README.md)。

## 1. 仓库形态

| 决策 | 选择 | 理由 |
|---|---|---|
| 包布局 | 工作树只保留当前维护包；旧包和索引实验留在 Git 历史 | 减少重复源码，历史内容可按固定提交恢复到独立目录，见 [ADR 0018](adr/0018-historical-package-archive.md) |
| 活代码目录名 | `packages/video-v1.6.0/` | 目录对齐当前维护版，包内 `VERSION` 供工具读取，见 [ADR 0001](adr/0001-runtime-identity.md) |
| 真实版本 | 只读 `VERSION` / `release-manifest.json` | 禁止在提示词或代码里手写版本号做等值闸门 |
| 生产真相 | 部署机器的 `ACTIVE_VIDEO_RUNTIME.json` + 实际安装文件 | 候选 worktree ≠ 已部署 |
| 开发入口 | 干净 worktree 跟踪 `origin/main` | 勿把带大量未提交覆盖的 fork 检出当主树 |

## 2. 端到端流水线

```
环境注入 → manifest → 通用工具链与所选写稿后端预检
  → shot_analyzer / vision_analyzer
  → ai_editor（描述召回 → 候选实际抽帧复审 → 整稿编排）
  → shot_analyzer / timing_contract（实际源窗、证据与音频分配重验）
  → OrchestrationEngine 顺序闸门
  → headless_production → 单独安装的无头后端写原生草稿
  → draft_visual_qc v5 / diagnostics
  → closed_loop / draft_delivery / NAS 分发
```

引擎闸门形态统一为 `Optional[dict]`：`None` 放行，`dict` 终止并带原因。新增闸门必须带「必拦样例」测试。

默认视觉后端为火山 Ark GLM-5.3-Flash（`glm-5.3-flash`）。运行时只保留 GLM（`volc_glm` / `glm` / `volc`）与 Qwen（`qwen` / `qwen_compatible`）直连；Codex CLI、Anthropic 和 CCSwitch 通道已移除，旧值和未知值明确拒绝。文字复核与 `JY_AI_EDITOR_QWEN` 保留。模型名称与覆盖优先级见[模型说明](model-and-vision.md)。显式 `legacy` 沿用旧 Top3、场景换镜和 QC v3；默认 AI 的单源分相可以复用 `phase_timing`，历史无角色计划可用旧词表作召回，但必须重新看图并取得完整组认证。新计划按语义角色分组，不能靠关键词裁决支持。QC v3 不能认证新模式草稿。

本次候选将已有展示价值与主体可读观察并入既有候选排序，仍须证据检查及独立 QC；卫品吸水组的倒液、吸收、纸巾验证均可按需加速，须用实际成片证明三段齐全。“几秒吸完”等吸收速度措辞按可见变化与结果验收。普通 AI 窗口遵守共享播放规则。新队列冻结自然句备注与素材复用策略，历史无版本恢复保留原合同；连续组按每个实际源各计一次，整稿复用超限不得交付。见 [ADR 0002](adr/0002-ai-selection.md)、[ADR 0007](adr/0007-experiment-groups.md)、[ADR 0009](adr/0009-frozen-input-recovery.md)。

## 3. Formal vs Preview

默认AI的展示动作窗口优先覆盖有效变化至首次到位和足够辨认；实际裁切、连续组与独立QC共用约束，速度许可不变。共享池采用各句优先候选及有界补看，恢复按阶段策略版本隔离。见[ADR0013](adr/0013-presentation-action-windows.md)。

专项展示复查中，已确定需要观察的独立源窗共用原资源池，仍按候选原顺序归并阶段，以上限 16 个源窗控制范围。[ADR 0013](adr/0013-presentation-action-windows.md#2026-12-03-专项展示复查按独立源窗并行)

满足联合展示条件的单镜裁切失败可触发该句的全组搜索。同一句的其他失败复用这次搜索，下一句按更新后的选择继续。[逐句搜索展示连续组](adr/0013-presentation-action-windows.md#2026-12-03-逐句搜索展示连续组)

- **formal**：只接受完整证据与 `PASS`；动作放不下记 `unmet`，不得用 `settled` / `lead_in` / `pool_fill` 冒充正式完整动作。
- **preview**：允许黑屏补位、证据收窄等到观察态，结果必须带未认证理由；禁止进入正式交付与表格「已完成」。

视觉等级与证据闸门不可放宽。legacy 候选按 `DIRECT → ACCEPTABLE_DEGRADED → MATERIAL_GAP`；默认 AI 模式以当前像素观察与新收据判断，`DIRECT` 表示按本句用途正常匹配，不把体验展示解释成物理实验结论。

## 4. 规则分层

- 视觉业务政策：`RULES.md` + `WINDOWS_VIDEO_CLOSED_LOOP_RULES_*.json`（版本 **1.4.1**）。
- 品类剪辑规则：`orchestrator/rules/global.json` + `weipin.json` / `zhipin.json`。
- 默认 AI 模式消费适用的全局默认值与实际证据合同；旧场景换镜/词表裁决只适用于 legacy。
- 气口、字幕默认坐标等跨品类口径进 `global`；品类包只叠加倍速、场景词、卖点识别等差异。

纸品未指定数量的囤货展示与包装同块指向合同见 [ADR 0002](adr/0002-ai-selection.md)。显式未指向、否定观察与高清复核空结果不得被描述覆盖；普通原文定位和动作对象须保持字段语义一致。

进入整句穷举复看后，已验证内容独立的原片可在原有账户并发额度内推进各自的复看阶段。候选复看阶段依赖、可能同源的证据先后和可提前结束的原批次继续由选镜合同控制。[ADR 0002](adr/0002-ai-selection.md#2026-12-03-必须查完的候选按原片分组并行)

普通复看只在已进入的轮次内对内容互异的候选推进各自阶段。每轮按原顺序归并后再判断是否继续。[普通复看轮内并行](adr/0002-ai-selection.md#2026-12-03-普通复看当前轮内按原片并行)

实验组复核的通用视觉依据与匹配冻结句角色的实验标签统一使用既有枚举值。实际按压和提起切片可携带明确的英文观察，按相同的阶段和纸巾对象验收。[ADR 0007](adr/0007-experiment-groups.md#2026-12-03-实验复核答复的字段与语言)

相同实验组已有六次终止的配对且没有可核验的组时，以配对失败结束当前选镜。旧答复只能在原请求、实际切片和证据一致时复验，已有配对计数随恢复继续生效。[ADR 0007](adr/0007-experiment-groups.md#已耗尽配对的精确恢复)

选镜检查点继续绑定实际素材分析。缓存路径和锁等待只用于运行诊断。迁移已有分析摘要时，用旧快照验证原始身份并比对每条素材观察。[ADR 0009](adr/0009-frozen-input-recovery.md#2026-12-03-视觉缓存迁移后的选镜恢复)

恢复已选时间线时，先复验预算用尽的实验组存档。素材及配音身份仍一致时，可用原已选镜头的匹配观察继续局部放置，照常核对新短窗和整稿。[实验组恢复](adr/0007-experiment-groups.md#已耗尽配对的精确恢复) [局部放置](adr/0009-frozen-input-recovery.md#2026-12-03-冻结选镜优先继续局部放置)

已验证实验组可在本轮逐句检查的观察未更新时复用。每次整组核验仍检查全部成员切片。装配及写稿重新读取当前实际凭据。[实验组校验](adr/0007-experiment-groups.md#同一选镜中复用整组校验)

## 5. 写稿与交付边界

- 端到端写稿只走 `doubao-jianying-orchestrator`；默认 `headless_production` 使用独立授权后端，空 BGM 自动准备。`jianying-editor` 的 JyProject / vendor API 保留给显式 legacy 与兼容能力，仅无头构建明确返回旋转/HDR、像素格式或全范围不确定等媒体兼容错误时，自动以新草稿名尝试旧写稿器；其他失败不自动回退，最终验收不变。
- `env` 默认汇总生产环境，包含所选后端；`--input` 读取任务覆盖，`--profile base` 仅报告通用工具链。完整检查失败时返回非零；它不认证云端密钥。
- 恢复写稿消费 `shot_match_report.json` 中的成功结果与原始输入绑定，裸 `matched_manifest.json` 仅作建稿输入。当前匹配失败会使当前报告失效；输入变化和无绑定旧报告不能自动用于写稿。
- 任务级重试和阶段恢复分别持久记账；阶段恢复绑定原始运行及冻结的输入、音频和时长，复用已完成观察与成功阶段。输入变化、必要快照损坏或预算耗尽明确阻断，不静默回到完整 build；预检阻断不消耗付费阶段恢复预算。详见 [ADR 0009](adr/0009-frozen-input-recovery.md)。
- 双读取器核验完成后按批写入素材时长凭据。工作线程结束时提交已核验的尾批，后续依旧按当前文件和探测实现身份复用。[素材时长凭据](adr/0012-bounded-material-recovery.md#2026-12-03-批量写入已核验时长)
- 必查复看在内容独立的批次中保存已完成候选。恢复以原片、模型请求实际用过的拼图和前批结果核对检查点，无法续用时读取原请求账本。[ADR 0009](adr/0009-frozen-input-recovery.md#2026-12-03-同句穷举复看的中断恢复)
- 禁止手改 `draft_content.json` / `draft_info.json` / `draft_meta_info.json`，禁止任务内临时 `gen_*.py`。
- 共享交付后必须校验时间轴上的**字面绝对路径**与字节；副本哈希一致不等于媒体可打开。
- 加密编辑会话禁止静默回落旧明文 sidecar；恢复生成版需用户确认 + 成功任务证据 + 新 UUID。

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

子系统文档里的代码路径一律指向 `packages/video-v1.6.0/...`；若标题仍写历史版本号，以 `VERSION` 为准。

## 8. Windows 脚本运行与迁移

- 2026-10-30：采用技能内部功能包布局，保留双技能安装组件。50 个模块迁入 9 个功能包，Clip 数据模型独立为 domain；旧路径仅兼容导入，使用同一模块对象保持缓存/锁/patch 身份。按文件加载的证据合同、规则包和独立分发器保留位置。约束和已知留存耦合见 `docs/modular-development.md`。
- 闭环以 `tools/workflow/closed_loop.py` 为单一实现，两条旧脚本统一执行Windows 自动验收与分发身份合同；worker 的纯任务合同进入 `tools/queueing/contracts.py`。整体运行由 Windows 定时脚本复用 dispatcher，不恢复历史 Agent 调度链。

- 外部调度与现有 pipeline 联接保留；升级先备份再换 ACTIVE 指针。
- 分析缓存键变更（如 `product-visual-v2`）会触发素材重分析，属预期成本。
- Windows 复用原片时长依赖当前源文件内容和媒体探测实现。独立质检跨句并行取帧，按时间线顺序合并证据。[ADR 0012](adr/0012-bounded-material-recovery.md)
- 商品的全部采样决定拼图批次，单张拼图就绪可先进入视觉池。高分辨率包装读字继续以整批初识通过为前提，保留两次独立读字。证据库在账户已归还 HTTP 槽位后记录请求，已初始化库连接直接读取版本。[ADR 0012](adr/0012-bounded-material-recovery.md) [ADR 0014](adr/0014-material-evidence.md)
- 成稿质检可共享同源切片的解码并重叠独立模型请求。按已验证的轨道时钟和真实解码帧验收取帧，每批收齐所需审核后才裁决。[ADR 0012](adr/0012-bounded-material-recovery.md)
- Mac 交接、人工 prepare/collect 和批准标记已删除。`tools/acceptance` 只验证四项核心：输入身份、运行时身份、草稿包、独立视觉 QC；历史人工批准文件不参与运行。

## 9. 纸品最终配音

最终变速、响度和一次有界连续边缘修复先于真实音频定长及选镜。纸品五帧上限、写稿前实际切片闸门、视觉证据与冻结恢复边界均保留；检测失败不能冒充零静音，内部停顿不能并入尾静音。见 [ADR 0010](adr/0010-final-narration-gate.md)。

## 10. 离线验证的执行层次

查表初稿可由 Windows 正式队列直接接入。调度器冻结该单的原文、已剪源窗及音轨，逐句审当前时间线；失败句换镜后复核受影响的句子和实验组。通过的稿沿用现行分发、归档及飞书回读。见 [ADR 0005](adr/0005-writing-qc.md)。

只有已定剪辑时间线时，队列按每个入选视频的完整素材与源窗建稿。主轨保留其余画面，剪口和倍速由时间线确定。[长素材写稿](windows-pipeline.md#查表初稿的正式交付)

卫品查表质检按口播要求核对相应部位、动作和结果。普通动作按相邻句连看，吸收与反渗实验按阶段复看，并核对结果出现在哪一句。[卫品验收决策](adr/0005-writing-qc.md)

千问决策模型在显式复检时读取 Flash 已核验的实际剪辑片段，按句和实验阶段返回独立判断，作为本地对照记录。正式验收使用 Flash 的成稿证据。[复检入口](windows-pipeline.md#千问决策模型复检)

开发按模块定向检查，独立审阅收敛后对最终代码全量一次；发版在干净解压候选完成该轮，安装仅验证必要执行面。CI 两套完整 discover 并行并以稳定检查名失败关闭聚合，PR/main/手动均保留全量。详见 [ADR 0011](adr/0011-layered-offline-validation.md)。

## 有界素材恢复补充（2026-11-10）

[ADR 0012](adr/0012-bounded-material-recovery.md)规定确证非视频、少量不可审计回答的有界恢复与候选剔除，并细化实验事件与放置源帧边界。同一批的商品和有序素材清单一致时共享一次准备，冷源并行、按清单序汇总；默认入口仍沿用素材准备、选镜、独立QC与正式PASS交付链。

## 同品类混选与冻结恢复（2026-11-11）

共享台账记录同一素材池的用镜情况，并提供同品类近期动作描述。规则和作用范围见 [ADR 0002](adr/0002-ai-selection.md)。旧任务按已完成阶段恢复，草稿写后核对配音素材与时间窗。规则升级及原音频气口超限的有界处理见 [ADR 0009](adr/0009-frozen-input-recovery.md)。

初选及补选的首看定位、动作结果复核和按失败切片恢复见 [ADR 0002](adr/0002-ai-selection.md)。

默认 AI 剪辑使用按原片时间建立的素材表，并参考同产品已经使用的实际片段。剪辑只读文字，图像核对在入库和独立成稿质检时进行。[ADR 0016](adr/0016-window-catalog.md)

口播时长约束可选窗口。模型可以联合编排相邻句，引用邻镜实际放入成片的事实。具体卖点缺口保留在试剪报告里。[查表选镜](subsystems/visual-matching.md)

卫品实验在素材表按同一拍摄组存放。选镜和返修读取源窗、动作阶段、结果与卖点覆盖，再用口播确定哪些可落入时间线。人工目录的分类用于召回。[实验组入库与使用](weipin-experiments.md)

## 纸品与卫品共用的生产入口（2026-12-14）

[按商品选择剪辑规则](adr/0019-editing-skills-by-category.md)，两类任务共用 Windows 队列、配音、建稿、独立质检和交付。纸品句间验收按 [0010](adr/0010-final-narration-gate.md) 的最新决定执行。仅后台建稿由[同一个后端选择函数](adr/0005-writing-qc.md)负责预检和写稿。恢复沿用[原任务及其预算](adr/0009-frozen-input-recovery.md)。
