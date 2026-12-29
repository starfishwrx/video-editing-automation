"""Collect private local records without touching operational state."""
import collections
import contextlib
import datetime
import hashlib
import json
from pathlib import Path
import re
import time

from . import ingest
from .store import atomic, digest, connect, event, read, scope, uid

TOPIC = re.compile(r"剪映|选镜|剪辑|草稿|分镜|镜头|配音|口播|纸品|卫品|视频素材|jy_pipeline|video-editing", re.I)
SENSITIVE = re.compile(r"密码|口令|凭据|cookie|token|secret|api[_ -]?key|bearer|password|https?://|\\\\|[A-Za-z]:[\\/]|[\w.-]+@[\w.-]+|[0-9]{11,}", re.I)


def chat(db, path, origin, stats, tasks):
    aliases = collections.defaultdict(set)
    for task in tasks:
        match = re.match(r"[A-Za-z]{2,8}\d{6,}", str(task.get("title") or ""))
        if match:
            aliases[match.group().casefold()].add(task["record_id"])
        if str(task.get("row") or "").isdecimal():
            label = {"weipin": "卫品", "zhipin": "纸品"}.get(scope(task)[0])
            if label:
                aliases[label + str(task["row"])].add(task["record_id"])
        for k in ("record_id", "task_id"):
            value = task.get(k)
            if value and len(str(value)) >= 6:
                aliases[str(value)].add(task["record_id"])
    # 仅用户和助手最终文本，不解析工具、开发指令、思考或嵌入上下文。
    with path.open("rb") as f:
        for line in f:
            if len(line) > 500000 or b'"response_item"' not in line or b'"message"' not in line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                stats["invalid_chat_lines"] += 1
                continue
            payload = item.get("payload") or {}
            role = payload.get("role")
            if item.get("type") != "response_item" or payload.get("type") != "message":
                continue
            if role not in ("user", "assistant") or (role == "assistant" and payload.get("phase") != "final_answer"):
                continue
            text = " ".join(part.get("text", "") for part in payload.get("content", [])
                            if part.get("type") in ("input_text", "output_text"))
            if not text or text.lstrip().startswith(("# AGENTS", "<", "Message Type:", "You are ")):
                continue
            ids = set().union(*(ids for alias, ids in aliases.items()
                                if alias.casefold() in text.casefold() and
                                re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", text, re.I)))
            topical = [s.strip() for s in re.split(r"[\n。！？]", text) if 5 <= len(s.strip()) <= 300
                       and TOPIC.search(s) and not SENSITIVE.search(s) and not any(c in s for c in "{}<>")]
            if not topical:
                continue
            record = next(iter(ids)) if len(ids) == 1 else ""
            for snippet in dict.fromkeys(topical[:8]):
                if role == "assistant":
                    kind = "proposal"
                elif re.search("特批|放宽|只限|仅限|这单|这句|本单|这次", snippet):
                    kind = "local_exception_or_question"
                elif re.search("不能|不要|错了|应该|必须|不对|换成|重新|不行|改成|需要", snippet):
                    kind = "possible_correction"
                else:
                    kind = "discussion"
                t = item.get("timestamp") or ""
                when = datetime.datetime.fromisoformat(t).timestamp() if t else 0
                event(db, "chat", record, uid(path.stem, t), 0, snippet, kind,
                      {"role": role, "timestamp": t, "verified": False}, origin, when)
                stats["chat_snippets"] += 1
                stats["chat_with_record"] += bool(record)


def collect(cfg, home):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    target = home / "material_learning.sqlite3"
    if target.is_symlink() or (cfg.get("evidence") and (
            Path(cfg["evidence"]).resolve() == target.resolve() or
            (target.exists() and target.samefile(cfg["evidence"])))):
        raise ValueError("INPUT_OUTPUT_ALIAS")
    started = time.monotonic()
    stats = collections.Counter()
    tasks, scopes = [], {}
    with contextlib.closing(connect(home / "material_learning.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        before = db.total_changes
        # 相同报告可存在多个归档目录。工单数据变动时从现存工单重建去重关系。
        inputs = []
        for folder in cfg["work"]:
            if not Path(folder).is_dir():
                raise FileNotFoundError(folder)
            for f in sorted(Path(folder).glob("*/task.json")):
                for item in [f, *(p for pattern in ("*/catalog_cut_qc.json", "*/catalog_agent_qc.json", "*/draft_visual_qc.json",
                                   "*/ai_editor/plan.json") for p in sorted((f.parent / "report").glob(pattern)))]:
                    inputs.append([str(item), item.stat().st_size, item.stat().st_mtime_ns])
        if cfg.get("evidence"):
            evidence_path = Path(cfg["evidence"])
            for p in (evidence_path, Path(str(evidence_path) + "-wal")):
                if p.exists():
                    inputs.append([str(p), p.stat().st_size, p.stat().st_mtime_ns])
        generation = uid("feedback-v5", inputs, cfg)
        old = db.execute("SELECT stamp FROM checkpoints WHERE origin='@generation'").fetchone()
        if not old or old[0] != generation:
            db.execute("DELETE FROM feedback_event WHERE kind <> 'human'")
            for table in ("clip_fact", "product_source", "claim_evidence", "category_hint", "checkpoints",
                          "training_scripts", "machine_outcome"):
                db.execute("DELETE FROM " + table)
            db.execute("INSERT INTO checkpoints VALUES('@generation',?,'{}')", (generation,))
        for folder in cfg["work"]:
            for path in sorted(Path(folder).glob("*/task.json")):
                try:
                    task = read(path)
                    key = scope(task)
                    if not task.get("record_id"):
                        raise ValueError("NO_RECORD")
                except (OSError, ValueError, TypeError, AttributeError):
                    stats["unbound_task"] += 1
                    continue
                tasks.append(task)
                if task.get("script"):
                    db.execute("INSERT OR IGNORE INTO training_scripts VALUES(?)",
                               (hashlib.sha256(ingest.encode(task["script"]).encode()).hexdigest(),))
                scopes[uid(key[0], "", key[1], key[2], "", "")] = key
                stats["tasks"] += 1
                report = path.parent / "report"
                for pattern, fn in [("*/catalog_cut_qc.json", ingest.qc), ("*/catalog_agent_qc.json", ingest.qc),
                                    ("*/draft_visual_qc.json", ingest.qc),
                                    ("*/ai_editor/plan.json", ingest.plan)]:
                    for f in sorted(report.glob(pattern)):
                        ingest.changed(db, f, stats, lambda *a: fn(db, *a, task, key), uid(*key, task["record_id"]))
        for entry in cfg.get("catalogs", []):
            key = scope(entry)
            scopes[uid(key[0], "", key[1], key[2], "", "")] = key
        if cfg.get("evidence"):
            path = Path(cfg["evidence"]).resolve()
            wal = Path(str(path) + "-wal")
            extra = [sorted(scopes), wal.stat().st_mtime_ns if wal.exists() else 0]
            ingest.changed(db, path, stats, lambda *a: ingest.evidence(db, *a, scopes), extra, strict=True)
        for entry in cfg.get("catalogs", []):
            key = scope(entry)
            scopes[uid(key[0], "", key[1], key[2], "", "")] = key
            pointer = Path(entry["current"])
            info = read(pointer)
            if (info["product"].strip().casefold() != key[1] or
                    info["file"] != digest(info["catalog_id"]) + ".json"):
                raise ValueError("INVALID_CATALOG_POINTER")
            f = pointer.with_name(info["file"])
            # 指针换版后必须撤销旧目录的片段。
            for row in db.execute("SELECT origin FROM checkpoints").fetchall():
                old = Path(row[0])
                if old.parent == f.resolve().parent and old != f.resolve() and old.suffix == ".json":
                    db.execute("DELETE FROM clip_fact WHERE origin=?", (str(old),))
                    db.execute("DELETE FROM product_source WHERE origin=?", (str(old),))
                    db.execute("DELETE FROM checkpoints WHERE origin=?", (str(old),))
            ingest.changed(db, f, stats, lambda *a: ingest.catalog(db, *a, key), uid(*key), strict=True)
        task_ids = uid(sorted((str(t["record_id"]), str(t.get("task_id")), str(t.get("row")),
                               str(t.get("title"))) for t in tasks))
        for folder in cfg.get("conversations", []):
            for f in sorted(Path(folder).glob("**/rollout-*.jsonl")):
                if any(v in f.stem for v in cfg.get("exclude_sessions", [])):
                    continue
                if f.stat().st_mtime > time.time() - 120:
                    stats["active_chat_skipped"] += 1
                    continue
                stats["session_files"] += 1
                ingest.changed(db, f, stats, lambda *a: chat(db, *a, tasks), task_ids)
        if db.total_changes != before:
            db.execute("DELETE FROM claim_evidence WHERE NOT EXISTS (SELECT 1 FROM clip_fact f WHERE f.id=fact) OR NOT EXISTS (SELECT 1 FROM feedback_event e WHERE e.id=event)")
            ingest.revisions(db)
            # 相同实际切片的结论冲突时，两边都不能作为正例。
            db.execute("""UPDATE claim_evidence SET outcome='conflict' WHERE event IN (
                SELECT t.id FROM feedback_event t JOIN feedback_event other
                ON t.record=other.record AND t.idx=other.idx AND t.sentence=other.sentence
                AND t.kind='cut_qc' AND other.kind='cut_qc' AND t.verdict<>other.verdict
                AND json_extract(t.detail,'$.key')=json_extract(other.detail,'$.key')
                AND json_extract(t.detail,'$.video_sha256')=json_extract(other.detail,'$.video_sha256'))""")
            from .rank import learn
            learn(db)
        report = {"counts": dict(stats), "elapsed_s": round(time.monotonic() - started, 3),
                  "total_changes": db.total_changes - before}
        for key, query in {
                "events": "SELECT kind,count(*) FROM feedback_event GROUP BY kind",
                "revisions": "SELECT verdict,count(*) FROM feedback_event WHERE kind='revision' GROUP BY verdict",
                "qc": "SELECT verdict,count(*) FROM feedback_event WHERE kind='cut_qc' GROUP BY verdict",
                "facts": "SELECT kind,count(*) FROM clip_fact GROUP BY kind",
                "sources": "SELECT category,count(distinct sha) FROM product_source GROUP BY category",
                "hints": "SELECT category,count(*) FROM category_hint GROUP BY category",
                "feedback": "SELECT verdict,count(*) FROM feedback_event WHERE kind='chat' GROUP BY verdict",
                "links": "SELECT outcome,count(*) FROM claim_evidence GROUP BY outcome"}.items():
            report[key] = dict(db.execute(query))
        report["products"] = db.execute("SELECT count(distinct product_key) FROM product_source").fetchone()[0]
        report["distinct_qc_orders"] = db.execute("SELECT count(distinct record) FROM feedback_event WHERE kind='cut_qc'").fetchone()[0]
    atomic(home / "coverage.json", report)
    return report
