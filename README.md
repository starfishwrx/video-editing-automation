# 纸品和卫品自动剪辑

> 纸品和卫品共用独立轻量审片。只查卖点对应、大量相似动作、动作截断、同场吸水实验的三阶段连续性、画面与口播时长。按口播意思判断，几倍吸收力配吸水实验即可。没有精确包数镜头时，同款多包、整箱或堆放均可表达量感。无法数清不退稿，明确矛盾才指出。

纸品与卫品 Bot 共用 [查表剪辑入口](packages/video-v1.7.0/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。

用**同款商品的实拍视频和口播文案**，做一份**能在剪映里接着改的草稿**。AI 按每句话挑镜头，程序配好旁白、字幕和音乐。可以先试剪一条，也可以同款批量剪。有初稿时，可以只改有问题的那几秒。

[交新任务](#怎么交任务) · [看剪得对不对](#纸品和卫品分别看什么) · [改旧稿](#已有草稿怎么改) · [找预览和正式稿](#预览和正式稿去哪里看) · [在电脑上运行](#快速开始)

## 怎么交任务

抽纸、厨房纸、湿厕纸走**纸品**，卫生巾、护垫、安睡裤走**卫品**。两类可以同批剪，每一行按自己的商品和文案选镜头。

把需求发给剪辑同事或已接入任务表的剪辑助手。表里填过的，给表名和行号就行。没有任务表，就直接给商品名和规格、完整文案、原片文件夹、音色和交付要求。要用旧配音、指定音乐或参考片，一起附上文件或链接。

**剪纸品，先看效果**

> 纸品表第 701 行，厨房纸，140 抽这款。用表里的文案、音色和素材文件夹，音乐自动选。讲抽数时拍清包装，讲擦水时要看到桌面擦干净。先发一条带声音的 MP4 给我看，暂时别回填飞书。

**批量剪卫品**

> 卫品表第 801 到 803 行，日用卫生巾，每行按自己的文案、音色和素材剪一条。照附件参考片的节奏剪，三条开头尽量换场景。吸收实验要看到最后提起的纸巾。先给我看三条预览，缺哪段标出来。

以上是虚构示例。接单人或接单程序先把任务写进剪辑电脑的[本地清单](#快速开始)，再手动或定时开剪。剪辑脚本不会自己去飞书抓单。想知道剪到哪了，把表名和行号发给接单人查进度。

## 一条视频怎么剪出来

1. **按句挑镜头。** 剪辑助手对照同款历史稿、已知的原片时间点和本单备注，先给具体卖点选镜头，再给介绍句找展示画面。找不到就标出缺哪段动作，不扫描整库。
2. **交选镜清单。** 助手把每句原文、原片名、入点和需要锁定的出点填进[同一份清单](packages/video-v1.7.0/doubao-jianying-orchestrator/references/edit_plan.md)。同款批量共用素材信息，每条单独检查开头和动作是否重复。
3. **按实际配音放镜头。** 程序生成或沿用原配音。比如一句念了三秒，可以把一秒给抽取，两秒给擦水。草稿保留整条原片，剪口还能在剪映里调整。
4. **做草稿，逐句检查。** 把画面、旁白、原文字幕和音乐放到剪映时间线上。再让 AI 独立检查实际剪进去的画面。原片拍到了擦干的桌面，草稿却在手刚碰到水时就切走了，这句就得改。

## 纸品和卫品分别看什么

审片时打开声音，按正常速度看。先听旁白有没有断字、音乐有没有盖住人声，再对照字幕和画面，看看说到卖点的那一刻能不能看清楚。

| 听到的口播 | 画面里要看清什么 |
| --- | --- |
| 纸品 · “一包 140 抽” | 拍清本款包装上的“140 抽”。摆一桌纸只能看出包多。 |
| 纸品 · “抽一张，擦掉桌上的水” | 纸从包里抽出来，碰到水、擦过去，最后露出擦过的桌面。 |
| 纸品 · “打湿了拉也不容易破” | 先看见纸湿了，再看双手拉扯和拉完的纸。 |
| 卫品 · “每片独立包装” | 看清未拆的小包和封边。讲“一撕就能把离型纸一起揭开”时，才需要看清连续揭开的动作。 |
| 卫品 · “裤腰有弹力” | 拉宽腰口再松手，看见腰口回弹。拉裤脚说明不了腰部弹力。 |
| 卫品 · “吸收后，拿纸按一下看看” | 看清倒液、液体被吸收、纸巾按压、提起，最后看纸面有没有沾液。 |

**卫品反渗实验要用同一次实拍。** 可以分几个文件拍，也可以跨几句口播剪。样品、布景和液体状态要接得上。过程可以加快，结果要看清。纸巾贴在巾面上时会透出底色，提起来才能看清纸面有没有沾液。

**同款连剪多条，把每条的前三个镜头放在一起看。** 换了文件，观众看到的可能还是同一张桌子、同一叠包装。优先换场景或亮相动作，把实验留给讲实验的那句话。

[纸品选镜示例](packages/video-v1.7.0/docs/PAPER_PRODUCTION_RULES.md) · [卫品各部位怎么拍](packages/video-v1.7.0/weipin-video-editing/SKILL.md) · [卫品实验怎么剪](docs/weipin-experiments.md) · [怎么参考已有成片](packages/video-v1.7.0/doubao-jianying-orchestrator/references/reference_editing.md)

## 已有草稿怎么改

说清楚**哪一版、哪几秒、想看到什么、哪些要保留**。比如看完厨房纸初稿，可以这样反馈。

> 纸品第 701 行第 1 版，第二句“擦掉桌上的水”只看到手伸过去。把这两秒换成能看到擦完桌面的镜头。其他句子、配音和音乐保留，改完给我看第 2 版。

剪辑同事先找到原稿、选镜记录和原音轨，在副本里连看前后两镜。原片里拍到了结果，就试着把剪口往后挪。没拍到就换同款镜头。几句话连着讲同一个实验，还要把整组一起复查。

交回新版时，标出改动的秒数、复查结果和还需确认的地方。比如卫品原片都只拍到纸巾按下去，就列明缺少“提起纸巾展示纸面”这一段，方便补素材或调整文案。

[纸品和通用剪辑操作](packages/video-v1.7.0/doubao-jianying-orchestrator/SKILL.md) · [同款批量返工和完整原片交付](packages/video-v1.7.0/doubao-jianying-orchestrator/references/batch_rework.md)

## 预览和正式稿去哪里看

| 你要什么 | 最后拿到什么 |
| --- | --- |
| 先在剪映里看 | 默认在剪辑电脑上留审片草稿和质检结果。向接单人要草稿位置和版本号。预览模式不会自动上传共享盘或回填飞书。 |
| 发到手机上看 | 明确说“导出带声音的 MP4”。剪辑同事按指定版本另行导出，标清任务号和版本。 |
| 交给同事继续剪 | 要正式的剪映工程。接收方连上同一个共享盘（NAS），按交付路径或飞书的草稿链接找到对应版本，用剪映打开。保留共享盘原目录，移动后工程可能找不到素材。 |

**从预览到正式交付**

> 纸品第 701 行第 2 版确认了。按这版交剪映工程，保留完整原片。质检通过后放到共享盘，回填飞书，把路径和检查结果给我。

保留完整原片有什么用？比如 12 秒的原片只剪了第 3 到 5 秒，接手的人还能把起点往前拉。交稿前要核对原片和剪入的位置，找不到原片就标明缺哪条。

**什么时候算交好了？** 程序会核对这次的任务内容、运行环境、草稿和引用的素材，再确认独立画面质检是否通过。四项都通过后，才按配置分发到共享盘并回填飞书。自动检查和人工审片分别记录。

交付后要确认共享目录里的工程和素材能读取，再逐条核对飞书的**草稿链接、任务状态、成片状态**。纸品在 `分发草稿` 里按商品和任务号找，例如 `厨房纸AI智能剪辑Rev1任务701`。返工交新版用 `Rev2`，同一版重试交付沿用原版号。

**中途停了怎么办？** 带上任务号、版本和报错，先查上一步做到了哪里。能用的配音和选镜记录继续用，已经有稿就从没完成的质检或分发步骤接着处理。

## 快速开始

负责在 Windows 电脑上跑任务的同事，按需展开下面三项。

<details>
<summary><strong>第一次安装，先用示例看看电脑会处理哪条任务</strong></summary>

在 Windows 上准备 Git、PowerShell 7、uv 和 Python 3.11 或 3.12。在 PowerShell 里运行以下命令。

```powershell
git clone https://github.com/starfishwrx/video-editing-automation.git
Set-Location video-editing-automation/packages/video-v1.7.0
uv sync --locked
pwsh -NoProfile -File scripts/run_grouped.ps1 -WorkRoot ./work `
    -ConfigPath ./examples/config.example.ps1 -QueuePath ./examples/queue.example.json `
    -RecordId paper-demo-701 -DryRun
```

看到 `paper-demo-701` 的状态是 `PLANNED`，说明脚本读到了这条任务。`-DryRun` 只列计划，不检查真实素材是否够用，不调用模型，也不生成视频或草稿。

</details>

<details>
<summary><strong>换成自己的文案和原片，先剪一条</strong></summary>

以下操作都在 `packages/video-v1.7.0/` 目录里完成。

**第一步，准备本机清单。** 把[配置模板](packages/video-v1.7.0/examples/config.example.ps1)复制到 `work`，已有配置就保留。

```powershell
New-Item -ItemType Directory -Force -Path ./work | Out-Null
if (-not (Test-Path ./work/config.local.ps1)) {
    Copy-Item ./examples/config.example.ps1 ./work/config.local.ps1
}
```

新建 `work/batch_queue.json`，或在已有清单里追加一条记录。剪辑助手逐句填写 `catalog_draft.plan`。只给商品目录会报 `EDIT_PLAN_REQUIRED`。下面是虚构示例，请换成自己的任务内容。`category` 纸品填 `zhipin`，卫品填 `weipin`。`record_id` 是清单里唯一的任务标识，`row` 是表里的任务编号。`bgm` 留空会自动选曲。

```json
[
  {
    "record_id": "paper-demo-701",
    "row": 701,
    "title": "厨房纸擦水演示",
    "category": "zhipin",
    "product": "厨房纸",
    "sku": "140抽",
    "script": "一包一百四十抽。抽一张，擦掉桌上的水。",
    "material_dir": "C:/video-inputs/kitchen-paper",
    "voice": "真人播客女",
    "bgm": "",
    "count": 1,
    "delivery_mode": "preview",
    "catalog_draft": {
      "plan": [
        {"text": "一包一百四十抽。", "shots": [
          {"source": "包装.mp4", "start_s": 1.5}
        ]},
        {"text": "抽一张，擦掉桌上的水。", "shots": [
          {"source": "抽取.mp4", "start_s": 0.6, "weight": 1},
          {"source": "擦水.mov", "start_s": 2.1, "end_s": 3.8, "weight": 2}
        ]}
      ]
    }
  }
]
```

**第二步，核对任务号。** 把下面命令中的 `paper-demo-701` 换成清单里的 `record_id`，检查计划里是否只有你要剪的那一条。

```powershell
pwsh -NoProfile -File scripts/run_grouped.ps1 -WorkRoot ./work -RecordId paper-demo-701 -DryRun
```

**第三步，配好电脑再试剪。** 用实际运行队列的 Windows 账号登录本机 Codex CLI，供独立审片子代理使用。按[安装步骤](docs/quickstart.md)和[环境说明](packages/video-v1.7.0/ENVIRONMENT.md)设置 `work/config.local.ps1`。准备 FFmpeg、ffprobe、视觉和配音服务，指定独立草稿目录 `JY_DRAFT_ROOT`。默认方式需要单独授权的剪映后台组件、匹配的剪映安装和字幕字体。用运行脚本的账号打开剪映，完成首次设置。

```powershell
. ./work/config.local.ps1
New-Item -ItemType Directory -Force -Path $env:JY_DRAFT_ROOT | Out-Null
uv run --locked python -X utf8 doubao-jianying-orchestrator/run.py env
```

- `HEADLESS_ROOT_REQUIRED` 表示要把 `JIANYING_HEADLESS_ROOT` 指向已授权的组件目录。如果机器用[后台兼容写稿方式](docs/windows-pipeline.md)，设置 `JY_BACKGROUND_DRAFTS_ONLY=1`，去掉显式指定的 `JY_DRAFT_BACKEND=headless`。
- `VISION_CONFIGURATION_MISSING` 表示需按[视觉服务说明](docs/model-and-vision.md)补齐配置。按示例配置千问直连，检查 `JY_QWEN_BASE_URL`、`JY_QWEN_MODEL` 和 `JY_QWEN_API_KEY`。

**环境检查返回 `READY` 后，再运行下面这条。** 实际剪辑会把相关画面和文案发给配置的服务，可能产生费用。只用获准的服务，把密钥、素材和任务记录留在本机私有目录。

```powershell
pwsh -NoProfile -File scripts/run_grouped.ps1 -WorkRoot ./work -RecordId paper-demo-701
```

- **批量剪**时，省略 `-RecordId` 会处理清单里本轮符合条件的任务。先加 `-DryRun` 核对范围，再执行。定时运行用同一入口。
- **正式交付**时，把正式任务的 `delivery_mode` 设为 `formal`，按[交付说明](docs/windows-pipeline.md#查表初稿的正式交付)提交对应版本并重新验收。`preview` 是默认的本地审片模式，改旧稿状态不能代替正式验收。

</details>

<details>
<summary><strong>草稿、质检记录和报错在哪里找</strong></summary>

| 想查什么 | 默认位置 |
| --- | --- |
| 生成的剪映草稿 | 配置里的 `JY_DRAFT_ROOT` |
| 这次选了哪些任务，哪些被跳过 | `work/pipeline_runs/` |
| 一条任务的结果和交付状态 | `work/<record_id>/done.json` |
| 选镜依据、逐句质检和失败原因 | `work/<record_id>/report/` |
| 正式验收的检查结果 | `work/<record_id>/eval/` |

[单条、批量与定时运行](docs/windows-pipeline.md) · [单独渲染工作预览](docs/programmatic-production.md) · [中断后继续](docs/windows-pipeline.md#状态与恢复) · [验收标准](docs/test.md)

</details>

## 版本与下载

[当前源码版本](packages/video-v1.7.0/VERSION) · [下载发布包](https://github.com/starfishwrx/video-editing-automation/releases) · [文档索引](docs/README.md) · [发布和找回历史源码](docs/release-process.md) · [维护指南](AGENTS.md) · [贡献约定](CONTRIBUTING.md)

上面的命令按 `main` 分支写，下载的发布包可能是较早的版本。仓库更新不会自动替换剪辑电脑上的程序。要确认那台电脑正在用哪一版，查看本机的 `ACTIVE_VIDEO_RUNTIME.json` 和实际安装文件。
