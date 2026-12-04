"""An explicit operator hook direction is scoped and does not skip visual QC."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.policy import sentence_visuals
from orchestrator.selection import catalog_editor


class SentenceVisualHookTest(unittest.TestCase):
    def setUp(self):
        self.text = "19块9就能带走50片的棉面日用，"
        self.script = "引子。" + self.text + "下一句。"
        self.approval = {
            "task_id": "task-160", "product": "商品甲",
            "script_sha256": sentence_visuals.script_digest(self.script),
            "index": 8, "text": self.text, "mode": "display",
            "sentence_kind": "hook", "show": "同款商品包装清晰可辨", "source": "用户确认",
        }
        self.manifest = {"task_id": "task-160", "product": "商品甲", "full_script": self.script,
                         "sentence_visual_approvals": [self.approval]}

    def test_bound_scope_is_required_and_invalid_role_fails_closed(self):
        self.assertEqual(sentence_visuals.approved(self.manifest, 8, self.text), self.approval)
        for key, value in (("task_id", "other"), ("product", "商品乙"),
                           ("full_script", self.script + "改")):
            self.assertIsNone(sentence_visuals.approved({**self.manifest, key: value}, 8, self.text))
        self.assertIsNone(sentence_visuals.approved(self.manifest, 7, self.text))
        self.assertIsNone(sentence_visuals.approved(self.manifest, 8, self.text + "改"))
        for change in ({"sentence_kind": "selling_point"}, {"sentence_kind": None}, {"mode": "absorption"}):
            with self.assertRaisesRegex(ValueError, "SENTENCE_VISUAL_APPROVAL_INVALID"):
                sentence_visuals.approved({**self.manifest, "sentence_visual_approvals": [
                    {**self.approval, **change}]}, 8, self.text)
        with self.assertRaisesRegex(ValueError, "AMBIGUOUS"):
            sentence_visuals.approved({**self.manifest, "sentence_visual_approvals": [
                self.approval, self.approval]}, 8, self.text)

    def test_brief_overrides_only_approved_row_and_records_original_decision(self):
        lines = [
            {"index": 8, "text": self.text, "audio_us": 2780396,
             "approved_visual": sentence_visuals.approved(self.manifest, 8, self.text)},
            {"index": 9, "text": "采用棉柔表层", "audio_us": 900000, "approved_visual": None},
        ]
        brief = {"lines": [
            {"index": 8, "kind": "selling_point", "claims": ["19块9就能带走50片的棉面日用"]},
            {"index": 9, "kind": "selling_point", "claims": ["棉柔表层"]},
        ]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(catalog_editor.ai_editor, "_call") as call:
            result = catalog_editor._brief_lines(brief, lines, Path(tmp))
            call.assert_not_called()
            self.assertEqual(result[0], {"index": 8, "kind": "hook", "claims": []})
            self.assertEqual(result[1], brief["lines"][1])
            receipt = json.loads((Path(tmp) / "script-resolved.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["normalized"][0]["previous"], [brief["lines"][0]])
            self.assertEqual(receipt["normalized"][0]["approval"], self.approval)
            self.assertEqual(lines[0]["text"], self.text)
            self.assertEqual(lines[0]["audio_us"], 2780396)
        # A script mismatch must not make the model's original selling point disappear.
        lines[0]["approved_visual"] = sentence_visuals.approved({**self.manifest, "full_script": "另一稿"}, 8, self.text)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(catalog_editor._brief_lines(brief, lines, Path(tmp))[0], brief["lines"][0])

    def test_display_still_requires_real_in_window_visual_evidence(self):
        row = {"kind": "selling_point", "selling_points": [{"id": "p1", "text": self.text}]}
        sentence_visuals.apply_to_sentence(row, self.approval)
        self.assertEqual(row["kind"], "hook")
        self.assertEqual(row["selling_points"], [])
        self.assertEqual(row["approved_visual"], self.approval)
        observed = {"approval": self.approval, "state": "visible", "main_product": True,
                    "observation": "手持同款包装正面", "cited_frames": [[8, 120]]}
        cuts = {8: (100, 200)}
        self.assertTrue(sentence_visuals.presentation_visible(self.approval, observed, cuts, "看清商品包装"))
        self.assertFalse(sentence_visuals.presentation_visible(self.approval,
            {**observed, "main_product": False}, cuts, "看清商品包装"))
        self.assertFalse(sentence_visuals.presentation_visible(self.approval,
            {**observed, "cited_frames": [[8, 200]]}, cuts, "看清商品包装"))
        self.assertFalse(sentence_visuals.presentation_visible(self.approval, observed, cuts, "没有看到商品包装"))
        legacy = {k: v for k, v in self.approval.items() if k != "sentence_kind"}
        sentence_visuals.apply_to_sentence(row, legacy)
        self.assertEqual(row["kind"], "selling_point")
        self.assertEqual(row["selling_points"], [{"id": "approved_visual", "text": legacy["show"]}])


if __name__ == "__main__":
    unittest.main()
