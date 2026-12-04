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
from orchestrator.selection import ai_editor, evidence_recall
from orchestrator.vision import evidence_store as store, evidence_import, vision_analyzer as vision


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"JY_MATERIAL_EVIDENCE_DB":str(self.root/"db"),
                                          "JY_VISION_TRANSPORT":"qwen","JY_QWEN_MODEL":"mock",
                                          "JY_QWEN_BASE_URL":"https://unused.invalid"})
        self.env.start()
        self.addCleanup(self.env.stop)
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

    def test_paper_clock_survives_database_reuse_and_legacy_rows_need_pixels(self):
        from orchestrator.policy import paper_claims
        point = {"id": "old", "text": self.original}
        sentence = {"text": self.original, "selling_points": [point]}
        fact = {"id": "old", "kind": "rub_unfold", "object_matches": True, "action_seen": True,
                "result_seen": True, "action_us": 100000, "result_us": 700000,
                "action_observed": "揉搓", "result_observed": "展开后未见毛絮"}
        review = {**self.facts, "source_identity": contract.source_identity(self.shot["video"]),
                  "source_sha256": store.identity(self.path), "review_window_us": {"start": 0, "end": 800000},
                  "supported_point_ids": ["old"], "sheet": str(self.proof), "claim_checks": [fact],
                  "frame_times_us": [100000, 700000], "completed_dense_review": True,
                  "evidence_intervals_us": [{"start": 100000, "end": 733333}]}
        published = []
        for clock in (None, "decoded_source_pts"):
            if clock:
                review["frame_clock"] = clock
            store.remember_review(self.manifest, sentence, self.shot, review)
            saved = next(r for r in store.windows(self.manifest, self.shot) if r["facts"].get("frame_clock") == clock)
            restored = evidence_recall._review_result(saved, [point], {"old": "old"}, self.shot)
            self.assertEqual(paper_claims.reusable([point], restored), bool(clock))
            published.append(saved)
        legacy, clocked = published
        incomplete = {**clocked, "facts": {**clocked["facts"], "claim_checks": [{**fact, "kind": "dry_stretch"}]}}
        hit, _ = evidence_recall.inspect(self.manifest, sentence, self.shot, rows=[legacy, incomplete, clocked],
                                        for_placement=True)
        self.assertEqual(hit["evidence_id"], clocked["id"])
        self.assertEqual(hit["claim_checks"], [fact])

    def add(self):
        with store.connect() as db:
            store.put(db,store.scope(self.manifest),store.identity(self.path),self.path,2000000,5000000,
                      "qc",store.protocol(self.manifest),self.facts,self.proof)

    def sentence(self,text):
        return {"index":1,"text":text,"selling_points":[{"id":"current","text":text}]}

    def test_packaging_appearance_uses_source_facts_across_copy(self):
        sentence = {**self.sentence("这颜值真是太可爱了"), "kind": "selling_point"}
        general = {**sentence, "text": "这包装设计真的太戳我啦",
                   "selling_points": [{"id": "next", "text": "包装设计好看/戳人"}]}
        named = {**sentence, "selling_points": [{"id": "next", "text": "颜值可爱（Hello Kitty联名）"}]}
        ask = evidence_recall.appearance_requirement
        self.assertEqual(ask(self.manifest, general, self.shot), ("", False))
        self.assertEqual(ask(self.manifest, named, self.shot), ("hellokitty", True))
        for change in ({"text": "湿水后包装也好看"}, {"qc_feedback": {"failed": True}},
                       {"text": "这个包装有50抽"}, {"experiment_role": "result"}):
            self.assertIsNone(ask(self.manifest, {**general, **change}, self.shot))
        self.assertIsNone(ask({**self.manifest, "qc_rejected_shots": {"1": ["one"]}}, general, self.shot))
        self.assertIsNone(ask(self.manifest, general, {**self.shot, "_evidence_gap": "verify label"}))
        prompt = evidence_recall.appearance_prompt
        with patch.object(contract, "policy_prompt", return_value="rules"):
            first = prompt(self.manifest, "sha", 0, 200, [50, 100])
            self.assertEqual(first, prompt({**self.manifest, "copy": general["text"]}, "sha", 0, 200, [50, 100]))
            self.assertNotEqual(first, prompt({**self.manifest, "sku": "other"}, "sha", 0, 200, [50, 100]))
            self.assertNotEqual(first, prompt(self.manifest, "sha", 0, 200, [51, 100]))

    def test_packaging_features_are_bound_to_one_witnessed_view(self):
        view = {"start_us": 10, "end_us": 90, "sample_us": 50, "design": "粉色包装",
                "cute_detail": "卡通蝴蝶结", "collaboration_text": ""}
        facts = {"same_product": True, "confidence": .95, "observation": "粉色包装上有卡通蝴蝶结"}
        def bind(views, requirement=("", False)):
            return evidence_recall.bind_appearance({**facts, "views": views}, requirement, "new", 0, 200, [50, 100])
        self.assertEqual(bind([view], ("", True))["supported_point_ids"], ["new"])
        partner = ("hellokitty", True)
        self.assertEqual(bind([view], partner)["verdict"], "uncertain")
        front = {**view, "design": "包装正面清晰可见", "cute_detail": "", "collaboration_text": ""}
        self.assertEqual(bind([front], partner)["verdict"], "matched")
        for design in ("只拍到包装背面，未展示包装正面", "包装正面朝下", "只有粉色侧面"):
            self.assertEqual(bind([{**front, "design": design}], partner)["verdict"], "uncertain")
        self.assertIsNone(evidence_recall._look_requirement(
            "还是和Hello Kitty联名的", [{"id":"p", "text":"颜值可爱（Hello Kitty联名）"}]))
        label = {**view, "collaboration_text": "Hello Kitty 联名"}
        self.assertEqual(bind([label], partner)["verdict"], "matched")
        panel = {**view, "design": "背面粉色包装上的条形码、授权小字"}
        self.assertEqual(bind([panel])["verdict"], "uncertain")
        self.assertEqual(bind([panel], ("", True))["verdict"], "uncertain")
        named = {**view, "cute_detail": "Hello Kitty卡通形象", "collaboration_text": "Hello Kitty"}
        self.assertEqual(bind([named], partner)["verdict"], "matched")
        self.assertEqual(bind([{**view, "collaboration_text": "Hello Kitty"}], partner)["verdict"], "uncertain")
        rounded = {**view, "start_us": 1000, "end_us": 4000, "sample_us": 2000}
        def at(samples):
            return evidence_recall.bind_appearance({**facts, "views": [rounded]}, ("", False), "new", 0, 4500, samples)
        self.assertEqual(at([1987])["claim_checks"][0]["result_us"], 1987)
        self.assertEqual(at([1987, 2004])["verdict"], "uncertain")
        self.assertEqual(bind([view, {**label, "cute_detail": ""}], partner)["verdict"], "uncertain")
        self.assertEqual(bind([{**label, "collaboration_text": "未看到Hello Kitty联名"}], partner)["verdict"], "uncertain")
        self.assertEqual(bind([{**view, "sample_us": 70}])["verdict"], "uncertain")
        self.assertEqual(bind([{**view, "end_us": 201}])["verdict"], "uncertain")
        with self.assertRaises(ValueError):
            evidence_recall.bind_appearance({"views": []}, partner, "new", 0, 200, [50])

    def test_new_wording_current_path_and_missing_condition(self):
        self.add()
        renamed=self.root/"b.mov"
        self.path.rename(renamed)
        shot={**self.shot,"video":str(renamed)}
        with patch.object(ai_editor,"_call",side_effect=AssertionError("unexpected model")):
            hit=ai_editor._first_look_review(self.manifest,self.sentence("揉过再展开，纸面还是完整的"),shot,self.root)
        self.assertEqual(hit["supported_point_ids"],["current"])
        self.assertEqual(hit["source_identity"],contract.source_identity(renamed))
        self.assertEqual(hit["review_window_us"],{"start":2000000,"end":5000000})
        result,hint=evidence_recall.inspect(self.manifest,self.sentence("湿水后揉搓不掉絮"),shot)
        self.assertIsNone(result)
        self.assertIn("湿水",hint[1])
        self.assertEqual(store.windows({**self.manifest,"sku":"different"},shot),[])
        renamed.write_bytes(b"different-content")
        self.assertEqual(store.windows(self.manifest,shot),[])

    def test_absorption_speed_copy_reuses_visible_change_without_a_clock(self):
        text = "三秒就吸完"
        observed = "蓝水流入巾体，积液减少并被吸收，表面没有游离液体。"
        self.facts.update(claim_context=text, observation=observed, claims=[{"id": "old", "text": text}])
        self.add()
        hit, gap = evidence_recall.inspect(self.manifest, self.sentence(text), self.shot)
        self.assertEqual(hit["supported_point_ids"], ["current"])
        self.assertIsNone(gap)
        for wording in ("几秒钟就能完全吸收", "吸收只用了几秒", "几秒后水就全被吸掉了",
                        "只要几秒，水就全吸完了", "不用秒表计时也能看见它几秒吸完", "几秒就吸没了", "几秒就能吸透",
                        "吸水几秒后纸巾按压", "吸收只用了几秒后再提起纸巾", "不到一分钟就吸完了"):
            with self.subTest(wording=wording):
                self.assertEqual(evidence_recall._gap(wording, observed), [])
        for wording in ("三秒吸完后按压五秒", "按压五秒后提起", "用秒表计时三秒吸收",
                        "吸水后，三秒钟按压", "三秒吸完，五秒后再按压"):
            with self.subTest(wording=wording):
                self.assertIn("计时", evidence_recall._gap(wording, observed))

    def test_failed_draft_scope_rule_and_damaged_proof(self):
        self.add()
        self.assertIsNone(evidence_recall.inspect(self.manifest,
            {**self.sentence(self.original),"qc_feedback":{"failed_windows":[1]}},self.shot)[0])
        self.proof.write_bytes(b"changed")
        self.assertIsNone(evidence_recall.inspect(self.manifest,self.sentence(self.original),self.shot)[0])
        self.assertEqual(evidence_import.import_qc(self.manifest,{"status":"FAIL"},self.proof),0)

    def test_idempotence_with_concurrent_producers(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _:self.add(),range(12)))
        self.assertEqual(len(store.windows(self.manifest,self.shot)),1)

    def test_reversed_or_negated_actions_cannot_answer(self):
        self.facts["observation"]="先展开纸巾，接着揉搓成团，纸巾完整，未再展开"
        self.add()
        answer, _ = evidence_recall.inspect(self.manifest,self.sentence("揉过再展开，纸面还是完整的"), self.shot)
        self.assertIsNone(answer)

    def test_paraphrase_requires_bound_basis_and_all_old_point_ids(self):
        self.facts.update(claim_context="沿边撕开包装封口", observation="手从左侧撕开外袋封口。", claims=[{"id":"old","text":"撕开包装"}])
        self.add()
        sentence = self.sentence("从左边把包装封口撕开")
        point = {"id":"current","prior_point":"old","relation":"same_meaning","new_condition":False,
                 "quote":self.facts["observation"],"basis":"visible_result"}
        def judge(*args):
            return {"entire_sentence_supported":True,"missing":[],"points":[point]}
        result, _ = evidence_recall.inspect(self.manifest,sentence,self.shot,judge=judge)
        self.assertEqual(result["supported_point_ids"], ["current"])
        with patch.dict(point,{"prior_point":"撕开包装"}):
            result, _ = evidence_recall.inspect(self.manifest,sentence,self.shot,judge=judge)
            self.assertEqual(result["supported_point_ids"], ["current"])
            ambiguous = {**self.facts, "claims":[{"id":"a","text":"撕开包装"},{"id":"b","text":"撕开包装"}]}
            self.assertEqual(evidence_recall._mapped_claims(judge(),ambiguous,sentence["selling_points"]),{})
        for field, invalid in (("basis","readable_label"),("quote","手"),("prior_point","wrong"),("new_condition",True)):
            with self.subTest(field=field), patch.dict(point,{field:invalid}):
                self.assertIsNone(evidence_recall.inspect(self.manifest,sentence,self.shot,judge=judge)[0])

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
