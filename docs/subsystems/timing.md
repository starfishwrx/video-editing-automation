# 句长与音画对齐

逐句清单先核对顺序与原文。`tools/edit_plan.py` 用最终配音的实测时长安排镜头。缺音频或仅有估算值时，阻断写稿。原片窗口不能越界、截断关键动作或丢失结果。

`orchestrator/selection/timing_contract.py` 提供媒体时长探测、分句及音频时长记录。纸品气口处理见[音频说明](audio-voice.md)。`test_timing_contract.py` 验证探测边界，`test_edit_plan.py` 和 `test_catalog_intake.py` 验证实际输入与成稿。
