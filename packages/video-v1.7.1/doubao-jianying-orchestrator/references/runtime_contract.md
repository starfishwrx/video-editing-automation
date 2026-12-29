# 当前运行入口与恢复

## 订单

先按[逐句选镜与返修](edit_plan.md)核对原文、品类、选中原片和时间窗。操作手册见[Windows 流水线](../../../../docs/windows-pipeline.md)。在包根运行，使用本机私有配置。将 `<id>` 换为本单记录号。

```powershell
uv run --locked --no-sync pwsh -NoProfile -File scripts/run_grouped.ps1 -WorkRoot ./work -RecordId <id> -DryRun
uv run --locked --no-sync pwsh -NoProfile -File scripts/run_grouped.ps1 -WorkRoot ./work -RecordId <id>
```

试跑只查调度与输入结构。正常执行会读取已选文件并按配置调用服务。批量执行省略 `-RecordId`。单条和批量新单使用 `tools.workflow.grouped`。原定时任务保持原样。任务状态与本轮记录保存在工作目录。

## 失败后如何继续

- 没有草稿时，先核对 `catalog_draft.plan` 或 `catalog_draft.edl`。缺少画面、音频或时间窗时补齐对应输入。仅有旧匹配报告无法建稿。
- 已有草稿时，先核对任务、草稿身份、素材和冻结的收据。只续尚未完成的质检或交付。画面有误时另建修订版，保留原稿与原判。
- 正式分发要求正式来源、草稿和当前输出质检通过。预览、失败、证据不足或版本不符均不能自动报正式成功。交付与回读见[草稿分发](draft_delivery_and_recovery.md)。

## 诊断

- `uv run --locked python doubao-jianying-orchestrator/run.py env` 检查运行环境。`--profile base` 只看基础工具。模型配置见[环境说明](../../ENVIRONMENT.md)。
- `analyze-shots` 只读一条明确指定的原片，`--no-vision` 跳过模型。禁止将目录或整批原片拆成单片任务。
- `diagnose-timeline --draft <目录>` 检查已有草稿。诊断结果不能证明剪映实播通过。
- 读包根 `VERSION` 确认源码身份。生产安装、定时任务、成片验收和交付回执分别核验。
