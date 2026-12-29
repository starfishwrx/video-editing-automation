"""Host-owned version pins. Never accept a package or a release selection from a queue."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import contextlib
import zipfile
import shutil

from tools.acceptance import evaluation
from tools.workflow import ledger


def configuration(package):
    path = package / "local/runtime-routes.json"
    active = package / "ACTIVE_VIDEO_RUNTIME.json"
    if not path.is_file():
        if active.exists():
            raise ValueError("RUNTIME_ROUTING_REQUIRED")
        return None
    cfg = ledger._read(path)
    if (cfg.get("schema") != 1 or not isinstance(cfg.get("orders"), dict)
            or not isinstance(cfg.get("packages"), dict) or not Path(cfg["registry"]).is_absolute()
            or not Path(cfg["registry"]).is_dir()):
        raise ValueError("RUNTIME_ROUTING_INVALID")
    if active.exists():
        receipt = ledger._read(active)
        if (receipt.get("activation_state") != "ACTIVE" or not receipt.get("active_verified")
                or receipt.get("runtime_routes_sha256") != evaluation.file_hash(path)):
            raise ValueError("RUNTIME_ROUTING_CHANGED")
    return cfg


def registry(package, default):
    cfg = configuration(package)
    return Path(cfg["registry"]).resolve(strict=True) if cfg else default


@contextlib.contextmanager
def _mount(item):
    """A cold package is usable only for its pinned order and only for this call."""
    if "archive" not in item:
        yield Path(item["root"])
        return
    archive = Path(item["archive"])
    if (not archive.is_absolute() or not archive.is_file() or archive.is_symlink()
            or evaluation.file_hash(archive) != item.get("archive_sha256")):
        raise ValueError("BOUND_ARCHIVE_DRIFT")
    with tempfile.TemporaryDirectory(prefix="pinned-") as temp:
        root = Path(temp)
        with zipfile.ZipFile(archive) as z:
            for part in z.infolist():
                path = Path(part.filename)
                if (not path.parts or path.is_absolute() or ".." in path.parts or ":" in part.filename
                        or "\\" in part.filename or path.as_posix() != part.filename or part.is_dir()
                        or not (root / path).resolve().is_relative_to(root.resolve())):
                    raise ValueError("BOUND_ARCHIVE_UNSAFE")
                (root / path).parent.mkdir(exist_ok=True, parents=True)
                with z.open(part) as data, (root / path).open("xb") as target:
                    shutil.copyfileobj(data, target)
        if evaluation.file_hash(archive) != item.get("archive_sha256"):
            raise ValueError("BOUND_ARCHIVE_DRIFT")
        # Official releases include one versioned directory. Host backups are flat.
        children = list(root.iterdir())
        if (len(children) == 1 and children[0].is_dir()
                and re.fullmatch(r"video-v\d+\.\d+\.\d+", children[0].name)):
            root = children[0]
        yield root


def _package(cfg, key):
    item = cfg["packages"].get(key)
    if not item or not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("BOUND_RUNTIME_UNAVAILABLE")
    with _mount(item) as root:
        target, runtime, entry = _inspect(root, item["engine"], key)
        return (Path(item["archive"]) if "archive" in item else target), runtime, entry


def _inspect(root, engine, key):
    if not root.is_absolute() or not root.is_dir() or (root / ".runtime-switch").exists():
        raise ValueError("BOUND_RUNTIME_UNAVAILABLE")
    root = root.resolve(strict=True)
    runtime = evaluation.runtime_identity(root)
    if runtime["package_sha256"] != key:
        raise ValueError("BOUND_RUNTIME_DRIFT")
    entries = {"grouped": ("scripts/run_grouped.ps1", "tools/workflow/grouped.py"),
               "scheduled": ("scripts/run_pipeline.ps1", "tools/workflow/scheduled.py")}
    entry, module = entries[engine]
    files = {r["path"] for r in ledger._read(root / "release-manifest.json")["files"]}
    if not {entry, module, "uv.lock", "pyproject.toml"} <= files:
        raise ValueError("BOUND_ENTRY_UNVERIFIED")
    return root, runtime, entry


def guard_direct(package, task):
    cfg = configuration(package)
    if cfg:
        from tools.workflow.grouped import digest, table
        if digest(table(task), task["record_id"].casefold()) in cfg["orders"]:
            raise ValueError("BOUND_ORDER_USE_GROUPED_ENTRY")


def resolve(package, task, work, root, identity):
    cfg = configuration(package)
    if cfg is None:
        return None
    rid = task["record_id"]
    folder = root / rid
    contract_path = folder / "eval/active_contract.json"
    order = cfg["orders"].get(identity)
    if order is None:
        # A missing pin must never convert a retained pre-upgrade order into a new job.
        for prior in cfg["orders"].values():
            if (prior["record_id"].casefold() == rid.casefold()
                    and (Path(prior["work"]).resolve() == work
                         or Path(prior["draft_root"]).resolve() == Path(os.environ["JY_DRAFT_ROOT"]).resolve())):
                raise ValueError("BOUND_ORDER_LOCATION_CONFLICT")
        for base in {work, root}:
            path = base / rid / "eval/active_contract.json"
            if path.exists():
                frozen = ledger._read(path)
                evaluation.verify_contract(frozen)
                if frozen["runtime"] != evaluation.runtime_identity(package):
                    raise ValueError("UNREGISTERED_FROZEN_RUNTIME")
            elif (base / rid / "done.json").exists() and not (base / rid / "catalog_candidate.json").exists():
                raise ValueError("UNREGISTERED_RETAINED_ORDER")
        return None
    if (order["record_id"] != rid or order["task_id"] != (task.get("task_id") or rid)
            or order["category"] != task.get("category")
            or Path(order["work"]).resolve() != work
            or Path(order["draft_root"]).resolve() != Path(os.environ["JY_DRAFT_ROOT"]).resolve()):
        raise ValueError("BOUND_ORDER_IDENTITY_CHANGED")
    if order["state"] in {"archived", "hold"}:
        return {"skip": "ARCHIVED_DELIVERY" if order["state"] == "archived" else "BOUND_ORDER_ON_HOLD"}
    if order["state"] != "open":
        raise ValueError("BOUND_STATE_UNKNOWN")
    relative = root.relative_to(work).as_posix()
    key = order["pins"].get(relative)
    if relative in order["paused"]:
        return {"skip": "BOUND_REVISION_PAUSED"}
    if key is None:
        # Only a brand new explicit revision may inherit the owner's latest package.
        if root == work or "catalog_draft" not in task or (folder.exists() and not contract_path.is_file()):
            raise ValueError("BOUND_REVISION_UNKNOWN")
        key = order["revision_runtime"]
    elif not contract_path.is_file():
        raise ValueError("BOUND_CONTRACT_MISSING")
    target, runtime, entry = _package(cfg, key)
    if target == package.resolve():
        raise ValueError("BOUND_RUNTIME_RECURSION")
    if contract_path.exists():
        frozen = ledger._read(contract_path)
        evaluation.verify_contract(frozen)
        saved = ledger._read(folder / "task.json")
        if (frozen["runtime"] != runtime or frozen["task_id"] != order["task_id"]
                or saved.get("record_id") != rid or evaluation.digest(saved) != frozen["task_sha256"]):
            raise ValueError("BOUND_CONTRACT_MISMATCH")
        done = ledger._read(folder / "done.json")
        if done.get("run_id") != frozen["run_id"] or done.get("record_id") != rid:
            raise ValueError("BOUND_RECEIPT_MISMATCH")
        if done.get("eval_receipt"):
            # The historical worker adds the location after signing the JSON
            # payload. Its original consumer still rechecks all media before delivery.
            receipt = dict(done["eval_receipt"])
            receipt.pop("receipt_path", None)
            checksum = receipt.pop("receipt_sha256", None)
            if (checksum != evaluation.digest(receipt)
                    or any(receipt.get(k) != frozen[k] for k in ("contract_hash", "run_id", "task_id", "runtime"))):
                raise ValueError("BOUND_EVALUATION_MISMATCH")
        if done.get("status") == "OK" or done.get("terminal_state") == "DELIVERED":
            return {"skip": "ARCHIVED_DELIVERY"}
    if entry.endswith("run_pipeline.ps1"):
        if (not contract_path.exists() or not done.get("drafts")
                or done.get("resume_stage") not in {"qc", "delivery"}):
            raise ValueError("LEGACY_RESUME_ONLY")
        # The legacy scheduler expands meeting inputs after the queue ledger
        # binds the business request. Never reconstruct its original request.
        state = root / "pipeline_state.json"
        rows = ledger._read(state)["records"] if state.is_file() else {}
        keys = [v["input_key"] for k, v in rows.items() if k.casefold() == rid.casefold()]
        if keys != [ledger._input_key(task)]:
            raise ValueError("LEGACY_RESTART_INPUT_CHANGED")
    route = dict(root=target, entry=entry, runtime=key)
    if "archive" in cfg["packages"][key]:
        route["cold"] = cfg["packages"][key]
    return route


def run(route, task, work):
    """Invoke exactly one pinned record, synchronously under the outer owner's locks."""
    if "cold" in route:
        with _mount(route["cold"]) as root:
            target, _, entry = _inspect(root, route["cold"]["engine"], route["runtime"])
            return _invoke(dict(route, root=target, entry=entry), task, work)
    return _invoke(route, task, work)


