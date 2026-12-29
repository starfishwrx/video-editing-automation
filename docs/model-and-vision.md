# 模型与视觉流程

适用范围：当前维护的 `packages/video-v1.7.1/`（实际版本读 `VERSION`）。实验包和历史发布包以各自代码为准；历史源码可[恢复到独立目录](release-process.md#恢复历史源码到独立目录)。

## 当前队列

按[逐句选镜清单](../packages/video-v1.7.1/doubao-jianying-orchestrator/references/edit_plan.md)运行。助手选镜，独立复核默认启动全新 Codex CLI 子进程，见[实审与回退](subsystems/visual-matching.md)。旧版千问直连仅在显式回退时担任主审。缺少原片、清单或配置时停止该单。下面的通用客户端默认值用于诊断与历史证据说明。

## 单片诊断的型号与服务

**默认型号是 GLM-5.3-Flash，API ID 为 `glm-5.3-flash`。** GLM-5.3、GLM-5.3-Flash 和 ChatGLM3 是不同型号，文档、注释和验证记录都应保留完整名称。

智谱的[官方型号文档](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash)列明 GLM-5.3-Flash 支持图像、视频、文本和文件输入。本项目目前通过图片拼图做视觉调用；它不把完整视频直接上传到模型。

- 服务商：火山方舟（Volcengine Ark）。
- 默认 base URL：`https://ark.cn-beijing.volces.com/api/plan/v3`。
- 实际请求：base URL 后拼接 `/chat/completions`。
- 图片入参：`messages[].content[]` 中的 `image_url`，其值为图片字节的 Base64 Data URL。
- 出参：模型生成文字/JSON；程序继续验证字段、时间范围、覆盖与身份，返回 JSON 本身不等于通过。

通道白名单来自 [`runtime/vision_config.py`](../packages/video-v1.7.1/doubao-jianying-orchestrator/orchestrator/runtime/vision_config.py)，服务参数来自 [`vision/vision_analyzer.py` 的 `_volc_settings` / `_qwen_settings`](../packages/video-v1.7.1/doubao-jianying-orchestrator/orchestrator/vision/vision_analyzer.py)。源码默认值可以被进程环境覆盖；生产实际型号需结合该次配置及请求/响应收据核对。

## 独立质检与单片诊断

`tools/acceptance/catalog_cut_qc.py` 复核当前订单实际落稿的画面。记录模型、原片、切片时间、判定及失败原因。对连续动作核对同一实验及动作衔接。缺证据或模型回答不可核实时，不允许自动通过。

`analyze-shots` 仅用于一条点名原片。`vision/source_review.py` 按源时间抽帧。诊断观察只供定位素材，程序不会据此生成剪辑方案。`diagnose-timeline` 检查已有草稿，不需要重新调用模型。

配置优先级和所需凭据见[包内环境说明](../packages/video-v1.7.1/ENVIRONMENT.md)。现用流程见[画面与独立质检](subsystems/visual-matching.md)。

## 纸卫独立主审

按 [ADR 0028](adr/0028-terra-review.md)，新单初审和复看均显式请求 gpt-6.1-terra（medium）。报告 requested_model 记录命令行请求值。历史工单按原运行包继续。若 WindowsApps 的执行路径不可访问，优先使用 npm 的原生可执行文件。

## 纸品和卫品的新单

纸品与卫品 Bot 共用 [查表剪辑入口](../packages/video-v1.7.1/tools/catalog_bot/README.md)。在安装包根执行 `uv run --locked python -m tools.catalog_bot --help`。先核单、锁定批次、查同款素材表，助手逐句选镜，程序分组建稿，独立 Codex 子代理逐句审片。先执行本地核验，再按授权逐单交付。分组脚本继续服务已有队列和历史工单。 见 [ADR 0029](adr/0029-catalog-bot.md)。验收覆盖跨商品拒绝、指定句返修、独立审片失败、旧单防重、历史包完整性与回填读回。
