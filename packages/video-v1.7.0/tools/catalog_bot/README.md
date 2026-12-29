# 查表剪辑 Bot 入口

纸品使用 `category: zhipin`，卫品使用 `category: weipin`。每单由剪辑助手查同款素材表、看候选画面、逐句指定镜头与时间窗，再交给程序配音、建稿和独立子代理质检。两种品类共用一套命令，同批可以混合。缺少匹配素材时停下该单，不进行原片库自动选镜。

在安装包根目录使用 PowerShell 7。默认读取 `work/config.local.ps1`。临时需要其他配置时使用 `--config` 指定绝对路径。凭据由本机配置或环境变量提供，不写入订单、素材表或仓库。各批状态、运行包快照及锁默认保存在安装包的 `local/catalog-bot/`。同一主机的批次共用生产订单登记和资源槽位。

## 订单

准备一个 JSON 数组，每单一项。保留订单原始脚本和配音要求，指定唯一 `record_id` 与真实 `lark_table_id`。`product`、`sku` 和 `material_dir` 用来限制素材归属，`material_dir` 为商品素材的绝对路径。仅本地预览使用 `preview`，经授权正式交付使用 `formal`。本例需替换为实际数据。

```json
[
  {
    "task_id": "example_task",
    "record_id": "example_record",
    "lark_table_id": "example_table",
    "category": "zhipin",
    "product": "商品名",
    "sku": "商品规格",
    "material_dir": "C:/video-assets/example-product",
    "title": "视频标题",
    "script": "逐句保留的原文。",
    "voice": "本单配音",
    "bgm": "",
    "delivery_mode": "preview"
  }
]
```

目录中混有不同 SKU 时，每单都要添加 `material_sources`，列出本单允许使用的原片绝对路径。同款表的商品、规格或历史订单必须能与本单对应。没有身份信息的素材表只有在指定本单原片白名单时可用。此前已开始或已交付的旧单按原工单接续，不用本入口重新初始化。

## 接单和查表

```powershell
$batch = '<批次绝对目录>'
uv run --locked python -m tools.catalog_bot init $batch --orders "$batch/orders.json"
uv run --locked python -m tools.catalog_bot bank $batch --source '<已核验的同款素材表绝对路径>'
uv run --locked python -m tools.catalog_bot status $batch
```

`init` 冻结订单和运行包。以后每次执行均核对原批次绑定，并从冻结包运行对应代码。输出中的 `skills` 和 `edit_plan` 均为同一运行包内的绝对路径。执行助手应读取本单品类对应技能和选镜说明。`bank` 输出可用的编号表路径，表项含源片、源窗口及已有动作描述。素材表可指定多个文件，每个文件是包含 `shots` 数组的 JSON。每个镜头至少含 `video`、`source_start`、`source_end`。

根据同款编号表复看原片，把每单选择结果写入 `picks/<record_id>.json`。脚本文字按原文拼接，不改字或顺序。入点、出点单位是秒，必须在素材表对应镜头窗口内。下面的编号只是格式示例。

```json
[
  {"text": "逐句保留的原文。", "shots": [{"id": "实际查表编号", "start_s": 2.2, "end_s": 4.1}]}
]
```

## 预演、建稿和交付

```powershell
$rid = '<record_id>'
uv run --locked python -m tools.catalog_bot check $batch --record $rid
uv run --locked python -m tools.catalog_bot local $batch --record $rid
uv run --locked python -m tools.catalog_bot status $batch --record $rid
```

`check` 执行真实分组入口的预演，只返回计划阶段，不建稿、不证明画面合格。`local` 先预演，再建本地稿并使用独立子代理复核实际裁片。各步骤可重复 `--record` 来选择多个已备好的订单。省略时处理该批所有订单，缺少选镜清单的订单不能直接开跑。

返修先看 `status` 指向的实际质检回执和问题句。只修改需要返修及必要联动句的 `picks`，保留其他镜头和音轨。句号为从 1 开始的整数。

```powershell
uv run --locked python -m tools.catalog_bot local $batch --record $rid --repair 4 5
```

正式订单、本地独立质检通过且进入交付阶段后，继续同一原单交付。预览单不能使用 `ship`。分发后回读实际草稿及素材引用、飞书草稿链接、任务状态和成片状态。

```powershell
uv run --locked python -m tools.catalog_bot ship $batch --record $rid
uv run --locked python -m tools.catalog_bot status $batch --record $rid
```

预演或隔离验证可通过 `--host`、`--state-dir` 和 `--config` 显式指定独立位置。正式接续必须使用初始化时同一批次目录、宿主、状态目录和配置路径，原包及原登记缺失时保留现场排查。
