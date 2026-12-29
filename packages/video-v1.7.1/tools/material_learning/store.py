"""Stable identities and the local learning ledger. No writes to production stores."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def uid(*parts):
    return hashlib.sha256(encode(parts).encode()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def scope(task):
    cat = str(task.get("category") or "").strip()
    cat = {"卫品": "weipin", "纸品": "zhipin"}.get(cat, cat)
    product, sku = [str(task.get(k) or "").strip().casefold() for k in ("product", "sku")]
    if cat not in ("weipin", "zhipin", "general") or not product or not sku:
        raise ValueError("UNKNOWN_PRODUCT")
    return cat, product, sku


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("INVALID_SOURCE")
    return value


def connect(path, readonly=False):
    db = sqlite3.connect(Path(path).resolve().as_uri() + ("?mode=ro" if readonly else ""), uri=True)
    db.row_factory = sqlite3.Row
    if readonly:
        db.execute("pragma query_only=on")
        return db
    db.executescript("""
    CREATE TABLE IF NOT EXISTS product_source(
      product_key TEXT, category TEXT, product TEXT, sku TEXT, sha TEXT, path TEXT,
      origin TEXT, PRIMARY KEY(product_key,sha,path,origin));
    CREATE TABLE IF NOT EXISTS clip_fact(
      id TEXT PRIMARY KEY, product_key TEXT, sha TEXT, start_us INTEGER, end_us INTEGER,
      kind TEXT, description TEXT, experiment TEXT, protocol TEXT, origin TEXT,
      CHECK(start_us>=0 AND end_us>start_us));
    CREATE INDEX IF NOT EXISTS by_window ON clip_fact(product_key,sha,start_us,end_us);
    CREATE TABLE IF NOT EXISTS feedback_event(
      id TEXT PRIMARY KEY, kind TEXT, record TEXT, revision TEXT, idx INTEGER,
      sentence TEXT, verdict TEXT, detail TEXT, origin TEXT, recorded REAL);
    CREATE INDEX IF NOT EXISTS by_record ON feedback_event(record,idx,recorded);
    CREATE TABLE IF NOT EXISTS claim_evidence(
      event TEXT, fact TEXT, claim TEXT, outcome TEXT, PRIMARY KEY(event,fact,claim));
    CREATE INDEX IF NOT EXISTS by_fact ON claim_evidence(fact,claim);
    CREATE TABLE IF NOT EXISTS category_hint(
      category TEXT, cue TEXT, action TEXT, products INTEGER, evidence TEXT,
      PRIMARY KEY(category,cue,action));
    CREATE TABLE IF NOT EXISTS learning_release(
      id TEXT PRIMARY KEY, previous TEXT, category TEXT, component TEXT, state TEXT,
      metrics TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS run_metrics(
      run TEXT, record TEXT, version TEXT, category TEXT, data TEXT,
      PRIMARY KEY(run,record,version,category));
    CREATE TABLE IF NOT EXISTS training_scripts(script TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS machine_outcome(event TEXT, fact TEXT, claim TEXT, outcome TEXT,
      PRIMARY KEY(event,fact,claim));
    CREATE TABLE IF NOT EXISTS checkpoints(
      origin TEXT PRIMARY KEY, stamp TEXT, stats TEXT);
    """)
    return db


def source(db, key, sha, path, origin):
    digest(sha)
    if not path:
        raise ValueError("NO_PATH")
    db.execute("INSERT OR IGNORE INTO product_source VALUES(?,?,?,?,?,?,?)",
               (uid(*key), *key, sha, str(path), origin))


def fact(db, key, sha, start, end, kind, description, origin, protocol="", experiment=""):
    digest(sha)
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ValueError("INVALID_WINDOW")
    product = uid(*key)
    fid = uid(product, sha, start, end, kind, description, experiment, protocol, origin)
    db.execute("INSERT OR IGNORE INTO clip_fact VALUES(?,?,?,?,?,?,?,?,?,?)",
               (fid, product, sha, start, end, kind, description, experiment, protocol, origin))
    return fid


def event(db, kind, record, revision, idx, sentence, verdict, detail, origin, recorded):
    eid = uid(kind, record, revision, idx, sentence, verdict, detail)
    db.execute("INSERT OR IGNORE INTO feedback_event VALUES(?,?,?,?,?,?,?,?,?,?)",
               (eid, kind, record, revision, idx, sentence, verdict, encode(detail), origin, recorded))
    return eid


def link(db, eid, fid, text, outcome):
    db.execute("INSERT OR IGNORE INTO claim_evidence VALUES(?,?,?,?)", (eid, fid, text, outcome))
