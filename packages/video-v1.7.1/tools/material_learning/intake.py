"""Supply bounded observation hints to the existing one-source inspection command."""
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys

from .rank import ACTIONS, allowed
from .release import resolve
from .store import atomic, connect, scope, uid


def prepare(home, task, report, experiment=None, release_id=None):
    category, product, sku = scope(task)
    path, version = resolve(home, category, "intake", experiment, release_id)
    if not path:
        raise ValueError("NO_APPROVED_INTAKE")
    if len(task.get("material_sources", [])) != 1:
        raise ValueError("ONE_NAMED_SOURCE_REQUIRED")
    sources = allowed(task)
    with closing(connect(path, True)) as db:
        cues = sorted({r[0] for r in db.execute(
            "SELECT action FROM category_hint WHERE category=? AND products>=2", (category,)) if r[0] in ACTIONS})
    if not cues:
        raise ValueError("NO_VERIFIED_CATEGORY_HINTS")
    # Same protocol can share observations. Changes to ranking alone must not evict them.
    key = uid(category, product, sku, cues, "window-hints-v1")
    cache = home / "source-cache" / key
    spec = {"category": category, "product": product, "sku": sku, "material_sources": list(sources.values())}
    report = Path(report).resolve()
    report.mkdir(parents=True, exist_ok=False)
    atomic(report / "source.json", spec)
    atomic(report / "learning-input.json", {"release": version, "snapshot": path.stem,
           "protocol": key, "sha": next(iter(sources)), "cues": cues})
    # 旧 source_library 按内容摘要提前返回，不核对模型和观察提示。
    # 试验保留下层带协议的逐窗缓存，禁止该捷径绕开本轮观察。
    return {"JY_SOURCE_LIBRARY": "off",
            "JY_VISION_CACHE_DIR": str(cache / "vision"),
            "JY_MATERIAL_EVIDENCE_DB": str(cache / "observations.sqlite3"),
            "JY_LEARNED_OBSERVATIONS": ",".join(cues)}


def inspect(home, task, report, experiment=None, release_id=None):
    env = prepare(home, task, report, experiment, release_id)
    script = Path(__file__).resolve().parents[2] / "doubao-jianying-orchestrator" / "run.py"
    subprocess.run([sys.executable, "-X", "utf8", str(script), "analyze-shots", "--input",
                    str(report / "source.json"), "--report-dir", str(report)],
                   env={**os.environ, **env}, check=True)
