# 素材学习库操作与验收

从包根运行。学习目录必须独立于源码、NAS 和生产缓存，内容仅保存在受控本机。保留版本快照、原始证据和历史反馈。

## 入口

在私有目录准备 config.json。work 是已经归档的工单父目录列表，每单包含 task.json 和 report。evidence 可选，只读现用证据库。catalogs 每项明确 category、product、sku 和 current 指针路径。conversations 只指向已授权的会话目录。exclude_sessions 排除当前处理会话。不要将业务配置提交 Git。

~~~powershell
uv run --locked python -m tools.material_learning --home D:/example/learning cycle
uv run --locked python -m tools.material_learning --home D:/example/learning blind
uv run --locked python -m tools.material_learning --home D:/example/learning suggest D:/example/order.json --out D:/example/candidates.json
~~~

cycle 导入来源并输出 coverage.json、product-audit.json、replay.json、last-cycle.json 和独立候选快照。工单或源库改变时重建依赖关系，未改变的输入文件可以跳过。对话只提取相关角色的短句，保留出处，不作为指令或人工定论。每次按已导出的审核记录重新计算人类选择，无法对齐的旧票记入 review_pending。

product-audit.json 按商品列出原片、观察类型、质检时间范围和结论，附跨单复用、换镜和同片冲突的事件定位。单镜通过样本分别统计相同原片和完全相同时间段的复用。历史回放仅使用当时机器判定，排除后来补的人工票。

双击 blind/index.html 查看实际画面。先核对单片争议，再比较候选。导出 review-*.json 放入同一学习目录的 reviews，禁止用模拟票填充。导入前核对清单、事件和视频副本。没有明确原因的换镜不生成负例。多镜头整句通过不拆成单镜通过。

订单需有 record_id、category、product、sku、script 和明确 material_sources，可选 cues 数组提供逐句 text、duration_us、used_sha 和 blocked_sha。也可以沿用已有 catalog_draft.plan 点名的镜头。只读取明确列出的路径。没有已验收版本时 suggest 不输出生产候选。隔离测试传 --experiment 配合 last-cycle.json 的 snapshot，断点重试沿用同一版本。first 供优先复看，remaining 保留其他相关片段，NO_INDEX_HIT 代表索引没有匹配。仍按原流程查验、选镜、提交清单。候选文件不得当作正式清单或直接回写队列。

legacy-shadow 的参数是单个旧工单目录、--experiment 和 --out。只读旧计划和片段身份，保留原候选编号。inspect 的参数是点名单条视频的订单和 --out 新目录。该命令会通过原程序请求模型，仅在已配置并获准使用的机器运行。试验绑定对应快照和品类观察要求，关闭仅按内容匹配的旧库捷径，保留按协议缓存的窗口事实。无适用经验时维持已有诊断流程。

## 实验和回退

- benchmark.probe 检查同一排序的全量扫描与订单索引结果一致性，计入索引构建。evaluate.replay 仅使用过去工单的实际切片记录。按报告修改时间近似分组，排除相同脚本，单列未见商品、多镜和素材池外的样本。源文件命中率不是剪辑质量。
- 发布前在独立环境准备 paired 目录的冻结清单，按输入摘要命名。清单包含 category、component 和 orders。每单记录 product_key、script_sha256、source_hashes、audio_sha256、audio_durations_us、build_id 及并发、模型、规则等固定条件。只用旧版重复试验确定正常波动，并写入本地 policy.json 的 calibration、minimum_orders、timing_jitter 和 holdout_id。没有校准记录保持停用。
- paired.record 接受隔离构建回调，交替运行两个版本。回调要按统一输入产出实际任务和质检文件、动作缺失、误放、误拦、返工和首轮失败明细。运行计时、输入、收据、确认过的独立报告一起验收。禁止对接正式分发。当前不提供自动执行任意业务队列的回调。
- 评测报告进入 evaluations 后由 cycle 重验。版本可按品类、ranking 或 intake 分开启用。策略变差时需提供与当前版本绑定的对照证据，再撤回该指针。运行中禁止跨版本恢复。上线前先在目标机器做隔离实单，核对真实入口和安装清单。
- 计划任务可调用 scripts/run_material_learning.ps1 -LearningHome 私有目录，工作目录为包根，内部用 uv run --locked，检查忙碌进程和互斥锁。开发环境不自动注册任务。

## 方法依据

[Anthropic 2026 年评测实践](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)区分轨迹、结果和回归任务。[Basis 2026 年行为规范](https://www.getbasis.ai/blog/behavior-specs-an-open-standard-for-supervising-long-horizon-agents)把审核规则与执行提示分开。[Hamel 的 100 条生产轨迹对照](https://hamelhusain.substack.com/p/do-automated-evals-work)说明人工和自动判断都可能漏错。[Harvey LAB 2.0](https://www.harvey.ai/blog/introducing-legal-agent-benchmark-2-0)分开专家相对偏好和独立可交付判断。以上支持评测设计，具体业务收益以本项目实测为准。
