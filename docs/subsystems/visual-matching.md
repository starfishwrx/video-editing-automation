# 逐句画面与独立质检

按[剪辑清单](../../packages/video-v1.6.0/doubao-jianying-orchestrator/references/edit_plan.md)记录对应口播、已确认原片与时间窗。禁止自动扩展到商品目录或对整库逐条发起识别。

- `vision/source_review.py` 对点名原片按解码时间戳取帧。`vision/window_catalog.py` 记录动作、结果和不确定处。缓存命中不能代替成稿检查。
- `tools/acceptance/catalog_cut_qc.py` 读取实际切片，检查该句中的具体动作、部位、包装、数字或实验结果。`catalog_continuity.py` 检查连续动作。
- 观察不清或回答格式不合格时保留原始结论。修订后复核实际新切片和关联组，任何旧版 PASS 都不能直接授权新版。
- `quality/draft_visual_qc.py` 与 `ai_editor_contract.py` 仍核对历史草稿绑定的证据。旧报告不会触发生成或重新选镜。

检查 `test_catalog_cut_qc.py`、`test_catalog_dense_overlap.py`、`test_visual_qc_delivery_contract.py` 和 `test_ai_editor_qc.py`。
