# 纸品动作事实与帧级窗口验证

纸品复核使用已明确的原片与时间窗。`orchestrator/media/action_frames.py` 提供逐帧采样。按真实呈现时间核对动作和结果。

## 再搜索窗口与合法速度

`orchestrator/selection/paper_action_windows.py` 提供纯函数：

- `enumerate_action_windows(frame_pts_us, phases, ...)` 枚举已复核范围内的连续源帧窗口。
- `plan_action_window(..., window_start_us, window_end_us, ...)` 求解单个窗口。
- `validate_action_plan(plan, ...)` 从输入重新核验方案及其实际选帧表，不信任存储的ok或proof标记。

调用者必须明确传入源FPS、固定目标起点/句长、结果最少输出帧数，以及已确认的连续相位。目标时间没有样本专属默认值。相位字段为整数微秒的`start_us/end_us`、`kind`和`can_speed`，可附边界不确定量。关键动作与结果不允许加速；可压缩过程优先≤2倍，必要时≤3倍。不能跳源窗、裁掉保护区、慢放或定格补足。

除了精确保持原句微秒时长，求解器按渲染器相同的绝对目标帧边界分配整数输出帧，检查每段实际帧域速度、保护时间、结果帧数和跨段源帧步进。当前实现只支持CFR源与整数源／输出FPS比；其他情况明确拒绝，不猜测变帧率映射。

原句时长不一定是整帧倍数，报告同时保留微秒时间、输出帧数与量化差，不能把两种时钟当成同一精度。`require_exact_frame_duration=True`可显式拒绝无法整帧相等的目标。结果最少帧数是调用者的试验策略，不是内置的视觉合格门槛。

## 显式源帧渲染与复查

解析方案的`proof.samples`是选帧计划，不是成片证据。普通`setpts → fps`可能使用帧中心采样，最终显示的尾帧会早于名义源窗末端；不能用源窗end判断结果已经进入成片。

`tools.selection_preview.render(..., source_frame_map=spec)`新增可选模式。合同含`index`、完整`plan`、`phases`、`source_identity`、`min_result_frames`和2／3倍上限。工具重探真实源PTS，重新验证方案、逐段覆盖及存储选帧表，再提取指定源帧；这句不经过第二次`fps`重采样或尾帧克隆。其他句、字幕、音轨保持原渲染行为。

CLI可使用：

```powershell
uv run --frozen python -X utf8 -m tools.selection_preview --draft $baseline --draft-root $originalDraftRoot --overrides $overrides --source-frame-map $frameMapContract --output $newPreviewDirectory --name review
```

完成后仍要完整解码，将实际输出帧与原源帧做独立匹配，确认最后结果帧、无重复/倒退、音轨与句边界保持。重复播放版本必须明确标示重复次数，不能通过放慢或延长单句伪装适配。

## 验证边界

纸品34仅揉搓句的隔离验证使用原qcfix A、原配音、字幕和BGM。候选覆盖、模型原始观察、人工源帧校准、窗口搜索、解码像素映射与观看结论分别留证。轻微指间摩擦是否足以呈现揉搓，应按实际画面判定，不能单靠关键词或强制要求揉成球。

回归见 `test_paper_action_windows.py` 与 `test_selection_preview.py`。
