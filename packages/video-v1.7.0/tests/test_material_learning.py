import collections
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tools.material_learning import collect, ingest, rank, release, review
from tools.material_learning.cycle import human_scores, recommend
from tools.material_learning.store import atomic, connect, encode, event, fact, link, scope, source, uid


class Learning(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.db = connect(self.base / "material_learning.sqlite3")
        self.addCleanup(self.db.close)
        self.task = dict(product="测试", category="weipin", sku="A", script="吸收", record_id="r")
        self.key = scope(self.task)
        self.sha = "a" * 64
        self.src = {self.sha: "named.mov"}
        source(self.db, self.key, self.sha, "named.mov", "o")
        self.fid = fact(self.db, self.key, self.sha, 1, 9, "visual", "吸收液体", "o")
        self.db.commit()

    def test_identity_and_windows(self):
        self.assertRaises(ValueError, scope, {**self.task, "sku": ""})
        self.assertRaises(ValueError, fact, self.db, self.key, self.sha, 3, 3, "cut", "", "")
        self.assertRaises(ValueError, fact, self.db, self.key, "bad", 1, 3, "cut", "", "")
        for task in ({**self.task, "sku": "B"}, {**self.task, "category": "zhipin"}):
            self.assertFalse(rank.candidates(self.db, task, self.src, "吸收")["first"])
        self.assertFalse(rank.candidates(self.db, self.task, {"b"*64:"named.mov"}, "吸收")["first"])
        self.assertFalse(rank.candidates(self.db, self.task, self.src, "吸收", blocked=[self.sha])["first"])
        self.assertTrue(rank.candidates(self.db, self.task, {self.sha:"renamed.mov"}, "吸收")["first"])

    def test_advisory_only(self):
        self.assertEqual(recommend(self.base, self.task)["status"], "NO_APPROVED_VERSION")
        path = self.base / "test.mov"
        path.write_bytes(b"sample")
        sha = hashlib.sha256(b"sample").hexdigest()
        source(self.db, self.key, sha, str(path), "o")
        fact(self.db, self.key, sha, 0, 500, "visual", "吸收", "o")
        self.db.commit()
        version = release.freeze(self.base)
        task = {**self.task, "material_sources":[str(path)]}
        result = recommend(self.base, task, experiment=version)
        self.assertFalse(result["formal_delivery_authorized"])
        self.assertEqual(result["sentences"][0]["first"][0]["sha"], sha)
        self.assertRaises(ValueError, rank.allowed, {**task, "material_dir":str(self.base / "other")})
        release.location(self.base, version).write_bytes(b"invalid")
        self.assertEqual(recommend(self.base, task, experiment=version)["status"], "MANUAL_REVIEW_REQUIRED")

    def test_index_equivalence_conflict(self):
        for i, outcome in enumerate(["mismatch", "prior_pass"]):
            eid = event(self.db, "selection", "r", str(i), 1, "吸收", outcome, {}, "o", i)
            link(self.db, eid, self.fid, "吸收", outcome)
        pool = rank.CandidatePool(self.db, self.task, self.src)
        a = rank.candidates(self.db, self.task, self.src, "吸收")
        self.assertEqual(a, rank.candidates(self.db, self.task, self.src, "吸收", pool=pool))
        self.assertEqual(a["first"], [])
        self.assertEqual(a["remaining"][0]["prior"], "conflict")
        self.assertRaises(ValueError, rank.candidates, self.db, {**self.task,"sku":"other"},
                          self.src, "吸收", pool=pool)
        self.assertTrue(rank.candidates(self.db, self.task, self.src, "吸水")["first"])

    def test_no_negative_as_positive(self):
        for phrase in ["未看到吸收", "吸收结果不清楚", '{"limits":"缺少吸收","action":"拿起"}']:
            self.assertNotIn("吸收", rank.tags(rank.visible(phrase)))

    def test_preserve_old_catalog_on_failure(self):
        file = self.base / "catalog.json"
        atomic(file, {"product": {"product":"测试", "sku":"B"}, "catalog_id":"catalog"})
        self.assertRaisesRegex(ValueError, "SKU", ingest.catalog, self.db, file, str(file),
                               collections.Counter(), self.key)
        self.assertRaises(ValueError, ingest.changed, self.db, file, collections.Counter(),
                          lambda *a: ingest.catalog(self.db, *a, self.key), strict=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM clip_fact").fetchone()[0], 1)

    def test_input_is_never_destination(self):
        self.assertRaisesRegex(ValueError, "ALIAS", collect.collect,
                          {"evidence":str(self.base / "material_learning.sqlite3")}, self.base)

    def test_chat_is_not_instruction(self):
        path = self.base / "chat.jsonl"
        with path.open("w", encoding="utf8") as fp:
            for text in ["卫品345的镜头要换", "卫品34的镜头要换", "镜头密码 secret", "无关内容"]:
                print(encode({"type":"response_item","payload":{"role":"user","type":"message",
                      "content":[{"type":"input_text","text":text}]}}), file=fp)
        for _ in range(2):
            collect.chat(self.db, path, "x", collections.Counter(), [{**self.task,"row":34}])
        self.assertEqual([r[0] for r in self.db.execute("SELECT record FROM feedback_event ORDER BY record")],
                         ["", "r"])

    def test_qc_rejects_wrong_script(self):
        p = self.base / "catalog_cut_qc.json"
        atomic(p, {"script_sha256":"s", "sentences":[]})
        stats = collections.Counter()
        ingest.qc(self.db, p, str(p), stats, self.task, self.key)
        self.assertEqual(stats["script_conflict"], 1)

    def test_independent_feedback(self):
        ids = [event(self.db,"cut_qc","r",str(i),1,"吸收","PASS",{"video_sha256":self.sha},"o",i)
               for i in range(2)]
        for eid in ids:
            link(self.db,eid,self.fid,"吸收","lead")
        clip = self.base/"blind"/"media"/(self.sha+".mp4")
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"test")
        manifest = {"case":{"events":ids,"clips":["media/"+self.sha+".mp4"],"hashes":[release.checksum(clip)]}}
        batch = uid(manifest)
        atomic(self.base/"blind"/(batch+".json"),manifest)
        for reviewer, pick in [("one","支持"),("two","不支持")]:
            f = self.base / (reviewer+".json")
            atomic(f, {"batch":batch,"reviewer":reviewer,"votes":{"case":{"pick":pick}}})
            review.feedback(self.db,self.base,f)
            human_scores(self.db)
        self.assertEqual(self.db.execute("SELECT distinct outcome FROM claim_evidence").fetchone()[0],"conflict")

        for reviewer in ["one", "two"]:
            f = self.base / (reviewer + "-later.json")
            atomic(f, {"batch":batch,"reviewer":reviewer,"votes":{"case":{"pick":"看不清"}}})
            review.feedback(self.db,self.base,f)
        human_scores(self.db)
        self.assertEqual(self.db.execute("SELECT distinct outcome FROM claim_evidence").fetchone()[0],"lead")
        clip.write_bytes(b"changed")
        self.assertRaisesRegex(ValueError, "MEDIA_CHANGED", review.feedback, self.db, self.base, f)

    def test_degradation_withdraws_active_version(self):
        snap = release.freeze(self.base)
        atomic(self.base/"policy.json",{"calibration":"test","minimum_orders":2,"timing_jitter":.02})
        a = dict(input_id="s", independent_report="q", complete=True, elapsed_s=10, missed_actions=0,
                 wrong_accepts=0, wrong_rejects=0, repairs=0, first_pass_failures=0, wrong_product=False,
                 mixed_experiment=False, qc_bypassed=False)
        rows = [dict(order=i, baseline=a, candidate={**a,"elapsed_s":8}) for i in ["1","2"]]
        receipt = dict(scope="full_pipeline", independent=True, category="zhipin",component="ranking",
                       snapshot=snap, baseline_release="", holdout_id="test", rows=rows)
        self.assertEqual(release.evaluate(self.base, {"scope":"offline"})["action"], "hold")
        self.assertEqual(release.decide(rows,3,.02),"hold")
        from unittest.mock import patch
        self.assertEqual(release.evaluate(self.base,receipt)["action"], "hold")
        receipt["holdout_id"] = uid("verified-test")
        # 仅模拟已独立验真的输入，单测覆盖状态转换，不作为发布凭据。
        with patch.object(release, "verified_pairs", return_value=True):
            result = release.evaluate(self.base,receipt)
        self.assertEqual(result["action"],"activate")
        self.assertEqual(release.evaluate(self.base,receipt)["action"],"already_recorded")
        self.assertIsNone(release.resolve(self.base, "weipin","ranking")[0])
        rows[1]["candidate"]["wrong_product"]=True
        receipt["baseline_release"]=result["receipt"]
        self.assertEqual(release.evaluate(self.base,receipt)["action"],"hold")
        receipt["holdout_id"] = uid("verified-regression")
        with patch.object(release, "verified_pairs", return_value=True):
            self.assertEqual(release.evaluate(self.base,receipt)["action"],"rollback")
        self.assertIsNone(release.resolve(self.base,"zhipin","ranking")[0])
        self.assertRaises(ValueError,release.resolve,self.base,"zhipin","ranking",release_id=result["receipt"])

    def test_selection_order_excluded_from_holdout(self):
        event(self.db, "selection", "selected", "a", 1, "word", "lead", {}, "source", 123)
        self.db.commit()
        snap = release.freeze(self.base)
        conn = connect(release.location(self.base,snap),True)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT record FROM training_orders").fetchone()[0], uid("selected"))
        self.assertFalse(conn.execute("SELECT 1 FROM feedback_event").fetchone())

    def test_recorder_with_unverifiable_report_stays_off(self):
        from tools.material_learning import paired
        snap = release.freeze(self.base)
        inputs = dict(product_key=list(self.key), audio_sha256=self.sha, audio_durations_us=[10],
                      script_sha256=uid("script"), source_hashes=[self.sha], build_id="test")
        holdout = dict(category="weipin",component="ranking",orders={"r":inputs})
        ref = uid(holdout)
        atomic(self.base/"paired"/(ref+".json"),holdout)
        def build(rid, frozen, version, folder):
            atomic(folder/"task.json", self.task)
            path = folder/"report"/"draft"/"catalog_cut_qc.json"
            atomic(path, {"status":"PASS"})
            return dict(report=path, inputs=frozen, wrong_product=False, mixed_experiment=False,
                        qc_bypassed=False, checks={k:[] for k in
                        ("missed_actions","wrong_accepts","wrong_rejects","repairs","first_pass_failures")})
        result = paired.record(self.base, ref, snap, build)
        self.assertEqual(release.evaluate(self.base, result)["action"], "hold")
        self.assertEqual(result["rows"][0]["baseline"]["input_id"], uid(inputs))

    def test_replay_ignores_future_votes_and_traces_previous_clip(self):
        from tools.material_learning import audit, evaluate
        from unittest.mock import patch
        for i in range(3):
            info = {"key": list(self.key), "script":uid(i), "windows":[[self.sha,1,9,0,8]]}
            eid = event(self.db,"cut_qc",str(i),"v",0,"吸收","PASS",info,"o",i)
            link(self.db,eid,self.fid,"吸收","prior_pass")
        human_scores(self.db)
        self.db.execute("UPDATE claim_evidence SET outcome='mismatch'")
        self.db.commit()
        def check(fold, *args):
            self.assertEqual([r[0] for r in fold.execute("SELECT outcome FROM claim_evidence")],
                             ["prior_pass", "prior_pass"])
            return {"first":[]}
        with patch.object(evaluate, "candidates", side_effect=check) as probe:
            evaluate.replay(self.db)
            probe.assert_called_once()
        report = audit.summarize(self.db)
        self.assertEqual(report["products"][0]["orders"],3)
        self.assertIn("window_in_two_orders", report["examples"])

    def test_missing_evidence_is_not_success(self):
        self.assertEqual(release.decide([], 3, .05), "hold")
        self.assertEqual(release.decide([{"order":"one","baseline":{},"candidate":{}}],3,.05), "hold")
