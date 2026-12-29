# 快速开始（Windows / PowerShell）

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.1/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。

从当前源码开始验证本地工具链，再准备真实素材和服务做预览。下面的合成视频步骤不调用视觉模型、TTS、剪映 GUI、NAS 或飞书。

## 1. 获取源码与依赖

需要 Git、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.11 或 3.12。当前活代码目录名为 `video-v1.7.1`，实际版本从 `VERSION` 读取。

```powershell
git clone https://github.com/starfishwrx/video-editing-automation.git
cd video-editing-automation/packages/video-v1.7.1
uv sync --locked
Get-Content VERSION
uv run --locked python -X utf8 doubao-jianying-orchestrator/run.py --help
```

后续命令都在这个包根执行。不要切到实验包，也不要对系统 Python 安装依赖。

音色表和自动 BGM 曲库随仓库及源码包交付，无需从其他机器复制 `data/`。可离线运行 `run.py list-library --kw TVB` 检查名称；生产 `env` 会检查表是否缺失或损坏。元数据能查询不等于云端合成／下载已获授权或可用，详见[资源说明](../packages/video-v1.7.1/jianying-editor/resources/catalogs/README.md)。

## 2. 离线代码验证

```powershell
uv run --locked python -X utf8 -m unittest discover -s tests -q
uv run --locked python -X utf8 -m unittest discover -s doubao-jianying-orchestrator/tests -q
```

两条命令退出码都应为 0。单测中的模型响应使用模拟；测试成功不代表真实视觉准确率、服务可用或生产已部署。更多验收要求见[测试策略](test.md)。

## 3. 本机配置与抽帧示例

在独立 PowerShell 会话中操作。示例把私有配置、素材和草稿放在忽略的 `work/`，避免进入源码和发布包。

```powershell
New-Item -ItemType Directory -Force work/quickstart/media, work/quickstart/drafts | Out-Null
# 首次准备时复制；已有本机配置时保留并人工核对。
if (-not (Test-Path work/config.local.ps1)) {
    Copy-Item examples/config.example.ps1 work/config.local.ps1
}
. ./work/config.local.ps1
Copy-Item examples/manifest.preview.json work/quickstart/manifest.json
```

配置模板默认启动独立 Codex 子代理。使用队列账号运行 `codex login status`，确认能调用支持图像和结构化输出的 Codex CLI。详见[环境合同](../packages/video-v1.7.1/ENVIRONMENT.md)。

准备 FFmpeg。若已配置 `FFMPEG_BIN` / `FFPROBE_BIN`，会直接复用；否则 Windows 引导器下载便携工具到技能的 `bin/`（需要网络，不运行安装器）。

```powershell
$tools = uv run --locked python -X utf8 doubao-jianying-orchestrator/run.py setup-ffmpeg | ConvertFrom-Json
if ($tools.status -notin @('READY', 'ALREADY_READY') -or -not $tools.ffprobe) {
    throw 'FFmpeg/ffprobe 未就绪；检查输出并配置 FFMPEG_BIN/FFPROBE_BIN。'
}
$env:FFMPEG_BIN = $tools.ffmpeg
$env:FFPROBE_BIN = $tools.ffprobe

& $env:FFMPEG_BIN -y -hide_banner -loglevel error -f lavfi `
  -i 'testsrc2=size=640x360:rate=25' -t 3 -c:v libx264 -pix_fmt yuv420p `
  work/quickstart/media/sample.mp4
if ($LASTEXITCODE -ne 0) { throw '合成视频失败。' }

uv run --locked python -X utf8 doubao-jianying-orchestrator/run.py analyze-shots `
  --input work/quickstart/manifest.json --report-dir work/quickstart/extract-report --no-vision
if ($LASTEXITCODE -ne 0) { throw '抽帧失败；检查输出中的素材或探测问题。' }
```

检查 `work/quickstart/extract-report/shot_candidates.json`：`shots` 应非空，`pending_items` 不应含读帧/探测失败；`temporary_shot_frames/` 应有可读图片。无视觉调用时描述为空或保持待分析是正常结果。`SHOT_ANALYSIS_READY` 表示候选文件已生成，不是视觉认证。

合成图案只用于验证文件路径、解码、抽帧和 JSON。它不提供商品卖点或识图效果的验证素材。再次演示时使用新的 report 目录以保留之前的结果。

## 4. 真实素材的单任务预览

从队列示例创建独立副本，由助手按[逐句选镜清单](../packages/video-v1.7.1/doubao-jianying-orchestrator/references/edit_plan.md)填写同款原片、逐句原文和时间点，核对音色、商品、规格与 `delivery_mode=preview`。

```powershell
if (-not (Test-Path work/quickstart/queue.json)) {
    Copy-Item examples/queue.example.json work/quickstart/queue.json
}
# 编辑 queue.json，示例记录的 record_id 为 paper-demo-701。
```

默认主审使用本机 Codex CLI 登录态。预检只检查配置，真实剪辑会用到配音服务和独立质检额度。

建稿前，按环境合同准备已授权的无头后端，配置 `JIANYING_HEADLESS_ROOT`、匹配的 `JIANYING_INSTALL_DIR` 和静态字体 `JY_HEADLESS_FONT`（或任务的 `subtitle_font_path`）；草稿库放在剪映首页库之外。

新机器或新的 Windows 运行账号还需要完成剪映首次初始化：用实际运行流水线的同一用户启动已安装的剪映，完成首次设置，让剪映自行建立默认本地草稿目录和首页索引。仅创建独立输出目录不能替代这一步。若预检返回 `HEADLESS_HOST_NOT_INITIALIZED`，先完成初始化再重跑；不要手工创建、复制或覆盖 `root_meta_info.json`，也不要借用其他账号的索引。

先检查默认生产环境，再从同一个入口运行队列中的单条任务：

```powershell
New-Item -ItemType Directory -Force $env:JY_DRAFT_ROOT | Out-Null
uv run --locked python -X utf8 doubao-jianying-orchestrator/run.py env
if ($LASTEXITCODE -ne 0) { throw '请先处理生产环境报告中的阻断项。' }
# 查看计划；不调用模型，也不建稿。
pwsh -NoProfile -File scripts/run_grouped.ps1 `
  -QueuePath work/quickstart/queue.json -RecordId paper-demo-701 -DryRun
# 完整执行将调用已配置的模型及配音服务。
pwsh -NoProfile -File scripts/run_grouped.ps1 `
  -QueuePath work/quickstart/queue.json -RecordId paper-demo-701
```

入口还会按任务配置在建稿或配音之前检查建稿环境、媒体工具及模型配置。根据运行结果、`work/pipeline_runs/` 与 `work/<record_id>/done.json` 处理阻断；草稿写出后独立视觉 QC 会读取实际草稿。预览仅保留本地，不会自动变成正式交付。真实剪映打开、编辑保存重开以及人工音画审阅仍需另外验收。

`run.py analyze-shots` 只用于点名单片诊断。新单使用 Windows 队列。仅运行抽帧命令无法取得正式验收结论。

## 5. 接入生产前

单条恢复沿用原队列和工作目录，运行 pwsh -NoProfile -File scripts/run_grouped.ps1 -RecordId <record>。
