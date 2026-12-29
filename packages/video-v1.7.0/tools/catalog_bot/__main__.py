"""Run product-specific, assistant-authored editing plans through grouped production."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys

from . import catalog
from . import runtime as rt
from .report import describe


def _output(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "status", "bank", "check", "local", "ship"])
    parser.add_argument("batch", type=Path)
    parser.add_argument("--orders", type=Path, help="order array for a new batch")
    parser.add_argument("--source", nargs="+", type=Path, help="verified product catalog tables")
    parser.add_argument("--record", action="append", help="select an order, repeat for several")
    parser.add_argument("--repair", type=int, nargs="+", default=[], help="one-based sentences to repair")
    parser.add_argument("--host", type=Path, help="installed package root; defaults to this package")
    parser.add_argument("--state-dir", type=Path, help="private pin/snapshot directory")
    parser.add_argument("--config", type=Path, help="local PowerShell config; defaults to host/work/config.local.ps1")
    parser.add_argument("--_frozen", action="store_true", help=argparse.SUPPRESS)
    return parser


def _frozen_call(args, root):
    rt.check(rt.safe_runtime(root), "OLD_RUNTIME_DISABLED")
    command = ["uv", "run", "--locked", "--no-sync", "python", "-m", "tools.catalog_bot",
               args.action, str(args.batch.resolve()), "--host", str(rt.HOST),
               "--state-dir", str(rt.STATE), "--config", str(rt.CONFIG), "--_frozen"]
    if args.orders:
        command.extend(["--orders", str(args.orders.resolve())])
    if args.source:
        command.extend(["--source", *(str(path.resolve()) for path in args.source)])
    for record in args.record or []:
        command.extend(["--record", record])
    if args.repair:
        command.extend(["--repair", *(str(index) for index in args.repair)])
    env = dict(rt.clean_env(), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(command, cwd=root, env=env).returncode


def _operate(args, root, batch, tasks, stage):
    rt.delivery_guard(tasks, stage)
    queue = catalog.prepare(batch, tasks, args.repair, args.action != "check")
    path = batch / "queues" / (rt.digest(queue) + ".json")
    if not path.exists():
        rt.save(path, queue)
    rt.check(rt.read(path) == queue, "QUEUE_DRIFT")
    dry = rt.dispatch(root, batch, path, queue, stage, True)
    rt.delivery_guard(tasks, args.action, dry)
    if args.action == "check":
        return
    if stage == "ship":
        for task in queue:
            status = describe(batch, task["record_id"], root.name)
            rt.check(status.get("qc") == "PASS" and status.get("resume_stage") == "delivery"
                     and not status.get("issues"), "LOCAL_PASS_REQUIRED:" + task["record_id"])
    rt.load(batch)
    for task in queue:
        rt.save(batch / "submitted" / (task["record_id"] + ".json"), task, replace=True)
    rt.check(rt.read(path) == queue, "QUEUE_DRIFT")
    if stage == "local":
        (batch / "drafts").mkdir(exist_ok=True)
    try:
        rt.dispatch(root, batch, path, queue, stage, False)
    finally:
        for task in queue:
            _output(describe(batch, task["record_id"], root.name))


def main(argv=None):
    args = _parser().parse_args(argv)
    rt.configure(args.host, args.state_dir, args.config)
    batch = args.batch.resolve()
    rt.check(not args.repair or args.action == "local", "REPAIR_REQUIRES_LOCAL")
    rt.check(args.action == "init" or args.orders is None, "ORDERS_ONLY_WITH_INIT")
    rt.check(args.action == "bank" or args.source is None, "SOURCE_ONLY_WITH_BANK")
    rt.delivery_guard([], args.action)
    if args.action == "init":
        rt.check(not args._frozen and args.orders and not args.record, "INIT_REQUIRES_ALL_ORDERS")
        orders = catalog.validate(rt.read(args.orders))
        root = rt.snapshot()
        rt.admit(root, batch, orders)
        rt.pin(batch, orders, root)
        (batch / "picks").mkdir(exist_ok=True)
    else:
        root, orders = rt.load(batch)
        if args._frozen:
            rt.check(root.resolve() == rt.PACKAGE.resolve(), "FROZEN_ENTRY_CHANGED")
            rt.check(rt.safe_runtime(root), "OLD_RUNTIME_DISABLED")
        if args.action in {"check", "local", "ship"} and not args._frozen:
            if rt.safe_runtime(root):
                if root.resolve() != rt.PACKAGE.resolve():
                    return _frozen_call(args, root)
            else:
                rt.check(args.action == "check", "OLD_RUNTIME_DISABLED")
    tasks = [task for task in orders if not args.record or task["record_id"] in args.record]
    rt.check(bool(tasks) and (not args.record or len(tasks) == len(args.record)), "UNKNOWN_RECORD")
    _output({"package": root.name, "skills": {category: str(root / rt.SKILLS[category])
             for category in sorted({task["category"] for task in tasks})},
             "edit_plan": str(root / rt.REF), "qc": "lean_review" if rt.safe_runtime(root) else "OLD_RUNTIME_DISABLED",
             "records": [task["record_id"] for task in tasks]})
    if args.action == "status":
        for task in tasks:
            _output(describe(batch, task["record_id"], root.name))
        return 0
    if args.action == "init":
        return 0
    if args.action == "bank":
        rt.check(args.source, "NO_TABLE")
        _output(catalog.bank(batch, tasks, args.source))
        return 0
    if args.action == "check" and not rt.safe_runtime(root):
        queue = catalog.prepare(batch, tasks, [], False)
        _output({"status": "PLAN_CHECKED", "engine": "plan-only", "qc": "lean_review" if rt.safe_runtime(root) else "OLD_RUNTIME_DISABLED",
                 "records": [task["record_id"] for task in queue]})
        return 0
    rt.check(not args.repair or len(tasks) == 1, "REPAIR_ONE_ORDER_AT_A_TIME")
    if args.repair:
        rt.check((batch / "submitted" / (tasks[0]["record_id"] + ".json")).is_file(),
                 "REPAIR_REQUIRES_PREVIOUS_PLAN")
    rt.delivery_guard(tasks, args.action)
    stage = "ship" if args.action == "ship" else "local"
    with ExitStack() as stack:
        for task in sorted(tasks, key=lambda row: row["record_id"]):
            stack.enter_context(rt.lock(batch / "locks" / (task["record_id"] + ".lock")))
        _operate(args, root, batch, tasks, stage)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
