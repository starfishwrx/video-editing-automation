# 运行与恢复

`orchestrator/runtime/` 管理环境、资源、文件写入、进程锁与任务日志。`tools/workflow/scheduled.py` 记录每条任务的状态。`batch_worker.py` 核对续验与交付条件。保留原始尝试及失败原因。

| 现场情况 | 处理 |
| --- | --- |
| 没有清单或时间线 | 停在 `EDIT_PLAN_REQUIRED`，先核对已选原片和逐句窗口 |
| 配音失败或原片窗口不合法 | 修复输入，核对声音身份和时长后只重跑对应订单 |
| 已有稿件需要质检 | 核对稿件、订单与原判，仅续质检，禁止重新配音或写稿 |
| 画面不合格 | 修订对应句和必要的关联组，生成独立版本 |
| 已通过质检但交付中断 | 核对版本、目标路径和已完成复制与表格回执，仅处理未完成阶段 |

命令和状态文件见 [Windows 流水线](../windows-pipeline.md)。加密稿迁移与已经有人编辑的草稿按[草稿分发与恢复](../../packages/video-v1.6.0/doubao-jianying-orchestrator/references/draft_delivery_and_recovery.md)处理。

回归涵盖 `test_scheduled_pipeline.py`、`test_task_control.py`、`test_visual_qc_delivery_contract.py` 和 `test_draft_delivery.py`。
