"""The task-independent interface between material observation and editing."""
from .. import ai_editor_contract

PROTOCOL = "material-observations-v1"

INSTRUCTIONS = """按编号和素材时间观察每个镜头。逐条记录能看见的主体、机位、景别、手势、动作变化及可见结果。
相似的包装或拆包画面也要说明各自可见的细节。静物、空景、动作只拍到一半都要记录；遮挡或帧间看不清的细节直接说明。
只返回 {"shots":[...]}。每项包含 shot_id、description、visual_tags（可见物体或动作）、action、object、result（看不清可填 null）、
action_segments（每项为原片秒数 start、end、action、result）、confidence（0至1）、text_tiles（有清晰文字的格子编号数组）。
段落时间使用原片时间。相邻编号属于不同镜头时各自独立观察，忽略无编号的拼图填充格。"""


def inputs(manifest):
    """Keep file discovery and cache scope, never pass copy or shot preferences."""
    if ai_editor_contract.selection_mode(manifest) != "ai_editor":
        return manifest
    fields = ("product", "product_key", "product_id", "brand", "sku", "category",
              "material_sources", "videos", "record_id")
    result = {k: manifest[k] for k in fields if k in manifest}
    if not result.get("material_sources") and not result.get("videos"):
        result["videos"] = [s["video"] for s in manifest.get("segments") or []
                            if isinstance(s, dict) and s.get("video")]
    return {**result, "material_protocol": PROTOCOL}


def enabled(manifest):
    return manifest.get("material_protocol") == PROTOCOL


def prompt(items, batch_index, batch_count, rules=()):
    mapping = "\n".join(
        f"#{i} shot_id={item['shot_id']} at {item['timestamp']:.3f}s "
        f"({item['source_start']:.3f}–{item['source_end']:.3f}s)"
        for i, item in enumerate(items, 1))
    return f"{INSTRUCTIONS}\n批次 {batch_index}/{batch_count}\n{mapping}"
