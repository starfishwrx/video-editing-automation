# 0021 移除停用的自动选镜与建稿链路

2026-12-21 采纳。补充 0020，替代下列旧决策中涉及自动编排和重选的部分。

## 背景

队列已经要求明确的镜头清单或完整时间线。独立 CLI、旧编排引擎、实验工具及恢复模块仍能绕过队列自行选镜。上一轮清理后，2,063 个测试中仍有大量用例专门构造这类任务。

## 选择与代价

- 新单走 `tools.edit_plan` 或已定 `catalog_draft.edl`，后台按真实音轨、原片路径和窗口建稿。队列没有可用输入时返回 `EDIT_PLAN_REQUIRED`。
- 删除旧引擎、匹配与恢复命令、规则与模型切换开关、实验配对、展示补选、自动编排和旧写稿路径。旧命令不转发，也不保留回退。
- 若只有旧匹配报告，必须由剪辑助手根据已核实的时间窗补齐清单。已有草稿可以按原凭据续质检和交付。旧稿收据仅用于核对原稿，不能给新稿授权。
- 保留点名单片诊断、同源观察复用、试听、时间线预览和实际切片复核。画面缺失时记录缺口。改镜头需修订计划并复验相关切片。

## 验证

[测试策略](../test.md)保留两个完整发现目录。删除只调用退役模块的用例。与旧引擎耦合的独立质检用固定样例验证。`test_edit_plan.py` 核对输入不足时不会进入分析，`test_vision_runtime_config.py` 核对退役生成命令不能读取任务或进入合成。源码验证与生产安装、实际播放和交付分开记录。

## 关联决策

[0002](0002-ai-selection.md)、[0003](0003-windows-modules.md)、[0005](0005-writing-qc.md)、[0006](0006-short-window.md)、[0007](0007-experiment-groups.md)、[0009](0009-frozen-input-recovery.md)、[0010](0010-final-narration-gate.md)、[0013](0013-presentation-action-windows.md)、[0014](0014-material-evidence.md)、[0015](0015-material-catalog-editing.md)、[0016](0016-window-catalog.md)、[0019](0019-editing-skills-by-category.md)、[0020](0020-sentence-cut-plan.md)。
