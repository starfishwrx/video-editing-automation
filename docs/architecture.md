# 剪辑项目架构

活包在 `packages/video-v1.6.0/`，版本读 `VERSION`。入口约束见 [ADR 0020](adr/0020-sentence-cut-plan.md) 和 [ADR 0021](adr/0021-retire-automatic-selection.md)。

## 从订单到工程

1. 助手按品类核对脚本和同款可用原片。逐句指定原片及窗口，提交 `catalog_draft.plan`。已经定剪的正式订单可以直接提交 `catalog_draft.edl`。
2. `scripts/run_pipeline.ps1` 调用 `tools.workflow.scheduled`。`tools.batch_dispatch` 核对队列、记录锁、环境与待执行阶段。缺少输入时阻断当前记录。
3. `tools.edit_plan` 按真实配音长度分配各句剪口。`tools.workflow.catalog_intake` 和 `tools.acceptance.catalog_draft` 检查文件、时间窗和音轨，生成并回读剪映工程。
4. `tools.acceptance.catalog_cut_qc` 独立检查实际切片，跨句动作同时核对结果与连续性。未通过时保留判定和受影响的句子。
5. 正式交付核对当前输入、运行环境、工程和独立质检。按订单授权分发，回读实际引用与任务状态。预览留在本地。

## 其他入口

[命令行工具](subsystems/orchestrator-cli.md)用于单片诊断、环境检查和试听。[独立时间线预览](programmatic-production.md)可对固定镜头做有声比对。已有草稿的续验和续交付核对原始收据，不会调用选镜器。详见[恢复说明](subsystems/runtime-and-recovery.md)。
