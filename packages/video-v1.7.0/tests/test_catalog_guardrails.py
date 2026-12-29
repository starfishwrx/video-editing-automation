import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.acceptance import catalog_cut_qc as qc, catalog_continuity


class GroupTests(unittest.TestCase):
    def test_plan_cannot_invent_performance_for_subjective_narration(self):
        reaction = catalog_continuity._subjective_reaction
        for text in ("特别划算了", "以往用卫生巾闷热", "以前穿安睡裤闷热"):
            self.assertTrue(reaction({"text": text}, "用表情皱眉"))
            self.assertFalse(reaction({"text": text, "approved_visual": "皱眉"}, "皱眉"))
            self.assertFalse(reaction({"text": text}, "展开卫生巾"))
        for text in ("她皱眉嫌闷", "以前用卫生巾闷热现在倒水测吸收", "划算到只要19元", "一整箱划算"):
            self.assertFalse(reaction({"text": text}, "皱眉或表情"))

    def test_subjective_stage_direction_is_not_reintroduced_after_planning(self):
        current = dict(sentences=[dict(index=1, text="巾体薄到透光", start=0, end=1),
                                  dict(index=2, text="以往用卫生巾闷得慌黏糊糊的", start=1, end=2)])
        plan = dict(indices=[1, 2], action="以人物皱眉说明不适")
        with patch.object(qc, "_scope", side_effect=lambda *args: dict(start=0)), patch.object(
                qc, "_rapid_release", return_value=False):
            for category in ("weipin", "paper"):
                result = catalog_continuity.scopes(dict(category=category), current, [plan])[0]
                if category == "weipin":
                    self.assertEqual(result["reaction_index"], 2)
                    self.assertNotIn("皱眉", catalog_continuity.prompt(result))
                else:
                    self.assertNotIn("reaction_index", result)
                    self.assertEqual(result["action"], plan["action"])
                self.assertIn("皱眉", plan["action"])

    def test_contact_tracking_never_supplies_missing_phases_or_clean_result(self):
        a = dict(path="A", source_start=1, source_end=2, target_start=4, target_end=5)
        b = dict(path="A", source_start=2, source_end=3, target_start=5, target_end=6)
        self.assertTrue(qc._continuous_tail([a, b]))
        for changed in [dict(path="B"), dict(source_start=3), dict(target_start=6)]:
            self.assertFalse(qc._continuous_tail([a, {**b, **changed}]))
        phases = [dict(kind=k, start_s=i, end_s=i+0.6) for i, k in enumerate(qc.PHASES)]
        texts = ["按压后不反渗"]
        result = dict(verdict="complete", same_experiment=True, tissue_outcome="clean", phases=phases)
        self.assertTrue(qc._phase_pass(result, texts))
        for change in [dict(same_experiment=False), dict(tissue_outcome="stained"),
                       dict(tissue_outcome="uncertain"), dict(phases=phases[:-1]), dict(phases=phases[1:])]:
            self.assertFalse(qc._phase_pass({**result, **change}, texts))


    def test_spent_plan_read_only_recovery(self):
        client = qc.vision_client
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = dict(category="weipin")
            current = dict(sentences=[dict(index=i, text="展示") for i in (1, 2)])
            calls = []

            async def fake(url, key, body, budget, validator):
                calls.append(body)
                indices = [1] if len(calls) <= 2 else [1, 2]
                data = dict(groups=[dict(indices=indices, action="展示")])
                answer = {"choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}]}
                return client._parse_response(json.dumps(answer).encode(), 200, {}, validator)

            with patch.object(client, "_http", side_effect=fake), patch.object(qc, "_settings",
                    return_value={"key": "test", "endpoint": "https://example.invalid"}), patch.dict(
                        os.environ, JY_SLOT_DIR=str(root / "slots"), JY_MATERIAL_EVIDENCE_DB="",
                        JY_CATALOG_VERIFIED_PLAN_ROOT=str(root / "verified")):
                with self.assertRaisesRegex(ValueError, "SCHEMA_INVALID"):
                    catalog_continuity.planned(task, current, [], root / "original")
                ledger = next((root / "original").rglob("plan.call.json"))
                saved = ledger.read_bytes()
                expected = catalog_continuity.planned(task, current, [], root / "verified")
                for verify in [False, True]:
                    self.assertEqual(catalog_continuity.planned(task, current, [], root / "original",
                                                               verify=verify), expected)
                key = next((root / "verified").rglob("plan.request.json"))
                qc._write(key, {**qc._read(key), "prompt": "changed"})
                with self.assertRaisesRegex(ValueError, "CONTINUITY_RECOVERY_MISMATCH"):
                    catalog_continuity.planned(task, current, [], root / "original")
                self.assertEqual(ledger.read_bytes(), saved)
                self.assertEqual(len(calls), 3)

    def test_unclocked_ordinary_cuts_round_boundaries_when_durations_drift(self):
        times = [5120354, 5907583, 6824437, 7384208]
        cuts = [dict(target_start=a, target_end=b) for a, b in zip(times, times[1:])]
        scope = dict(kind="continuity", start=times[0], end=times[-1], windows=cuts)
        self.assertEqual([qc._window_trim(scope, c, 30) for c in cuts],
                         ["trim=end_frame=24", "trim=end_frame=27", "trim=end_frame=17"])
        self.assertEqual(qc._window_trim(dict(scope, kind="sentence"), cuts[0], 30), "trim=duration=0.787229000")
        cuts[1]["source_clock"] = "presentation-times-v1"
        self.assertEqual(qc._window_trim(scope, cuts[0], 30), "trim=duration=0.787229000")

    def test_truncated_roles_only_spend_remaining_attempt(self):
        client = qc.vision_client
        for succeeds in (True, False):
            with self.subTest(succeeds=succeeds), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                calls = []
                sentences = [dict(index=1, text="产品展示")]
                answer = {"roles": [dict(index=1, reason="简介", role="other", visual_targets=[])]}

                async def fake(url, key, body, budget, validator):
                    calls.append(body)
                    ok = succeeds and len(calls) == 2
                    payload = {"choices": [{"message": {"content": json.dumps(answer) if ok else "{"},
                                            "finish_reason": "stop" if ok else "length"}]}
                    return client._parse_response(json.dumps(payload).encode(), 200, {}, validator)

                with patch.object(client, "_http", side_effect=fake), patch.object(qc, "_settings",
                        return_value={"key": "test", "endpoint": "https://example.invalid"}), patch.dict(
                            os.environ, JY_SLOT_DIR=str(root / "slots"), JY_MATERIAL_EVIDENCE_DB=""):
                    for _ in range(2):
                        if succeeds:
                            self.assertEqual(qc._role_answer(root, sentences, ["规则"]), answer)
                            self.assertEqual(qc._role_answer(root, sentences, ["规则"], verify=True), answer)
                        else:
                            with self.assertRaisesRegex(ValueError, "OUTPUT_TRUNCATED"):
                                qc._role_answer(root, sentences, ["规则"])
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[0]["max_tokens"], calls[1]["max_tokens"])
                    ledger = root / "roles.call.json"
                    qc._write(ledger, {**qc._read(ledger), "attempts": 2})
                    with self.assertRaises(ValueError):
                        qc._role_answer(root, sentences, ["规则"], verify=True)

    def test_structure_does_not_cancel_performance(self):
        for text, expected in (("独特的中凸吸收芯体设计", []), ("吸水芯结构", []),
                               ("中凸吸收芯体能吸", [[1]]), ("中凸吸收芯体不反渗", [[1]]),
                               ("吸收芯体锁液量大", [[1]]), ("吸收芯体倒液实测", [[1]])):
            self.assertEqual(qc._groups([dict(index=1, text=text)], [dict(role="absorption")]), expected)

    def test_flat_pad_experience_does_not_require_a_trouser_opening(self):
        text = "姨妈期无感舒适的一把好手"
        pad = dict(category="weipin", product="液体")
        self.assertEqual(qc._contextual_target(pad, text), "")
        self.assertIn("撑开", qc._contextual_target(dict(pad, product="萌睡裤"), text))
        self.assertIn("撑开", qc._contextual_target(pad, "撑开裤体无感"))
        self.assertTrue(qc._contextual_target(pad, "无感而且防漏"))

    def test_price_question_is_not_a_numeric_claim_or_paper_rule(self):
        for text in ("你看看啥价", "你们看看都啥价", "到手多少钱？"):
            self.assertTrue(catalog_continuity._price_question(text))
        for text in ("现在只要19元", "你看看啥价，还是5倍高弹", "一包多少钱", "看看价格标签"):
            self.assertFalse(catalog_continuity._price_question(text))
        current = dict(script_sha256="x", sentences=[
            dict(index=1, text="到手这么多", start=0, end=1000),
            dict(index=2, text="你看看啥价", start=1000, end=2000)],
            cuts=[dict(start=0, end=2000, source_start=0, source_end=2000, sha256="x", path="a")])
        for category in ("weipin", "zhipin"):
            scope, = catalog_continuity.scopes(dict(category=category), current,
                                                [dict(indices=[1, 2], action="标签")])
            self.assertEqual(scope.get("price_question_indices"), [2] if category == "weipin" else None)
        current["sentences"][1]["text"] = "品质好"
        group = [dict(indices=[1, 2], action="先按压再拉远看全貌")]
        task = dict(category="weipin")
        scope, = catalog_continuity.scopes(task, current, group)
        self.assertEqual(scope["quality_summary_index"], 2)
        explicit = [{}, {"visual_targets": [dict(show="清晰包装标记")]}]
        scope, = catalog_continuity.scopes(task, current, group, explicit)
        self.assertNotIn("quality_summary_index", scope)
        current["sentences"][1]["text"] = "通过新国标品质好"
        scope, = catalog_continuity.scopes(task, current, group)
        self.assertNotIn("quality_summary_index", scope)

    def test_correction_and_exhaustion(self):
        client = qc.vision_client
        for succeeds in (False, True):
            with self.subTest(succeeds=succeeds), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                calls = []

                async def fake(url, key, body, budget, validator):
                    calls.append(body)
                    data = {"groups": [{"indices": [1, 3], "action": "PRIVATE"}]}
                    if succeeds and len(calls) == 2:
                        data = {"groups": [{"indices": [1, 2], "action": "展示"}]}
                    payload = {"choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}]}
                    return client._parse_response(json.dumps(payload).encode(), 200, {}, validator)

                def plan():
                    return catalog_continuity.planned({"category": "weipin"},
                        {"sentences": [{"index": i, "text": "测试"} for i in (1, 2, 3)]}, [], root)

                with patch.object(client, "_http", side_effect=fake), patch.object(qc, "_settings",
                        return_value={"key": "test", "endpoint": "https://example.invalid"}), patch.dict(
                            os.environ, JY_SLOT_DIR=str(root / "slots"), JY_MATERIAL_EVIDENCE_DB=""):
                    for _ in range(2):
                        if succeeds:
                            self.assertEqual(plan()[0]["indices"], [1, 2])
                        else:
                            with self.assertRaisesRegex(ValueError, "SCHEMA_INVALID"):
                                plan()
                self.assertEqual(len(calls), 2)
                hint = calls[1]["messages"][-1]["content"]
                self.assertIn("groups[0]", hint)
                self.assertIn("连续递增", hint)
                audit = next(root.rglob("plan.call.json")).read_text("utf-8")
                self.assertNotIn("PRIVATE", audit + hint)
                self.assertEqual(json.loads(audit)["attempts"], 2)

    def test_reject_invalid_structure(self):
        for indices in ([1], [True, 2], [0, 1], [2, 1], [1, 2, 3, 4], [3, 4], "12"):
            with self.assertRaises(catalog_continuity.continuity.GroupShapeError):
                catalog_continuity.continuity.editorial_groups(
                    {"groups": [{"indices": indices, "action": "展示"}]}, 3)
        for data in (None, {}, {"groups": 1}, {"groups": [False]},
                     {"groups": [{"indices": [1, 2], "action": " "}]},
                     {"groups": [{"indices": [1, 2], "action": "甲"}, {"indices": [2, 3], "action": "乙"}]}):
            with self.assertRaises(catalog_continuity.continuity.GroupShapeError):
                catalog_continuity.continuity.editorial_groups(data, 3)


class StockTests(unittest.TestCase):
    total = "只要两位数就能拿下足足一百多片卫生巾"
    price = "平时单包同规格的卫生巾就要卖到十几块"
    bundle = "现在花小钱直接抱走一整套"

    def decide(self, text, observed, **changes):
        scope = dict(texts=[text], visual_target_protocol="weipin-cut-targets-v2",
                     visual_targets=[dict(claim=text, show="手提袋装满")])
        review = dict(kind="cta", evidence="display", verdict="pass", reason="同款", observed=observed,
                      matched_visual_targets=[1], supported_selling_points=[], uncovered_selling_points=[])
        review.update(changes)
        return qc._sentence_status(review, scope)

    def test_promo(self):
        self.assertEqual(qc.catalog_points.quantity_modifier(self.total), "promotion")
        self.assertEqual(qc.catalog_points.quantity_modifier("到手一百余片"), "promotion")
        self.assertEqual(self.decide(self.total, "整箱同款卫生巾", uncovered_selling_points=["一百多片"]), "PASS")
        self.assertEqual(self.decide(self.price, "手持一包卫生巾"), "PASS")
        for seen in ("纸箱内装满卫生巾", "装满粉色包装卫生巾的纸箱", "大量同款包装"):
            self.assertEqual(self.decide(self.bundle, seen), "PASS")

    def test_reject_display_shortcuts(self):
        for text in ("每包一百多片", "实测一百多片", "逐片数到一百多片", "一百多片装"):
            self.assertIsNone(qc.catalog_points.quantity_modifier(text))
        for text in ("一百多片防漏", "每包一百多片", "拆开整箱一百多片", "实测一百多片",
                     "吸收20倍", "认证一百多片", self.bundle + "防漏"):
            self.assertNotEqual(self.decide(text, "整箱同款"), "PASS")
        for seen in ("只拿一包", "只有一包，未见整箱", "非同款整箱", "空箱", "未装满商品的纸箱"):
            self.assertNotEqual(self.decide(self.total, seen), "PASS")
        for change in (dict(verdict="fail"), dict(verdict="uncertain"), dict(kind="claim"),
                       dict(matched_visual_targets=[]), dict(kind="numeric"), dict(evidence="none")):
            self.assertNotEqual(self.decide(self.total, "整箱多包", **change), "PASS")
        self.assertNotEqual(self.decide(self.price, "仅看见纸箱"), "PASS")
        self.assertNotEqual(self.decide(self.bundle, "单包展示"), "PASS")


class HygieneRoutingTests(unittest.TestCase):
    def test_display_roles_never_replace_a_liquid_claim(self):
        cues = ["每片都是独立的包装", "小内裤的设计", "薄薄的一片还很透气", "侧边防侧漏设计", "不会漏到床上",
                "超薄棉柔款", "薄还吸得快", "不反渗还透气", "清清爽爽", "再倒水也干爽"]
        sentences = [dict(index=i, text=t, windows=[dict(sha256="a", source_start=i, source_end=i+1)])
                     for i, t in enumerate(cues, 1)]
        roles = [dict(role=r) for r in ["bridge", "bridge", "absorption", "absorption", "rewet",
                                        "absorption", "other", "other", "absorption", "absorption"]]
        self.assertEqual(qc._groups(sentences, roles), [[7, 8, 9], [10]])
        sentences[8]["windows"][0]["sha256"] = "b"
        self.assertEqual(qc._groups(sentences, roles), [[7, 8], [9, 10]])
        for words in ("轻薄也锁液", "超薄还能吸", "透气又能吸水", "防侧漏实验倒入蓝液"):
            self.assertFalse(qc._ordinary_feature(words))

    def test_shop_same_product_needs_visible_matching_stock(self):
        value = dict(kind="cta", evidence="display", verdict="pass", reason="同款展示",
                     observed="桌面多包同款，手指向其中一包", matched_visual_targets=[1],
                     supported_selling_points=[], uncovered_selling_points=[])
        for text in ["姐妹们快来get同款吧", "这个价就到手", "大家入手同款"]:
            scope = dict(texts=[text], visual_target_protocol="weipin-cut-targets-v2",
                         visual_targets=[dict(claim=text, show="整箱或多包陈列")])
            self.assertEqual(qc._sentence_status(value, scope), "PASS")
            for change in (dict(observed="手拿单包"), dict(observed="没有多包"), dict(observed="多包错款"),
                           dict(kind="claim"), dict(verdict="fail"), dict(matched_visual_targets=[])):
                self.assertNotEqual(qc._sentence_status(dict(value, **change), scope), "PASS")
            for claim in ["这个价就到手20条", "这个价就到手还能防漏", "只要39元就到手", "get同款比线下便宜"]:
                self.assertFalse(qc._promo_display(value, dict(scope, texts=[claim])))
            self.assertFalse(qc._promo_display(value, dict(scope, visual_targets=[dict(show="多包必须有价签")])))

    def test_only_matched_stock_promotions(self):
        scope = dict(texts=["赶紧囤起来"], visual_target_protocol="weipin-cut-targets-v2",
                     visual_targets=[dict(claim="囤", show="整箱、多包、手捧一叠")])
        value = dict(kind="cta", evidence="display", verdict="pass", reason="促销",
                     observed="手持一包，背景为多包同款", matched_visual_targets=[1],
                     supported_selling_points=[], uncovered_selling_points=[])
        for text in ("赶紧囤起来", "你看看啥价", "来捡漏", "薅到大促福利"):
            self.assertEqual(qc._sentence_status(value, dict(scope, texts=[text])), "PASS")
        for text in ("赶紧囤起来还能吸", "便宜又抑菌", "囤20条", "捡漏一包4条", "囤货买一送一"):
            self.assertEqual(qc._sentence_status(value, dict(scope, texts=[text])), "FAIL")
        for change in (dict(matched_visual_targets=[]), dict(observed="手持一包"), dict(verdict="fail"),
                       dict(observed="多包错款"), dict(observed="没有多包"), dict(kind="claim")):
            self.assertEqual(qc._sentence_status(dict(value, **change), scope), "FAIL")
        for change in (dict(category="zhipin"), dict(approved_visual={"mode": "display"}),
                       dict(visual_targets=[dict(show="整箱拆开")])):
            self.assertEqual(qc._sentence_status(value, dict(scope, **change)), "FAIL")

    def test_same_cut_summary_needs_target_frame_proof(self):
        texts = ["吸收力强", "不反渗还透气", "整晚清清爽爽"]
        cuts = [dict(start=0, end=3000000, source_start=0, source_end=3000000, path="a", sha256="a")]
        cues = [dict(index=i+1, text=s, start=i*1000000, end=(i+1)*1000000,
                     windows=qc._windows(cuts, i*1000000, (i+1)*1000000)) for i, s in enumerate(texts)]
        current = dict(script_sha256="script", cuts=cuts, sentences=cues)
        roles = [dict(role="absorption", visual_targets=[dict(show="巾体展示", claim=s)]) for s in texts]
        task = dict(category="weipin", product="萌睡裤")
        scope = qc._scope(task, current, [3], "sentence", roles)
        self.assertEqual(scope["result_continuation"]["group_indices"], [1, 2, 3])
        self.assertEqual(scope["result_continuation"]["start_s"], 2)
        cues[2]["windows"][0]["sha256"] = "b"
        self.assertNotIn("result_continuation", qc._scope(task, current, [3], "sentence", roles))

    def test_capacity_claim_is_only_a_tail_on_the_same_cut(self):
        texts = ["超能吸", "吸完不反渗", "量再大也能兜得住", "品质好"]
        cuts = [dict(start=0, end=4000000, source_start=0, source_end=4000000, path="a", sha256="a")]
        cues = [dict(index=i+1, text=s, start=i*1000000, end=(i+1)*1000000,
                     windows=qc._windows(cuts, i*1000000, (i+1)*1000000)) for i, s in enumerate(texts)]
        current = dict(script_sha256="script", cuts=cuts, sentences=cues)
        roles = [dict(role=r, visual_targets=[]) for r in ("absorption", "rewet", "absorption", "bridge")]
        self.assertEqual(qc._groups(cues, roles), [[1, 2, 3]])
        scope = qc._scope(dict(category="weipin", product="液体"), current, [3], "sentence", roles)
        self.assertTrue(scope["result_continuation"]["retention"])
        observed = dict(verdict="pass", kind="claim", evidence="visible_action", reason="同片",
                        observed="可见蓝色湿区和未外溢边缘", supported_selling_points=["锁液"],
                        uncovered_selling_points=[], matched_visual_targets=[1],
                        press_s=1., lift_s=1.2, target_result_s=2.2, same_tissue=True, same_pad=True, retained=True)
        self.assertTrue(qc._sentence_valid(observed, scope))
        for change in (dict(same_pad=False), dict(retained=False), dict(same_tissue=False),
                       dict(target_result_s=1.9), dict(evidence="display"), dict(supported_selling_points=[])):
            self.assertFalse(qc._sentence_valid(dict(observed, **change), scope))
        for change in (dict(sha256="b"), dict(source_start=3000000)):
            old = dict(cues[2]["windows"][0])
            cues[2]["windows"][0].update(change)
            self.assertEqual(qc._groups(cues, roles), [[1, 2], [3, 4]])
            cues[2]["windows"][0] = old
        cues[2]["text"] = "再倒水实测量大"
        self.assertEqual(qc._groups(cues, roles), [[1, 2], [3, 4]])

    def test_certification_is_not_an_ingredient_list(self):
        scope = dict(texts=["还通过了医护级别认证"], pad_peel_policy="unrelated")
        v = dict(verdict="pass", kind="display", evidence="readable_label",
                 observed="盒子成分列表", supported_selling_points=[], uncovered_selling_points=[])
        self.assertEqual(qc._sentence_status(v, scope), "FAIL")
        self.assertEqual(qc._sentence_status(dict(v, observed="清晰医护级认证标识"), scope), "PASS")
        self.assertEqual(qc._sentence_status(dict(v, observed="未见医护级认证标志"), scope), "FAIL")

    def test_branded_promotion_needs_stock_and_brand(self):
        scope = dict(texts=["示例品牌萌睡裤这波活动可以看看"], visual_target_protocol="weipin-cut-targets-v2",
                     visual_targets=[dict(show="手捧一叠或整箱展示")])
        value = dict(verdict="pass", kind="cta", evidence="display", observed="双手捧着一排（约5-6包）示例品牌萌睡裤",
                     reason="可见陈列", matched_visual_targets=[1], supported_selling_points=[], uncovered_selling_points=[])
        self.assertTrue(qc._promo_display(value, scope))
        for observed in ("手持一包示例品牌", "捧着一排五包其他品牌", "示例品牌未见整箱"):
            self.assertFalse(qc._promo_display(dict(value, observed=observed), scope))
        self.assertFalse(qc._promo_display(value, dict(scope, texts=["示例品牌萌睡裤买两包送三包"])))
        activity = dict(scope, texts=["做活动时闭眼囤就对了"])
        self.assertTrue(qc._promo_display(dict(value, observed="桌上多包萌睡裤"), activity))
        self.assertFalse(qc._promo_display(dict(value, observed="桌上一包萌睡裤"), activity))

class CurrentEvidenceTests(unittest.TestCase):
    def test_only_a_named_display_or_visible_stock(self):
        scope = dict(texts=["都赶紧去试试示例品牌家的超薄萌睡裤"], product="萌睡裤",
                     visual_target_protocol="weipin-cut-targets-v2",
                     visual_targets=[dict(show="产品名可指向包装", claim="超薄萌睡裤")])
        v = dict(kind="cta", evidence="display", verdict="pass", matched_visual_targets=[1],
                 observed="手指在示例品牌超薄萌睡裤的包装上展示产品名称", reason="可见",
                 supported_selling_points=[], uncovered_selling_points=[])
        self.assertTrue(qc._promo_display(v, scope))
        for text in ("这款真的超薄", "赶紧去试试示例品牌家的超薄萌睡裤吸水能力", "每包20条", "到手20条送一包"):
            self.assertFalse(qc._promo_display(v, dict(scope, texts=[text])))
        self.assertFalse(qc._promo_display(dict(v, observed="撑开裤腰"), scope))
        stock = dict(scope, texts=["这个价格就到手20条"], visual_targets=[dict(show="多包或整箱", claim="到手")])
        observed = dict(v, observed="一整箱萌睡裤，手拿出多包")
        self.assertTrue(qc._promo_display(observed, stock))
        self.assertIn("20条未由陈列直接证实", qc._rule_adjustment(observed, stock)["uncovered_selling_points"])
        for seen in ("一包", "多包", "没有整箱多包萌睡裤", "整箱多包卫生巾", "空箱"):
            self.assertFalse(qc._promo_display(dict(v, observed=seen), stock))
        action = dict(scope, texts=["真的不想再经历半夜出门买安睡裤的尴尬了"],
                      visual_targets=[dict(show="手持产品入画或拆开", claim="安睡裤")])
        self.assertTrue(qc._promo_display(dict(v, kind="experience", observed="手把多包安睡裤放入纸箱"), action))
        self.assertFalse(qc._promo_display(dict(v, kind="experience", observed="多包安睡裤放在纸箱内"), action))

    def test_subjective_price_keeps_counts_and_excludes_explicit_claims(self):
        m = [dict(index=i+1, text=t) for i,t in enumerate(
            ["以前一包好贵我舍不得买", "今天拿下3包12片的示例品牌安睡裤", "看看什么价"])]
        self.assertEqual(catalog_continuity._subjective_offer(m), [1,3])
        for idx, text in ((0,"线下一包20元"),(1,"比上次省了20块"),(2,"你看只要29元"),(2,"看看价格标签")):
            changed = list(m)
            changed[idx] = dict(m[idx], text=text)
            self.assertIsNone(catalog_continuity._subjective_offer(changed))
        self.assertIsNone(catalog_continuity._subjective_offer([dict(m[0], approved_visual="显示金额"),*m[1:]]))
        text = "赶紧薅这款示例品牌萌睡裤的羊毛"
        scope = dict(texts=[text], product="萌睡裤",visual_target_protocol="weipin-cut-targets-v2",
                     visual_targets=[dict(show="整箱或多包",claim=text)])
        v = dict(kind="cta", evidence="display", verdict="pass", matched_visual_targets=[1],
                 observed="手拿起一包示例品牌萌睡裤，展示包装", reason="同款",
                 supported_selling_points=[], uncovered_selling_points=[])
        self.assertTrue(qc._promo_display(v,scope))
        for t in (text+"5包20条",text+"只要30元",text+"试试吸水",text+"整箱"):
            self.assertFalse(qc._promo_display(v,dict(scope,texts=[t])))
        self.assertFalse(qc._promo_display(dict(v,observed="一包静置"),scope))

    def test_separate_runs_each_need_their_own_evidence(self):
        def part(key,start):
            return dict(sha256=key, target_start=start, target_end=start+1, source_start=start, source_end=start+1)
        cues=[dict(index=i+1,text=t,windows=w) for i,(t,w) in enumerate([
            ("纯棉",[part("a",0)]),("轻薄能吸",[part("a",1)]),
            ("不用担心闷",[part("a",2),part("b",3)]),("吸得多",[part("c",4)]),
            ("干得快",[part("c",5)])])]
        roles=[dict(role=r) for r in ("bridge","absorption","absorption","absorption","rewet")]
        self.assertEqual(qc._groups(cues, roles),[[1,2,3],[4,5]])
        cues[3]["windows"][0]["sha256"]="b"
        self.assertEqual(qc._groups(cues, roles),[[1,2,3,4,5]])
        times=[0,1017667,1948667,2944667,3377667,4330188]
        cuts=[dict(target_start=x,target_end=y) for x,y in zip(times,times[1:])]
        scope=dict(kind="group",start=0,end=times[-1],windows=cuts)
        self.assertEqual([qc._window_trim(scope,c,30) for c in cuts],
                         ["trim=end_frame="+str(n) for n in (31,27,30,13,29)])

    def test_pour_clock_disagreement_is_not_an_approval(self):
        answer=dict(same_experiment=True,tissue_outcome="clean",observation="可见",
                    phases=dict(pour=[0,23],absorb=[24,28],press=[29,46],lift=[47,51],result=[52,93]))
        unit=dict(review=dict(verdict="complete",same_experiment=True,tissue_outcome="clean",
                              phases=[dict(kind="pour",end_s=.6),dict(kind="absorb",start_s=.6,end_s=1.)]))
        self.assertTrue(qc._disputed_pour_end(unit, answer))
        self.assertFalse(qc.native.passes(answer,list(range(94))))
        for delta in (dict(same_experiment=False),dict(tissue_outcome="stained"),dict(phases=dict(answer["phases"],absorb=None))):
            self.assertFalse(qc._disputed_pour_end(unit,dict(answer,**delta)))

    def test_candidate_indices_exclude_experiments(self):
        cues=[dict(index=i,text="展示") for i in range(1,7)]
        prompt=catalog_continuity._candidate_prompt(cues,[[3]],cues)
        self.assertIn("[[1,2],[4,5],[4,5,6],[5,6]]",prompt)
    def test_only_read_verified_new_plan_with_identical_context(self):
        client=qc.vision_client
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            task=dict(category="weipin")
            cues=[dict(index=i, text="展示") for i in (1,2,3)]
            current=dict(sentences=cues)
            exp=[[3]]
            old=(catalog_continuity.continuity.EDITORIAL_GROUPS+"\n已按专门实验处理的句号："+json.dumps(exp)
                 +"\n原文："+json.dumps(cues,ensure_ascii=False))
            directory=root/"cache"/("continuity-"+qc._digest([qc.MODEL,old]))
            directory.mkdir(parents=True)
            calls=[]
            async def fake(url,key,body,budget,validator):
                calls.append(body)
                indices=[1] if len(calls)<3 else [1,2]
                value=dict(groups=[dict(indices=indices, action="实际展开")])
                payload={"choices":[{"message":{"content":json.dumps(value)},"finish_reason":"stop"}]}
                return client._parse_response(json.dumps(payload).encode(),200,{},validator)
            with patch.object(client,"_http",side_effect=fake), patch.object(qc,"_settings",
                    return_value={"key":"dummy","endpoint":"https://example.invalid"}), patch.dict(
                        os.environ,JY_SLOT_DIR=str(root/"slots"),JY_MATERIAL_EVIDENCE_DB="",
                        JY_CATALOG_VERIFIED_PLAN_ROOT=str(root/"verified")):
                with self.assertRaisesRegex(ValueError,"SCHEMA_INVALID"):
                    qc._call(directory,"plan",None,old,"text",lambda v:False,json_mode=True)
                ledger=directory/"plan.call.json"
                before=ledger.read_bytes()
                new=catalog_continuity.planned(task,current,exp,root/"verified")
                self.assertEqual(catalog_continuity.planned(task,current,exp,root/"cache",verify=True),new)
                key=next((root/"verified").rglob("plan.request.json"))
                qc._write(key,{**qc._read(key),"prompt":"changed"})
                with self.assertRaisesRegex(ValueError,"CONTINUITY_CANDIDATE_MISMATCH"):
                    catalog_continuity.planned(task,current,exp,root/"cache",verify=True)
                self.assertEqual(before,ledger.read_bytes())
                self.assertEqual(len(calls),3)

    def test_sitting_experience_versus_wet_test_result(self):
        def groups(texts,roles):
            cues = [dict(index=i+1,text=t,windows=[]) for i,t in enumerate(texts)]
            return qc._groups(cues,[dict(role=r) for r in roles])
        line="就是长时间久坐也不会闷热黏腻"
        self.assertEqual(groups(["独特的中凸吸收芯体设计",line,"细心的产品"],
                                ["absorption","absorption","other"]),[])
        for t in [line,"即使坐一整天也不闷热粘腻","久坐不闷热"]:
            self.assertEqual(groups([t],["rewet"]),[])
            self.assertEqual(groups(["倒入蓝色液体",t],["absorption","rewet"]),[[1,2]])
            self.assertEqual(groups([t,"看纸巾反渗"],["absorption","rewet"]),[[1,2]])
        for t in [line+"还不反渗","吸完久坐也不闷","长时间久坐也不闷热吸收力很强","久坐也不会闷热实测"]:
            self.assertEqual(groups([t],["absorption"]),[[1]])
