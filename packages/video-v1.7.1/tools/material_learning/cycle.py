"""Explicitly scoped private learning jobs. No queue, NAS or cloud writes."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

from .audit import summarize
from .collect import collect
from .evaluate import replay
from .rank import suggest
from .release import evaluate, freeze, resolve
from .review import feedback
from .store import atomic, connect, read, scope


def human_scores(db):
    # 重新计算前恢复机器原判，撤回或弃权后不能遗留先前的人类权重。
    db.execute("""INSERT OR IGNORE INTO machine_outcome SELECT * FROM claim_evidence""")
    db.execute("""UPDATE claim_evidence AS c SET outcome=(SELECT m.outcome FROM machine_outcome m
        WHERE m.event=c.event AND m.fact=c.fact AND m.claim=c.claim)
        WHERE c.event IN (SELECT value FROM feedback_event t,json_each(t.detail,'$.events')
                          WHERE t.kind='human')""")
    votes = {}
    for row in db.execute("SELECT * FROM feedback_event WHERE kind='human' ORDER BY recorded,rowid"):
        d = json.loads(row["detail"])
        for i, eid in enumerate(d["events"]):
            pick = row["verdict"]
            value = {"支持": 1, "不支持": -1, "都不行": -1, "都可以": 1, "看不清": 0}.get(pick)
            # 选 A 不代表 B 是错的。
            if value is None:
                value = 1 if "AB"[i] == pick else 0
            votes[eid, d["reviewer"]] = value
    for eid in {k[0] for k in votes}:
        values = {v for (e, _), v in votes.items() if e == eid}
        values.discard(0)
        if not values:
            continue
        outcome = "human_support" if values == {1} else "mismatch" if values == {-1} else "conflict"
        db.execute("UPDATE claim_evidence SET outcome=? WHERE event=?", (outcome, eid))


def run(home, cfg):
    base = Path(home)
    stats = collect(cfg, base)
    with closing(connect(base / "material_learning.sqlite3")) as db, db:
        rejected = []
        for path in sorted((base / "reviews").glob("review-*.json")):
            db.execute("SAVEPOINT review_import")
            try:
                feedback(db, base, path)
            except (KeyError, ValueError, OSError, TypeError, AttributeError) as exc:
                db.execute("ROLLBACK TO review_import")
                rejected.append({"file": path.name, "reason": type(exc).__name__})
            finally:
                db.execute("RELEASE review_import")
        human_scores(db)
        from .rank import learn
        learn(db)
    with closing(connect(base / "material_learning.sqlite3", True)) as db:
        atomic(base / "product-audit.json", summarize(db))
        result = replay(db)
    atomic(base / "replay.json", result)
    version = freeze(base)
    # 只有单独的完整对照收据能控制发布。历史回放不能签发。
    actions = []
    for file in sorted((base / "evaluations").glob("*.json")):
        actions.append(evaluate(base, read(file)))
    report = {"snapshot": version, "coverage": stats, "releases": actions,
              "review_pending": rejected, "offline_only": not actions}
    atomic(base / "last-cycle.json", report)
    return report


def recommend(home, task, *, experiment=None, release_id=None):
    try:
        key = scope(task)
        path, version = resolve(home, key[0], "ranking", experiment, release_id)
        if not path:
            return {"status": "NO_APPROVED_VERSION", "formal_delivery_authorized": False}
        with closing(connect(path, True)) as db:
            result = suggest(db, task)
        return {**result, "snapshot": path.stem, "release": version}
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        return {"status": "MANUAL_REVIEW_REQUIRED", "error": type(exc).__name__,
                "formal_delivery_authorized": False}
