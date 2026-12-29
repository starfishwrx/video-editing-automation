# 架构决策记录

这些记录回溯归拢已有选择；原决定日期无法确认时明确标注。状态描述决策而非部署，部署与验收须另核验。0001–0006、0008、0009 为已采纳的回溯记录，基线已有相关实现；0007 的实验组默认接入已随 [PR #53](https://github.com/starfishwrx/video-editing-automation/pull/53) 合入 main。各项部署须另核验。

新增、调整或废弃架构决策时，必须在同一次变更、同一 PR 中新增或更新 ADR，记录日期、状态、背景、选择、原因、代价和证据；同步本索引、受影响的 RFC／子系统文档及 `docs/working.md`，并在 PR 说明中链接对应 ADR。对话、计划和开发日志不能代替 ADR。未改变架构决策的普通修复无需新增 ADR。

新决策使用下一个连续编号。替代旧决策时保留原记录，在旧记录中标明已替代并链接新记录，新记录链接被替代项；同步本索引的状态与关联。决策已采纳、实现已合入和生产已部署分别记录，未知日期或状态明确标示，不补造历史。

- [0001 运行时身份与维护源码目录](0001-runtime-identity.md)
- [0002 AI 选镜与直连视觉](0002-ai-selection.md)（含逐单批复、可数商品组、成稿原图抄字、动作结果、固定配音短窗补选、整稿动作去重、普通复看和穷举复看）
- [0003 Windows 统一入口和功能包](0003-windows-modules.md)
- [0004 逐句 TTS 字幕与必要校验](0004-subtitles-and-hashes.md)
- [0005 原生写稿、兼容回退与独立 QC](0005-writing-qc.md)，内容主审部分已由 [0026](0026-independent-cut-agent.md) 替代。
- [0006 短窗证据继承与放置](0006-short-window.md)
- [0007 实验组与默认接入意图](0007-experiment-groups.md)涵盖吸收速度措辞、实验组分窗、纸巾核验、配对预算和旧请求恢复及本轮选镜的整组校验复用。
- [0008 独立时间线与预览边界](0008-timeline-preview.md)
- [0009 冻结输入与有界阶段恢复](0009-frozen-input-recovery.md)涵盖必查复看的完成检查点、视觉缓存迁移、已选镜头的局部放置、已登记短窗及补搜的中断恢复。

2026-11-09 候选变更同时补充 0002 的可选展示排序、0007 的任务限速和复用交互、0009 的备注及复用策略版本绑定；源码合并、部署和真实素材验收须分别核验。

- [0010 纸品最终配音定长与连续静音闸门](0010-final-narration-gate.md)（隔离候选实现，部署和听审待验）

- [0011 按范围验证、并行完整 CI](0011-layered-offline-validation.md)（已采纳；不改变生产质量门禁）

- [0012 有界素材准备恢复与源帧边界对齐](0012-bounded-material-recovery.md)涵盖非视频确证、有限重问与剔除、事件及放置一帧容差、配对召回预算、并行准备、双读取器时长复用及批量写入、成稿取帧和拼图就绪即处理。
- [0013 商品展示动作阶段与入出点](0013-presentation-action-windows.md)涵盖默认 AI 动作窗口、密集短窗、共享池预算、阶段恢复、独立源窗并行和逐句搜索展示连续组。

2026-11-11 的同品类选镜、局部补看及旧任务恢复分别补记在 ADR 0002 与 0009。短钩子在初排时与邻句连播的取舍见 [ADR 0002](0002-ai-selection.md)。

首看定位、按口播核对动作结果及同源重切见 [ADR 0002](0002-ai-selection.md)。

- [0014 跨批次保存素材观察](0014-material-evidence.md)记录 SQLite 结构版本和 HTTP 槽位归还后的证据登记。


- [0015 素材观察与任务选镜分开](0015-material-catalog-editing.md)

- [0016 入库时核对动作时间，按口播时长查表选镜并核对邻镜证据](0016-window-catalog.md)

- [0018 历史源码包保留在 Git 历史](0018-historical-package-archive.md)

- [0019 按商品品类选择剪辑技能](0019-editing-skills-by-category.md)

2026-12-14 统一生产入口时更新了 [0005 后台建稿](0005-writing-qc.md)、[0009 冻结输入恢复](0009-frozen-input-recovery.md)、[0010 纸品配音](0010-final-narration-gate.md) 和 [0019 按品类剪辑](0019-editing-skills-by-category.md)。

- [0020 新订单只按选定的原片和时间窗建稿](0020-sentence-cut-plan.md)

- [0021 移除停用的自动选镜与建稿链路](0021-retire-automatic-selection.md)

- [0022 制作与交付分开调度](0022-parallel-editing-delivery.md)

- [0023 纸品和卫品按工单分组执行](0023-grouped-bot-entry.md)
- [0024 剪辑反馈、盲审与候选检索](0024-material-learning.md)

- [0025 统一分组入口和安装版本](0025-one-runtime.md)
- [0026 独立子代理实审最终裁片](0026-independent-cut-agent.md)（已采纳，含明确纸卫范围、跨进程并发与超时约束，部分替代 0005 的内容主审，待部署）
- [0027 新单和历史合同分别使用各自运行包](0027-frozen-runtime-routing.md)（隔离候选，待部署）

- [0028 纸卫独立审片并行使用 Terra](0028-terra-review.md)（替代 0026 的单路审片约束）

- [0029 两个品类共用查表剪辑入口](0029-catalog-bot.md)

- [0030 纸卫轻量独立审片](0030-lean-review.md)
