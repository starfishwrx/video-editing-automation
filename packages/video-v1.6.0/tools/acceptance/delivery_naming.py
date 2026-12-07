from __future__ import annotations

import importlib.util
from pathlib import Path, PureWindowsPath
import re

from tools.queueing.contracts import task_product_fields

_RULEPACK = Path(__file__).resolve().parents[2] / "doubao-jianying-orchestrator/orchestrator/rulepack.py"
_SPEC = importlib.util.spec_from_file_location("_delivery_rulepack", _RULEPACK)
_RULES = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RULES)


def paper_delivery_path(task: dict, index: int) -> Path | None:
    fields = task_product_fields(task)
    manifest = task.get("manifest") or {}
    category_inputs = {**manifest, **fields}
    category_inputs["full_script"] = task.get("script") or task.get("full_script") or manifest.get("full_script")
    if _RULES.detect_category(category_inputs)[0] != _RULES.CATEGORY_ZHIPIN:
        return None
    product = fields.get("product") or fields.get("product_name")
    if not product:
        raise ValueError("PAPER_DELIVERY_PRODUCT_REQUIRED")
    record_id = str(task.get("record_id") or "")
    revision = task.get("paper_delivery_revision", 1)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
        raise ValueError("PAPER_DELIVERY_RECORD_ID_INVALID")
    if type(revision) is not int or revision < 1:
        raise ValueError("PAPER_DELIVERY_REVISION_INVALID")
    product = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", product).rstrip(" .")
    if not product:
        raise ValueError("PAPER_DELIVERY_PRODUCT_INVALID")
    name = f"{product}AI智能剪辑Rev{revision + index - 1}"
    return Path(record_id, "_" + name if PureWindowsPath(name).is_reserved() else name)


def receipt_reference_root(task: dict, index: int, receipt: dict) -> Path:
    target = Path(receipt["nas_target"])
    if "delivery_path" not in receipt:
        return target.parent.parent / receipt["draft_name"]
    expected = paper_delivery_path(task, index)
    if (expected is None or receipt["delivery_path"] != expected.as_posix()
            or Path(target.parent.name, target.name) != expected
            or target.parent.parent.name != "分发草稿"):
        raise ValueError("PAPER_DELIVERY_PATH_MISMATCH")
    return target.parents[2] / expected