def _invoke(route, task, work):
    root = route["root"]
    env = os.environ.copy()
    for name in ("JY_CATALOG_QC_REVIEWER", "JY_DISPATCH_DELIVERY_RUN", "JY_GROUP_DEFER",
                 "JY_CONCURRENCY_POLICY_FILE", "JY_EVIDENCE_BATCH_ID", "JY_FIRST_PASS_RECORD",
                 "JY_FIRST_PASS_COHORT", "JY_SHARED_ANALYSIS_FILE"):
        env.pop(name, None)
    env.update(PYTHONPATH=str(root), JY_SKILL_ROOT=str(root / "jianying-editor"),
               JY_PIPE_ROOT=str(root), JY_EVAL_RUNTIME_ROOT=str(root),
               JY_ORCHESTRATOR_ROOT=str(root / "doubao-jianying-orchestrator"),
               PYTHONDONTWRITEBYTECODE="1", UV_PROJECT_ENVIRONMENT=sys.prefix)
    with tempfile.TemporaryDirectory(prefix="bound-queue-") as tmp:
        queue = Path(tmp) / "queue.json"
        ledger._write(queue, {"tasks": [task]})
        config = Path(tmp) / "inherited.ps1"
        config.write_text("# Already loaded by the outer launcher.\n", encoding="utf-8")
        cmd = ["uv", "run", "--locked", "--no-sync", "--", "pwsh", "-NoProfile",
               "-NonInteractive", "-File", str(root / route["entry"]), "-ConfigPath", str(config),
               "-PythonPath", sys.executable, "-WorkRoot", str(work), "-DraftRoot", env["JY_DRAFT_ROOT"],
               "-QueuePath", str(queue), "-RecordId", task["record_id"]]
        proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True)
    try:
        summary = json.loads(proc.stdout.decode("utf-8-sig"))
        row, = summary["tasks"]
        if (row["record_id"] != task["record_id"] or summary.get("dry_run") is not False
                or Path(summary["work_root"]).resolve() != work or proc.returncode != 0
                or summary["status"] != "OK"):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("BOUND_RUN_INCOMPLETE_CHECK_ORIGINAL_RECEIPT") from None
    return row
