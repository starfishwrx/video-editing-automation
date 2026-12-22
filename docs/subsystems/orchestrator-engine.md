# 逐句清单与建稿

从 `scripts/run_pipeline.ps1` 进入队列。按 [ADR 0021](../adr/0021-retire-automatic-selection.md) 维护以下入口。

1. `tools/workflow/scheduled.py` 和 `tools/batch_dispatch.py` 检查输入、任务锁与待执行阶段。
2. `tools/edit_plan.py` 校验清单、脚本与可用源文件。用真实语音定长，多镜头合计须能放入对应句长。已定剪的正式时间线可直接接入。
3. `tools/workflow/catalog_intake.py` 处理建稿和修订。`tools/acceptance/catalog_draft.py` 校验实际引用、源片时长和时间窗。
4. `tools/acceptance/catalog_cut_qc.py` 独立复核实际切片。失败时保留原因和原稿。修订后对变化的内容重新验收。

队列、成稿续验和正式交付的边界见[运行与恢复](runtime-and-recovery.md)。
