"""Freeze a production Eval contract before an explicitly requested draft build.

The operator-owned identity file is intentionally outside the release package.
Its ``sources`` map can bind a confirmed single-SKU directory once for reuse;
``records`` supplies exact exceptions. Unknown identity is not a generation failure.
"""
from __future__ import annotations

import argparse
import json
import re
import uuid
from pathlib import Path

if __package__ in {None, ""}:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import production_eval as pe

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv"}


def resolve_identity(task: dict, mapping: dict) -> dict:
    record_id = str(task.get("record_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
        raise ValueError("RECORD_ID_UNSAFE")
    row = mapping.get("records", {}).get(record_id)
    if row is None:
        row = mapping.get("sources", {}).get(str(task.get("material_dir") or ""))
    if not isinstance(row, dict) or row.get("human_confirmed") is not True:
        raise ValueError("PRODUCT_IDENTITY_NOT_CONFIRMED")
    for key in ("product", "category", "sku", "material_dir"):
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError("PRODUCT_IDENTITY_INCOMPLETE:" + key)
    if (row["product"] != task.get("product")
            or row["material_dir"] != task.get("material_dir")):
        raise ValueError("PRODUCT_OR_SOURCE_BINDING_DRIFT")
    if row["category"] == "待确认" or row["sku"] == "待确认":
        raise ValueError("PRODUCT_IDENTITY_NOT_CONFIRMED")
    return row


def source_files(task: dict) -> list[Path]:
    if "catalog_draft" in task:
        from tools.workflow.catalog_intake import selected_inputs
        return selected_inputs(task)
    override = str(task.get("material_dir_z") or "").strip()
    root_value = override or str(task.get("material_dir") or "").strip()
    if not root_value:
        raise ValueError("MATERIAL_DIRECTORY_MISSING")
    root = Path(root_value)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("MATERIAL_DIRECTORY_MISSING")
    names = task.get("material_sources")
    if not isinstance(names, list) or not names:
        raise ValueError("EDIT_PLAN_REQUIRED")
    files = []
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("MATERIAL_SOURCE_REQUIRED")
        path = root / name
        if (path.is_symlink() or not path.resolve().is_relative_to(root.resolve())
                or not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES):
            raise ValueError("MATERIAL_SOURCE_INVALID")
        files.append(path)
    return list(dict.fromkeys(files))


def prepare(task_path: Path, runtime_root: Path, identity_path: Path,
            *, mode: str = "enforce") -> dict:
    task = pe.read(task_path)
    identity = resolve_identity(task, pe.read(identity_path))
    if task.get("category") != identity["category"] or task.get("sku") != identity["sku"]:
        raise ValueError("TASK_PRODUCT_IDENTITY_DRIFT")
    if mode not in {"observe", "enforce"}:
        raise ValueError("EVAL_MODE_INVALID")
    runtime = pe.runtime_identity(runtime_root)
    inputs = source_files(task)
    eval_root = task_path.parent / "eval"
    active = eval_root / "active_contract.json"
    if active.exists():
        contract = pe.read(active)
        pe.verify_contract(contract)
        if (contract["task_sha256"] != pe.digest(task)
                or contract["runtime"] != runtime or contract["mode"] != mode
                or len(contract["inputs"]) != len(inputs)):
            raise ValueError("ACTIVE_EVAL_CONTRACT_DRIFT")
        for frozen, source in zip(contract["inputs"], inputs):
            if frozen["path"] != str(source.absolute()) or frozen["sha256"] != pe.file_hash(source):
                raise ValueError("ACTIVE_EVAL_INPUT_DRIFT")
        return {"status": "FROZEN_REUSED", "run_id": contract["run_id"],
                "contract_hash": contract["contract_hash"]}
    run_id = str(task["record_id"]) + "-" + uuid.uuid4().hex
    contract = pe.freeze(task, run_id, inputs, runtime, mode=mode)
    pe.write_once(eval_root / run_id / "contract.json", contract)
    pe.write_once(active, contract)
    return {"status": "FROZEN", "run_id": run_id,
            "contract_hash": contract["contract_hash"], "input_count": len(inputs)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-json", required=True, type=Path)
    parser.add_argument("--runtime-root", required=True, type=Path)
    parser.add_argument("--identity-file", required=True, type=Path)
    parser.add_argument("--mode", choices=("observe", "enforce"), default="enforce")
    args = parser.parse_args()
    result = prepare(args.task_json, args.runtime_root, args.identity_file,
                     mode=args.mode)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
