# 子系统：队列与闭环工具（package-tools）

- 活跃代码：`packages/video-v1.7.0/{batch_worker.py, closed_loop.py, tools/*.py, tools/workflow/, tools/queueing/, tools/acceptance/, scripts/}`；两份历史 PowerShell 入口仅为退役提示。

## 1. Windows 整体脚本与队列

- 纸品与卫品新单从 `scripts/run_grouped.ps1` 进入 `tools/workflow/grouped.py`，独立进程按资源槽运行 `group_worker.py`。定时和恢复沿用同一入口。安装定时任务使用 `scripts/install_pipeline_task.ps1`，不运行安装脚本就不会注册。完整参数见 [Windows 脚本运行](../windows-pipeline.md)。
- 续跑时在原参数上加 `-RecordId`。系统核对冻结凭据，选择继续质检或交付。
- 每轮追加 `batch_dispatch_progress.jsonl`；完整观察保留在 `dispatch_runs/`。用 `python -m tools.throughput_calibration --run <run.json>` 比较真实批次，不清生产缓存或额外调用模型。只有已确认账户容量才使用 `--confirmed-account-capacity 40` / `80`。
- 工作根：`work/batch_queue.json`（记录列表）；每条任务落 `work/<record_id>/`
- `done.json` 为权威终态收据；历史 start 事件/活跃进程都会被它覆盖
- 环境变量控制：
  - `JY_TASK_SKIP_CURRENT=1`：跳过当前卡住的条目并选下一条
  - `JY_TASK_RECORD_ID`：仅执行指定记录
  - `JY_TASK_FORCE_REBUILD`：强制重建（谨慎使用）
- 关键文件：`progress.jsonl`（事件流）、`task_status_snapshot.json`（当前权威状态）

## 2. 闭环与交付（`closed_loop.py` 与 tools）

- 当前候选的 `ship_one` 与修复入口复用 `tools.draft_delivery.collect_delivery_stage` 收集实际引用；`publish_tree` 在同级隐藏目录读回核验后才重命名发布。两个归档入口通过官方导出/导入将每版素材绑定到最终目录，旧目录移动不影响归档稿。安装完整性用 `tools.delivery_runtime` 同时检查 pipeline 与 skills 执行位置；见当前包 `docs/NAS_DELIVERY_STABILITY.md`。
- `audit`：读取 `task.json/done.json` 与 `report/draft_visual_qc.json`，按策略校验是否满足正式交付（明确 formal、独立 QC=PASS、四项自动验收、包完整）
- `archive-parent`：把多版本草稿归档到一个父目录（`版本1/版本2/...`），核验后回写收据
- 分发后读回与归档检查遍历当前草稿树，每个已纳入目录哈希的素材同时用这次读取的 SHA-256 与实际引用文件比较。各次验收仍独立读回，原生草稿继续走原生资产校验。[真实归档读回对照](../production-throughput.md#正式草稿归档读回)
- `table-update`：将“草稿目录/成片状态”等回写业务表（飞书 Base），使用 `LARK_BASE_TOKEN`
- `failure-update`：失败/部分失败回执，写“任务状态=生成失败”与“问题反馈”摘要；不写“草稿文件/成功状态/NAS 路径”
- 唯一维护实现为 `tools/workflow/closed_loop.py`；根 `closed_loop.py` 与 `tools/closed_loop.py` 是同一实现的兼容入口，使用一致的 QC、Windows 自动验收与分发收据闸门。普通导入共享模块状态；两条路径支持包外工作目录直接执行。

## 3. 评估与收据（`tools/*.py`）
- `tools/selection_preview.py` 渲染已经明确的源窗和音轨。
- `tools/acceptance/{evaluation,task_review,delivery_gate,finalization}.py`：四项当前证据验收、正式交付前检查和交付协调；`production_eval.py` 只兼容旧导入，`eval_bootstrap.py` 可独立冻结输入。
- `material_index.py/material_library.py`：素材索引/库工具（不在当前默认生产路径自动写入素材库）
- `classify_feedback.py`：将业务反馈归类到可复用规则候选，产出可审计规则文本
- `feedback_candidates.py`：只追加私有反馈候选与人工审核/回归/发布事件，不在运行中提升全局规则
- `tools/sentence_review.py` 收集并比对已存在的逐句复核记录。
- Mac 交接、人工 prepare/collect 和旧批准文件不再进入运行链。

## 4. 已退役的 Windows 入口

单条恢复沿用原队列和工作目录，运行 pwsh -NoProfile -File scripts/run_grouped.ps1 -RecordId <record>。

机器人单条正式任务使用 `scripts/run_grouped.ps1 -RecordId <id>`，批量省略记录号；manifest CLI 是底层建稿/诊断入口。此改动不自动开启队列，不修改宿主计划任务，也不替换已经生成并使用中的生产脚本。

## 5. 测试
- `packages/video-v1.7.0/tests/`：包级测试（评估/队列/守卫/索引）
- `test_task_control.py` 与 `test_visual_qc_delivery_contract.py` 检查任务锁、续验和分发。

## 6. 运行时服务边界

- 独立复核使用当前成稿。历史报告不能代替新稿的画面证据。
- worker 的纯输入、失败分类、任务选择与并行互斥合同位于 `tools/queueing/contracts.py`，调度和执行继续从正式 dispatcher 进入。

## 纸品和卫品的新单

纸品与卫品 Bot 共用 [查表剪辑入口](../../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。 见 [ADR 0029](../adr/0029-catalog-bot.md)。验收覆盖跨商品拒绝、指定句返修、独立审片失败、旧单防重、历史包完整性与回填读回。
