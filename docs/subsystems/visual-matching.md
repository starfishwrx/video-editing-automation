# 逐句画面与独立质检

> 纸卫查表新单使用 [轻量独立审片](../adr/0030-lean-review.md)。正式单先 local 审片，授权后用 ship 发货。旧模型、数字判定和恢复入口不适用于新单。

按[剪辑清单](../../packages/video-v1.7.0/doubao-jianying-orchestrator/references/edit_plan.md)记录对应口播、已确认原片与时间窗。禁止自动扩展到商品目录或对整库逐条发起识别。

- `vision/source_review.py` 对点名原片按解码时间戳取帧。`vision/window_catalog.py` 记录动作、结果和不确定处。缓存命中不能代替成稿检查。
- 代理主审和旧稿回退共用 `tools/acceptance/catalog_cut_qc.py`。
- 观察不清或回答格式不合格时保留原始结论。修订后复核实际新切片和关联组，任何旧版 PASS 都不能直接授权新版。
- `quality/draft_visual_qc.py` 与 `ai_editor_contract.py` 仍核对历史草稿绑定的证据。旧报告不会触发生成或重新选镜。

## 新稿主审和复看

普通批次、分组、单条和原目录返修都由 `scripts/run_grouped.ps1` 进入。清单或显式时间线在 `catalog_intake.process` 做完 Windows 媒体、声音来源、音量、字幕和源窗核验后，由 `catalog_cut_qc.check` 默认转到 `agent_cut_qc`。单独调用 check 只做内容复核，不授权交付。

用计划任务账号运行 `codex login status` 和 `codex exec --help`，核对 CLI 支持临时会话、忽略用户配置、图片、JSON 事件、结构化输出和只读沙箱。本机验证使用原生 Codex CLI 0.179.0。可用 `JY_QC_CODEX_BIN` 指定绝对可执行路径。使用已授权的账号和素材，先在隔离目录实测整稿，注意实际调用会将帧图和口播等证据送往账号对应服务并消耗额度。

- `agent_media` 沿实际时间线和速度裁出每句视频，覆盖前后间隔。用每秒约 5 帧、首尾及切点两侧的帧图连看全稿，另有字幕起止和每 100 毫秒旁白、配乐的单声道电平。主审自主选择复看句，第二轮将这些句子加密到约 15 帧每秒。复看仍拿到整稿。帧图标有句号、句内帧号和全片时间。
- `agent_runner` 在临时目录运行全新 `codex exec`，禁用 shell、插件、应用和继续派发。只传本次审片数据，不传选镜理由、客户工单标识、工作目录配置、旧模型答案或返修指令。模型由 CLI 登录服务选择。模型名与回执协议分开记录，未从事件中读取到模型名时不推断。
- `report/<稿名>/catalog_agent_qc.json` 的 `sentences` 按句列出可见事实、原因、节奏、连续性、未覆盖项和返修建议。`evidence_us` 为全片微秒。`agent/<attempt>/` 保存实际裁片、裁片验证、图片、输入和 CLI 事件。重试保留旧尝试。若源窗拆分累计取整导致帧数不足，会按现有累计帧时钟重裁并重验，仍使用同一源窗。
- `task_review`、`evaluation`、`delivery_gate` 和批次计数共用现有消费入口。读取时复算材料、时间线、文案、任务、提示、帧图和会话答复绑定，不再次调用代理。只有每句均有效且通过才记 PASS。确定的内容问题记 FAIL，按位置换镜后交新版。材料不足、缺调用记录、错帧、超时、失效或格式不合格均为 UNCERTIFIED。按原参数加 `-RecordId` 从原目录续验，遵守原重试上限。先查 `done.json`、报告 error 和对应 attempt，认证失败时不要先改画面。

## 切换和回退

先对齐并行分支，确认新包清单和安装面一致。冻结的旧订单继续使用原版本、原工单目录和原运行配置。仅对未绑定且明确标记纸品或卫品的新单默认 `JY_CATALOG_QC_REVIEWER=agent`。通用和不明品类保留原提供方，混批按任务逐条预检。冻结后协议变化不得续用原回执。同机各队列应使用同一账号及同一 `JY_SLOT_DIR`，该目录同时只允许一稿进入独立主审，含裁片生成和按需复看。实际调用仍占用共享视觉名额。排队消耗任务预算，拿到名额后 `JY_QC_AGENT_TIMEOUT_S` 默认 1200 秒，受剩余任务和阶段时间限制。回放已有回执不占主审名额。密集取帧可能增加模型用量和复核时间。交付前仍需核对同批同款相似开场及实际试听。

切换前以实际运行账号验证原生 CLI、非交互登录、可用额度和隔离样例。禁止拿正式队列做冒烟。超时先看报告的 `error`，队列等待、媒体读取、具体句裁片、音频和代理回合分别排查。额度、登录或临时故障恢复后从原目录定向续审，首次尝试后最多续验两次。超过上限需人工处理，不删除状态、重投或改判。交付阶段发现证据失效应停下核查。

暂停新单后可将新运行显式切回 `JY_CATALOG_QC_REVIEWER=legacy`，并恢复千问直连配置。旧版读取 `catalog_cut_qc.json` 并验证旧分组协议。两种判定不可互换，不能以回退重判已有拒绝稿。已有冻结身份与运行包不匹配时应恢复对应完整安装备份及活动记录。不得通过改环境、改报告或改任务身份绕过历史判定。

检查 `test_agent_cut_qc.py`、`test_catalog_intake.py`、`test_catalog_cut_qc.py`、`test_catalog_dense_overlap.py`、`test_visual_qc_delivery_contract.py` 和 `test_ai_editor_qc.py`。

## 剪辑学习库

[候选检索和盲审](../material-learning.md)只提供复看线索。新素材诊断可从独立版本读取同品类观察提示，旧计划仅用于对照。

## 纸品和卫品的新单

纸品与卫品 Bot 共用 [查表剪辑入口](../../packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。 见 [ADR 0029](../adr/0029-catalog-bot.md)。验收覆盖跨商品拒绝、指定句返修、独立审片失败、旧单防重、历史包完整性与回填读回。
