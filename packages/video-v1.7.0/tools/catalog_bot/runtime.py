"""Freeze each batch to its package while consulting the host's live order registry."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

PACKAGE = Path(__file__).resolve().parents[2]
HOST = PACKAGE
STATE = HOST / "local/catalog-bot"
CONFIG = HOST / "work/config.local.ps1"
ACTIVE = "ACTIVE_VIDEO_RUNTIME.json"
ROUTES = "local/runtime-routes.json"
LEGACY = "local/grouped-bots/legacy.json"
ENTRY = "scripts/run_grouped.ps1"
REF = "doubao-jianying-orchestrator/references/edit_plan.md"
REVIEW = "tools/acceptance/lean_review.py"
RETIRED_QC = frozenset("tools/acceptance/" + name + ".py" for name in (
    "agent_cut_qc", "agent_media", "agent_runner", "catalog_continuity",
    "catalog_cut_qc", "catalog_decision_qc", "catalog_native_frames"))
PIN = "catalog-runtime.json"
ORDERS = "catalog-orders.json"
SKILLS = {"zhipin": "doubao-jianying-orchestrator/SKILL.md",
          "weipin": "weipin-video-editing/SKILL.md"}


def configure(host=None, state=None, config=None):
    global HOST, STATE, CONFIG
    HOST = Path(host or PACKAGE).resolve()
    STATE = Path(state or HOST / "local/catalog-bot").resolve()
    CONFIG = Path(config or HOST / "work/config.local.ps1").resolve()


def check(condition, why):
    if not condition:
        raise ValueError(why)


def read(file):
    return json.loads(Path(file).read_text(encoding="utf-8-sig"))


def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, data, *, replace=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False, suffix=".part") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
    temp = Path(stream.name)
    try:
        if replace:
            temp.replace(path)
        elif os.name == "nt":
            temp.rename(path)
        else:
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def clean_env():
    blocked = {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_PROJECT", "PYTHONPATH", "PYTHONHOME",
               "JY_SKIP_SHIP", "JY_CONFIG_SOURCE", "JY_CATALOG_QC_REVIEWER", "JY_PIPE_ROOT",
               "JY_ORCHESTRATOR_ROOT", "JY_EVAL_RUNTIME_ROOT", "JY_FIRST_PASS_RECORD",
               "JY_DISPATCH_DELIVERY_RUN", "JY_GROUP_DEFER", "JY_CONCURRENCY_POLICY_FILE"}
    return {k: v for k, v in os.environ.items() if k.upper() not in blocked}


def configured_headless():
    """Read only the backend selection, keeping credentials inside the child process."""
    check(CONFIG.is_file(), "PIPELINE_CONFIG_NOT_FOUND")
    script = ("$ErrorActionPreference='Stop'; . $env:CATALOG_BOT_CONFIG; "
              "[Console]::Out.WriteLine('__CATALOG_BACKEND__' + "
              "(@{root=$env:JIANYING_HEADLESS_ROOT}|ConvertTo-Json -Compress))")
    env = dict(clean_env(), CATALOG_BOT_CONFIG=str(CONFIG))
    process = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace")
    check(process.returncode == 0, "PIPELINE_CONFIG_LOAD_FAILED")
    lines = [line.removeprefix("__CATALOG_BACKEND__") for line in process.stdout.splitlines()
             if line.startswith("__CATALOG_BACKEND__")]
    check(len(lines) == 1, "PIPELINE_CONFIG_READ_FAILED")
    return str(json.loads(lines[0]).get("root") or "")


def package_identity(root):
    from tools.acceptance import evaluation
    headless = configured_headless()
    before = os.environ.get("JIANYING_HEADLESS_ROOT")
    try:
        if headless:
            os.environ["JIANYING_HEADLESS_ROOT"] = headless
        else:
            os.environ.pop("JIANYING_HEADLESS_ROOT", None)
        return evaluation.runtime_identity(root)["package_sha256"]
    finally:
        if before is None:
            os.environ.pop("JIANYING_HEADLESS_ROOT", None)
        else:
            os.environ["JIANYING_HEADLESS_ROOT"] = before


def verify(root, key=None):
    manifest = read(root / "release-manifest.json")
    files = [row["path"] for row in manifest["files"]]
    required = {ENTRY, REF, "uv.lock", "tools/workflow/grouped.py",
                "tools/workflow/runtime_routes.py", "tools/catalog_bot/__main__.py",
                "tools/catalog_bot/__init__.py", "tools/catalog_bot/runtime.py", "tools/catalog_bot/catalog.py",
                "tools/catalog_bot/report.py",
                "tools/catalog_bot/config.ps1", *SKILLS.values()}
    check(len(set(files)) == len(files) == manifest["file_count"] and required <= set(files),
          "INCOMPLETE_RELEASE_REBUILD_MANIFEST")
    actual = package_identity(root)
    check(key is None or actual == key, "PACKAGE_DRIFT")
    return files, actual


def safe_runtime(root):
    """A legacy snapshot may be inspected, but its executable code is retired."""
    files = {row["path"] for row in read(root / "release-manifest.json")["files"]}
    needed = {REVIEW, "tools/acceptance/review_media.py", "tools/acceptance/review_agent.py"}
    return (needed <= files and all((root / name).is_file() for name in needed)
            and not (RETIRED_QC & files)
            and all(not (root / name).exists() for name in RETIRED_QC))


def routes(root, *, create=False):
    check(not (root / ".runtime-switch").exists(), "HOST_SWITCHING")
    active, path = root / ACTIVE, root / ROUTES
    check(not active.exists() or active.is_file(), "HOST_ROUTE_DRIFT")
    info = read(active) if active.is_file() else None
    if info is not None:
        check(isinstance(info, dict) and info.get("active_verified") and info.get("activation_state") == "ACTIVE"
              and path.is_file() and sha(path) == info.get("runtime_routes_sha256"), "HOST_ROUTE_DRIFT")
    if path.is_file():
        cfg = read(path)
        check(cfg.get("schema") == 1 and isinstance(cfg.get("orders"), dict)
              and isinstance(cfg.get("packages"), dict), "HOST_ROUTE_INVALID")
        registry = Path(cfg["registry"])
        check(registry.is_absolute() and registry.is_dir(), "HOST_REGISTRY_MISSING")
    else:
        check(info is None, "HOST_ROUTE_DRIFT")
        registry = HOST / "work/group_records"
        if create:
            registry.mkdir(parents=True, exist_ok=True)
        cfg = {"schema": 1, "orders": {}, "packages": {}, "registry": str(registry)}
    return info, cfg


def keypath(key):
    check(bool(re.fullmatch(r"[a-f0-9]{64}", key)), "BAD_PACKAGE_KEY")
    return STATE / "packages" / key


def snapshot():
    files, key = verify(HOST)
    check(safe_runtime(HOST), "OLD_RUNTIME_DISABLED")
    info, host_routes = routes(HOST, create=True)
    if info:
        check(info.get("runtime_package_sha256") == key, "ACTIVE_PACKAGE_DRIFT")
    root = keypath(key)
    with lock(STATE / "install.lock"):
        if not root.exists():
            root.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root.parent) as temp:
                target = Path(temp) / "package"
                for name in [*files, "release-manifest.json"]:
                    dest = target / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(HOST / name, dest)
                for name in (ACTIVE, ROUTES, LEGACY):
                    if (HOST / name).is_file():
                        dest = target / name
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(HOST / name, dest)
                if not (target / ROUTES).exists():
                    save(target / ROUTES, host_routes)
                verify(target, key)
                check(routes(HOST)[0] == info, "HOST_CHANGED_DURING_COPY")
                target.rename(root)
        verify(root, key)
        check(Path(routes(root)[1]["registry"]).resolve() ==
              Path(host_routes["registry"]).resolve(), "REGISTRY_DRIFT")
        check(routes(HOST)[0] == info, "HOST_CHANGED_DURING_COPY")
        subprocess.run(["uv", "sync", "--locked"], cwd=root, check=True, env=clean_env())
    return root


def signature(root):
    return {name: sha(root / name) if (root / name).is_file() else None
            for name in (ACTIVE, ROUTES, LEGACY, "release-manifest.json")}


def batch_ref(batch):
    return STATE / "pins" / (digest(os.path.normcase(str(batch.resolve()))) + ".json")


def pin(batch, orders, root):
    batch = batch.resolve()
    check(not (batch / PIN).exists() and all(not (batch / name).exists() for name in
          ("work", "drafts", ORDERS, "weipin-runtime.json", "weipin-orders.json")),
          "USE_ORIGINAL_BATCH")
    data = dict(batch=str(batch), host=str(HOST), config=str(CONFIG), package=root.name,
                reviewer="lean_review", orders=digest(orders), files=signature(root))
    with lock(STATE / "pins.lock"):
        ref = batch_ref(batch)
        check(not ref.exists(), "BATCH_ALREADY_PINNED")
        save(batch / ORDERS, orders)
        save(ref, data)
        save(batch / PIN, data)
    return root


def load(batch):
    batch = batch.resolve()
    data = read(batch / PIN)
    check(data == read(batch_ref(batch)) and data["batch"] == str(batch)
          and data["host"] == str(HOST) and data["config"] == str(CONFIG)
          and data["reviewer"] in {"agent", "removed", "lean_review"}, "BATCH_PIN_CHANGED")
    orders = read(batch / ORDERS)
    check(digest(orders) == data["orders"], "ORDERS_CHANGED")
    root = keypath(data["package"])
    check(signature(root) == data["files"], "PINNED_FILES_CHANGED")
    verify(root, data["package"])
    routes(root)
    return root, orders


def admit(root, batch, tasks):
    _, live = routes(HOST)
    _, frozen = routes(root)
    check(Path(live["registry"]).resolve() == Path(frozen["registry"]).resolve(), "REGISTRY_DRIFT")
    for task in tasks:
        rid = task["record_id"].casefold()
        key = hashlib.sha256(json.dumps([task["lark_table_id"], rid], ensure_ascii=False).encode()).hexdigest()
        task_key = hashlib.sha256(json.dumps([task["task_id"]], ensure_ascii=False).encode()).hexdigest()
        for base in (HOST, root):
            history = base / LEGACY
            prior = read(history).get(key) if history.is_file() else None
            if prior:
                check(Path(prior["work"]).resolve() == (batch / "work").resolve() and
                      Path(prior["draft_root"]).resolve() == (batch / "drafts").resolve() and
                      prior["task_digest"] == task_key, "LEGACY_ORDER_USE_ORIGINAL_RUN:" + rid)
        for cfg in (live, frozen):
            order = cfg["orders"].get(key)
            if order:
                check(order["state"] == "open" and
                      Path(order["work"]).resolve() == (batch / "work").resolve() and
                      Path(order["draft_root"]).resolve() == (batch / "drafts").resolve() and
                      order["category"] == task["category"] and order["task_id"] == task["task_id"]
                      and not order["paused"] and set(order["pins"].values()) <= {root.name}
                      and order.get("revision_runtime", root.name) == root.name,
                      "REGISTERED_ORDER_USE_ORIGINAL_RUN:" + rid)
        owner = Path(live["registry"]) / (key + ".json")
        if owner.exists():
            current = read(owner)
            check(Path(current["work"]).resolve() == (batch / "work").resolve() and
                  Path(current["draft_root"]).resolve() == (batch / "drafts").resolve() and
                  current["task_id"] == task["task_id"] and current["category"] == task["category"],
                  "ORDER_ALREADY_BOUND:" + rid)


def dispatch(root, batch, queue, tasks, stage, dry):
    check(stage in {"local", "ship"}, "UNSUPPORTED_STAGE")
    delivery_guard(tasks, stage)
    check(safe_runtime(root), "OLD_RUNTIME_DISABLED")
    admit(root, batch, tasks)
    cmd = ["uv", "run", "--locked", "--no-sync", "pwsh", "-NoProfile", "-NonInteractive",
           "-File", ENTRY, "-ConfigPath", str(root / "tools/catalog_bot/config.ps1"),
           "-QueuePath", str(queue), "-WorkRoot", str(batch / "work"),
           "-DraftRoot", str(batch / "drafts")]
    if dry:
        cmd.append("-DryRun")
    env = dict(clean_env(), CATALOG_BOT_HOST=str(HOST), CATALOG_BOT_CONFIG=str(CONFIG),
               CATALOG_BOT_STAGE=stage, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(cmd, cwd=root, env=env, stdout=subprocess.PIPE, encoding="utf-8")
    try:
        report = json.loads(result.stdout.lstrip("\ufeff"))
    except ValueError:
        raise ValueError("GROUPED_NO_RECEIPT:" + str(result.returncode)) from None
    save(batch / "catalog-runs" / (report["run_id"] + ".json"), report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    check(result.returncode == 0 and report["engine"] == "grouped" and report["dry_run"] == dry
          and report["status"] == "OK" and [x["record_id"] for x in report["tasks"]] ==
          [t["record_id"] for t in tasks], "GROUPED_REVIEW_RECEIPT")
    if dry:
        check(all(t["status"] == "PLANNED" and t.get("stage") in {"build", "qc", "delivery"}
                  for t in report["tasks"]), "NOT_PLANNED_CHECK_ORIGINAL_ORDER")
    else:
        check(all(t.get("status") == "DISPATCHED" for t in report["tasks"]), "CHECK_DISPATCH_STATUS")
        if stage == "ship":
            check(all(t.get("formal_deliveries") == 1 for t in report["tasks"]), "CHECK_FORMAL_RECEIPTS")
    return report


def delivery_guard(tasks, action, report=None):
    if action == "ship":
        check(all(task["delivery_mode"] == "formal" for task in tasks), "PREVIEW_CANNOT_SHIP")
        if report is not None:
            check(all(row.get("stage") == "delivery" for row in report["tasks"]), "LOCAL_PASS_REQUIRED")
