import unittest

from orchestrator import ai_editor_contract as contract


class PaperClaimsPolicyTests(unittest.TestCase):
    def test_pcs_identifies_sheets_of_the_primary_pack_in_selection_and_final_cut(self):
        from orchestrator.policy import paper_claims

        samples = [101, 109]
        req = {"kind": "quantity", "value": 80, "unit": "抽"}
        base = {"kind": "readable_label", "object_matches": True, "action_frame": 1, "result_frame": 2,
                "result_observed": "主商品包装原帧可读标示"}
        cases = [
            ("棉柔洁面巾\n８０ ＰＣＳ", {}, True),
            ("80pcs", {"result_observed": "棉柔巾包装上清晰印有数量"}, True),
            ("洗脸巾 80PCS", {"object_matches": False}, False),
            ("80PCS", {}, False),
            ("加厚升级 80PCS", {"pcs_scope": "single_sheet_pack"}, True),
            ("洁面巾 80PCS", {"pcs_scope": "unclear"}, False),
            ("洁面巾 附赠80PCS发夹", {"pcs_scope": "single_sheet_pack"}, False),
            ("棉柔巾 8包合装 共80PCS", {}, False),
            ("洁面巾 80PCS（不是80抽）", {}, False),
            ("洁面巾 80PCS，实际仅60张", {}, False),
            ("洁面巾 80抽 100PCS", {}, False),
            ("棉柔巾 80PCS发夹配套", {"pcs_scope": "single_sheet_pack"}, False),
            ("棉柔巾 发夹80PCS", {"pcs_scope": "single_sheet_pack"}, False),
            ("80PCS棉柔巾专用发夹", {"pcs_scope": "single_sheet_pack"}, False),
            ("80PCS洗脸巾防尘盖", {"pcs_scope": "single_sheet_pack"}, False),
            ("BATTERIES 80PCS", {"pcs_scope": "single_sheet_pack"}, False),
            ("加厚升级 80PCS 棉柔洗脸巾", {}, True),
            ("80PCS/抽", {"pcs_scope": "single_sheet_pack"}, True),
            ("棉柔巾 80PCS", {"pcs_scope": "single_sheet_pack",
                              "result_observed": "前景手持单包棉柔巾，包装正面印有80PCS，背景摆放3包同款"}, True),
            ("棉柔巾 80PCS", {"pcs_scope": "single_sheet_pack",
                              "result_observed": "前景手持单包，背景外箱印有80PCS"}, False),
            ("棉柔巾 180PCS", {}, False),
            ("洁面巾 80PCS/箱", {}, False),
            ("抽纸 4×80PCS", {}, False),
            ("洗脸巾 40抽 80PCS", {}, False),
            ("面巾纸 约80PCS", {}, False),
            ("洁面巾 附赠配件80PCS", {}, False),
            ("棉柔巾 60PCS/80PCS", {}, False),
            ("洁面巾 80PCS", {"result_observed": "数量字样来自旁边的另一款商品"}, False),
        ]
        for label, change, expected in cases:
            with self.subTest(label=label, change=change):
                fact = {**base, "label_text": label, **change}
                _, selection = paper_claims.sampled_fact([req], fact, samples, basis="readable_label")
                evidence = {"frames": [[1, i] for i in samples], "facts": [fact]}
                final, _ = paper_claims.output_coverage("一包80抽", evidence, {1: (100, 110)})
                self.assertEqual(bool(selection), expected)
                self.assertEqual(bool(final), expected)
        legacy = {**base, "label_text": "80PCS", "result_observed": "包装上清晰印有80PCS"}
        observation = "手持一包棉柔巾，包装正面清晰印有80PCS。"
        self.assertEqual(paper_claims.sampled_fact([req], legacy, samples, observation=observation)[1], [0])
        self.assertFalse(paper_claims.sampled_fact([req], legacy, samples, observation=observation.replace("80", "60"))[1])
        scoped = {**legacy, "pcs_scope": "single_sheet_pack"}
        for contrary in ("前景手持单包，背景外箱印有80PCS", "前景主商品包装标明每包60张，并非80抽",
                         "前景单包标明80PCS但清楚写着不是80抽", "前景单包包装清楚写着不是80PCS"):
            self.assertFalse(paper_claims.sampled_fact([req], scoped, samples, observation=contrary)[1])
            evidence = {"frames": [[1, i] for i in samples], "facts": [scoped]}
            self.assertFalse(paper_claims.output_coverage("80抽", evidence, {1: (100, 110)}, observed_cut=contrary)[0])
        evidence = {"frames": [[1, i] for i in samples], "facts": [legacy]}
        self.assertFalse(paper_claims.output_coverage("80抽", evidence, {1: (100, 110)}, observed_cut=observation)[0])
        for script in ("80包", "80层"):
            evidence = {"frames": [[1, i] for i in samples], "facts": [{**base, "label_text": "洁面巾 80PCS"}]}
            self.assertFalse(paper_claims.output_coverage(script, evidence, {1: (100, 110)})[0])

    def test_paper_spec_ignores_competitor_and_negated_quantities_without_weakening_own_specs(self):
        from orchestrator.policy import paper_claims

        for text in ("比别人3层的还厚实，", "比别家3层的还厚实，", "比普通2层纸厚实",
                     "现在到手不是一包两包，", "不是两包三包", "不止3包", "不是2包也不是3包"):
            with self.subTest(excluded=text):
                self.assertEqual(paper_claims.requirements(text), [])
        self.assertEqual(
            [f for _, f in paper_claims.requirements("咱家4层比别人3层的还厚实")],
            [{"kind": "quantity", "unit": "层", "value": 4}],
        )
        self.assertEqual(
            [f for _, f in paper_claims.requirements("比别人便宜，到手5大包")],
            [{"kind": "quantity", "unit": "包", "value": 5}],
        )
        self.assertEqual(
            [f for _, f in paper_claims.requirements("不是普通纸，到手5大包")],
            [{"kind": "quantity", "unit": "包", "value": 5}],
        )
        self.assertEqual(
            [f for _, f in paper_claims.requirements("到手足足700抽，")],
            [{"kind": "quantity", "unit": "抽", "value": 700}],
        )

    def test_single_pack_pcs_or_sheets_satisfies_divisible_multi_pack_total_sheets(self):
        from orchestrator.policy import paper_claims

        samples = [101, 109]
        base = {"kind": "readable_label", "object_matches": True, "action_frame": 1, "result_frame": 2,
                "result_observed": "主商品包装原帧可读标示", "pcs_scope": "single_sheet_pack"}
        for script, label, expected in (
            ("到手足足700抽，", "心相印棉柔巾 140PCS", True),
            ("到手足足700抽，", "心相印棉柔巾 140抽", True),
            ("到手400抽", "棉柔洁面巾 80PCS", True),
            ("到手480抽", "棉柔洁面巾 80PCS", True),
            ("到手足足700抽，", "心相印棉柔巾 80PCS", False),
            ("到手800抽", "心相印棉柔巾 140PCS", False),
            ("到手足足700抽，", "心相印棉柔巾 10PCS", False),
            ("一包80抽", "棉柔洁面巾 40PCS", False),
            ("一包140抽", "棉柔洁面巾 70PCS", False),
            ("到手足足700抽，", "心相印棉柔巾 140PCS 实际仅100张", False),
        ):
            with self.subTest(script=script, label=label):
                evidence = {"frames": [[1, i] for i in samples], "facts": [{**base, "label_text": label}]}
                covered, _ = paper_claims.output_coverage(script, evidence, {1: (100, 110)})
                self.assertEqual(bool(covered), expected)

        policy = contract.policy_prompt({"category": "zhipin"}, include_presentation=False)
        self.assertIn("140PCS", policy)
        self.assertIn("擦拭手臂、手背或手部皮肤", policy)

    def test_paper_composition_matches_botanical_wood_fiber_labels_and_rejects_non_subsets(self):
        from orchestrator.policy import paper_claims

        _, plant = paper_claims.requirements("百分百的植物纤维 也不含荧光剂")[0]
        self.assertEqual(plant, {"kind": "composition", "material": "植物纤维", "percent": 100})
        for label, expected in (
            ("加厚\n升级\n80PCS\n棉柔洁面巾\n100%进口\n热带木纤维", True),
            ("主要原料名称：100%进口热带木纤维", True),
            ("心相印牌100%进口木纤维柔巾", True),
            ("100%木源纤维", True),
            ("100%竹纤维", True),
            ("100%棉纤维", True),
            ("100%天然植物纤维", True),
            ("80%进口热带木纤维", False),
            ("75%粘胶纤维、25%莱赛尔纤维", False),
            ("100%聚酯纤维", False),
            ("非100%进口木纤维", False),
            ("约100%进口木纤维", False),
        ):
            with self.subTest(plant_label=label):
                self.assertEqual(
                    paper_claims.confirms(plant, {"kind": "readable_label", "label_text": label}),
                    expected,
                )
        _, cotton = paper_claims.requirements("100%棉纤维")[0]
        self.assertFalse(paper_claims.confirms(cotton, {"kind": "readable_label", "label_text": "100%进口热带木纤维"}))
        self.assertFalse(paper_claims.confirms(cotton, {"kind": "readable_label", "label_text": "100%植物纤维"}))
        _, pulp = paper_claims.requirements("100%原生木浆")[0]
        self.assertFalse(paper_claims.confirms(pulp, {"kind": "readable_label", "label_text": "100%进口热带木纤维"}))

    def test_wet_intact_accepts_negated_damage_and_rejects_actual_damage(self):
        from orchestrator.policy import paper_claims

        base = {"action_observed": "手持湿透的纸巾提起并展开"}
        self.assertTrue(paper_claims.action_result("wet_intact", {**base, "result_observed": "湿纸巾保持完整，未出现破洞或撕裂"}))
        self.assertTrue(paper_claims.action_result("wet_intact", {**base, "result_observed": "纸巾完好，没有出现明显破损"}))
        self.assertFalse(paper_claims.action_result("wet_intact", {**base, "result_observed": "纸巾看似完整，但边缘出现明显破洞"}))
        self.assertFalse(paper_claims.action_result("wet_intact", {**base, "result_observed": "湿纸巾未出现破洞，但已有裂口"}))
