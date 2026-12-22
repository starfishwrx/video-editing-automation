# 命令行工具

从活包根运行 `uv run --locked python doubao-jianying-orchestrator/run.py --help`。参数以 `orchestrator/application/cli.py` 为准。

- `env` 检查生产环境。`--profile base` 只核对基础工具，`setup-ffmpeg` 准备媒体工具。
- 音色表、推荐、试听及配乐推荐命令用于核对订单中的声音选择。
- `analyze-shots --input <文件> --report-dir <目录>` 只接受一条点名原片。`--no-vision` 跳过模型。见[离线示例](../quickstart.md)。
- `diagnose-timeline --draft <目录>` 检查已有草稿。加密稿迁移需要明确原稿和新名称，保留原稿。

建稿统一走 [Windows 队列](../windows-pipeline.md)。缺选镜信息时不得进入模型选镜、自动扫描或从旧报告重新生成。
