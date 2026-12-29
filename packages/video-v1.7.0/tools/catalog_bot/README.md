# 查表剪辑 Bot 入口

纸品和卫品共用独立轻量审片。只查卖点对应、大量相似动作、动作截断、同场吸水实验的三阶段连续性、画面与口播时长。按口播意思判断，几倍吸收力配吸水实验即可。没有精确包数镜头时，同款多包、整箱或堆放均可表达量感。无法数清不退稿，明确矛盾才指出。

纸品用 zhipin，卫品用 weipin。由剪辑助手查同款素材表、复看候选窗口和逐句选镜。

在安装包根目录使用 PowerShell 7。默认读取 `work/config.local.ps1`。临时需要其他配置时使用 `--config` 指定绝对路径。凭据由本机配置或环境变量提供，不写入订单、素材表或仓库。各批状态、运行包快照及锁默认保存在安装包的 `local/catalog-bot/`。同一主机的批次共用生产订单登记和资源槽位。

## 订单

订单为 JSON 数组，按真实任务和同一商品规格填写。预览单使用 preview，只有已明确授权正式交付的新单才使用 formal。历史订单不改模式，不重投。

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

## 预演和本地建稿

```powershell
$rid = '<record_id>'
uv run --locked python -m tools.catalog_bot check $batch --record $rid
uv run --locked python -m tools.catalog_bot local $batch --record $rid
uv run --locked python -m tools.catalog_bot status $batch --record $rid
```

先用 check 预演。local 生成本地草稿并自动审片，status 给出当前稿结果。FAIL 时只修问题句和关联的完整实验，保留原文、配音和其他镜头，用 local --repair 加句序号复核。UNCERTIFIED 表示未完成审片，保留现稿，排查后用原单续验。仅用户授权的 formal 单在本稿 PASS 并进入 delivery 后可显式执行 ship。preview 单不发货，历史判定与暂停状态不变。

常规审片只开启一个只读 Codex 会话，请求 gpt-6.1-terra。先按当前草稿渲染带声预览，提交顺序帧图和口播时间，不交选镜理由。按时间轴核实配音与画面覆盖，允许 0.25 秒内的自然偏差。只有关键动作在抽帧中看不清，才补看相应片段一次。服务不可用、超时、返回异常或预览无法还原效果时均不签发通过。

查看 status 返回的 issues、report、seconds 和 review_calls。审片计时包括代理预览、取帧和模型调用。等待队列、建稿及工程完整性检查另计。收到 FAIL 时，按问题中的 lines、observed、repair 定向处理。技术故障时看 qc_reason，不要重投或清空原判。

定点修改 picks 时保留其余句和音轨。

```powershell
uv run --locked python -m tools.catalog_bot local $batch --record $rid --repair 4 5
```

正式交付前核对授权、当前订单及本次草稿。发货命令为 `uv run --locked python -m tools.catalog_bot ship $batch --record $rid`，完成后读回实际分发和表格回执。历史交付记录只用于查询和防重。
