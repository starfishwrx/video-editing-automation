import concurrent.futures
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import ai_editor_contract as contract

from orchestrator.vision import evidence_store as store, vision_analyzer as vision


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = patch.dict(os.environ, {"JY_MATERIAL_EVIDENCE_DB":str(self.root/"db"),
                                          "JY_VISION_TRANSPORT":"qwen","JY_QWEN_MODEL":"mock",
                                          "JY_QWEN_BASE_URL":"https://unused.invalid"})
        self.enterContext(self.env)
        self.path=self.root/"a.mov"
        self.path.write_bytes(b"test-content")
        self.proof=self.root/"qc.json"
        self.proof.write_bytes(b"verified fixture")
        self.manifest={"product":"paper","category":"zhipin","sku":"paper-1"}
        self.shot={"video":str(self.path),"shot_id":"one","source_start":0,"source_end":8}
        self.original="揉搓不掉絮"
        self.facts={"basis":"visible_result","observation":"双手拿取一张白色纸巾进行揉搓、挤压动作，随后将纸巾展开平铺展示，纸巾表面完整，未见明显毛絮或破损。",
                    "report_sha256":store.identity(self.proof),"same_product":True,"verdict":"matched","confidence":.95,
                    "claims":[{"id":"old","text":self.original}],"claim_context":self.original,
                    "scene_ids":[],"time_sensitive":False,"evidence_intervals_us":[{"start":2000000,"end":5000000}]}

    def test_legacy_database_migrates_once_and_keeps_usage_under_concurrent_writes(self):
        with closing(sqlite3.connect(store.database())) as legacy, legacy:
            legacy.execute("CREATE TABLE usage (event_id INTEGER PRIMARY KEY, recorded REAL NOT NULL, "
                           "run TEXT NOT NULL, stage TEXT NOT NULL, detail TEXT NOT NULL)")
            legacy.execute("INSERT INTO usage VALUES (1, 1, '', 'model_http', '{}')")
        with patch.object(store, "_init", wraps=store._init) as initialize:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda index: store.record({}, "model_http", {"index": index}), range(17)))
            initialize.assert_called()
            initialize.reset_mock()
            with store.connect() as db:
                indexes = {json.loads(row["detail"]).get("index") for row in db.execute("SELECT detail FROM usage")}
                self.assertEqual(indexes, {None, *range(17)})
                self.assertIsNotNone(db.execute("SELECT * FROM duration_probes").description)
            initialize.assert_not_called()


    def add(self):
        with store.connect() as db:
            store.put(db,store.scope(self.manifest),store.identity(self.path),self.path,2000000,5000000,
                      "qc",store.protocol(self.manifest),self.facts,self.proof)


    def test_idempotence_with_concurrent_producers(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _:self.add(),range(12)))
        self.assertEqual(len(store.windows(self.manifest,self.shot)),1)


    def test_historical_qc_requires_the_same_relevant_scene_contract(self):
        self.facts.update(scene_ids=["lint_rub_unfold"], scene_protocol="authenticated-original-scene")
        with store.connect() as db:
            store.put(db,store.scope(self.manifest),store.identity(self.path),self.path,2000000,5000000,
                      "qc","historical-policy",self.facts,self.proof)
        with patch.object(store,"scene_protocol",return_value="different-scene"):
            self.assertEqual(store.windows(self.manifest,self.shot), [])
        with patch.object(store,"scene_protocol",return_value="authenticated-original-scene"):
            self.assertEqual(len(store.windows(self.manifest,self.shot)),1)

    def test_recover_only_consistent_text_at_the_same_window(self):
        facts = {"text_pass":"hires","action_complete":True,"text_agreed":["50抽"],
                 "pointed_agreed":[],"ocr_protocol":vision._ocr_protocol()}
        def put(f):
            with store.connect() as db:
                store.put(db,store.scope(self.manifest),store.identity(self.path),self.path,0,8000000,
                          "visual",store.visual_protocol(self.manifest),f,self.proof)
        put(facts)
        self.assertEqual(store.portable_text(self.manifest,self.shot)["text_agreed"],["50抽"])
        self.assertIsNone(store.portable_text(self.manifest,{**self.shot,"source_end":7}))
        put({**facts,"text_agreed":["70抽"]})
        self.assertIsNone(store.portable_text(self.manifest,self.shot))

    def test_worker_category_alias_reuses_existing_preparation_evidence(self):
        m = {**self.manifest,"category":"纸品"}
        old = contract.digest(store._scope_fields(m))
        with store.connect() as db:
            store.put(db,old,store.identity(self.path),self.path,2000000,5000000,
                      "qc",store.protocol(m),self.facts,self.proof)
        worker = {**m,"category":"zhipin"}
        self.assertEqual(store.scope(worker),store.scope(m))
        self.assertEqual(len(store.windows(worker,self.shot)),1)
        self.assertEqual(store.windows({**worker,"category":"weipin"},self.shot),[])

    def test_independent_ocr_version(self):
        with patch.dict(os.environ,{"JY_VISION_TEXT_PASS":"1"}):
            row={"action_complete":True,"text_pass":"hires","ocr_protocol":vision._ocr_protocol()}
            self.assertFalse(vision._needs_text_backfill(row))
            visual = store.visual_protocol(self.manifest)
            with patch.dict(os.environ,{"JY_OCR_MODEL":"changed"}):
                self.assertTrue(vision._needs_text_backfill(row))
                self.assertEqual(vision._qwen_ocr_override()["model"],"changed")
                self.assertEqual(store.visual_protocol(self.manifest),visual)
