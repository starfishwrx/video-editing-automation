import unittest

from tools.acceptance import catalog_cut_qc as qc


class QuantityVisualTests(unittest.TestCase):
    def scope(self, text, category="weipin", targets=()):
        current = dict(sentences=[dict(text=text, start=0, end=1000000)], script_sha256="fixture",
                       cuts=[dict(start=0, end=1000000, source_start=0, source_end=1000000,
                                  path="sample.mp4", sha256="fixture")])
        roles = [dict(visual_targets=list(targets))]
        return qc._scope(dict(category=category, product="卫生巾"), current, [1], "sentence", roles)

    def test_promotion_matches_only_visible_stock(self):
        for text in ("整整141片", "到手140片", "拍一发144片", "一百四十四片"):
            scope = self.scope(text, targets=[dict(claim=text, show="展示片数标示")])
            self.assertEqual(scope["quantity_modifier"], "promotion")
            self.assertIn("同款整箱", scope["visual_targets"][0]["show"])
            self.assertIn("未测数字", qc._sentence_prompt(scope))
            review = dict(verdict="pass", kind="cta", evidence="visible_action", observed="整箱多包",
                          reason="多包陈列", matched_visual_targets=[1], supported_selling_points=["囤货"],
                          uncovered_selling_points=[text])
            self.assertEqual(qc._sentence_status(review, scope), "PASS")
            self.assertEqual(qc._sentence_status(dict(review, matched_visual_targets=[]), scope), "FAIL")
            self.assertEqual(qc._sentence_status(dict(review, evidence="none"), scope), "FAIL")

    def test_absorption_requires_visual_evidence(self):
        text = "中凸吸收芯体能够吸收20倍液体"
        scope = self.scope(text, targets=[dict(claim=text, show="倒液后吸收")])
        review = dict(verdict="pass", kind="claim", evidence="visible_action", observed="倒液后液体减少",
                      reason="实拍吸收", matched_visual_targets=[1], supported_selling_points=["吸收能力"],
                      uncovered_selling_points=["20倍", "中凸吸收芯体"])
        self.assertEqual(qc._sentence_status(review, scope), "PASS")
        self.assertEqual(qc._sentence_status(dict(review, evidence="display"), scope), "FAIL")
        self.assertEqual(qc._sentence_status(dict(review, verdict="fail"), scope), "FAIL")
        self.assertEqual(self.scope("吸收能力翻两倍")["quantity_modifier"], "absorption")
        self.assertEqual(self.scope("5倍高弹腰围")["quantity_modifier"], "fit")

    def test_strict_claims_and_other_categories(self):
        for text in ("优于新国标", "实测吸收20倍", "每包14片", "4片", "逐片数到140片",
                     "每一片都是百分百纯棉的面层", "一片就够了", "20倍价格"):
            self.assertNotIn("quantity_modifier", self.scope(text))
        self.assertIn("count_four", qc.catalog_points.copy_points("每包4片"))
        self.assertNotIn("count_four", qc.catalog_points.copy_points("144片"))
        self.assertNotIn("quantity_modifier", self.scope("整整141片", "zhipin"))
