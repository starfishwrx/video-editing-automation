import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.acceptance import catalog_decision_qc as decision


class CatalogDecisionQcTest(unittest.TestCase):
    def test_group_checks_each_sentence_and_visible_experiment_stages(self):
        checks = decision.questions({"kind": "group", "indices": [7, 8],
                                     "texts": ["吸收速度快", "不反渗"]})
        self.assertEqual(set(checks), {"sentence_7", "sentence_8", *decision.PHASES})
        self.assertIn("不反渗", checks["sentence_8"]["instructions"])
        self.assertIn("手掌直接压不算", checks["press"]["instructions"])

    @patch.object(decision.requests, "post")
    def test_uses_systemone_and_keeps_typed_answer(self, post):
        checks = decision.questions({"kind": "sentence", "indices": [1], "texts": ["看看这款"]})
        response = {"model": "decision-model", "answers": {"sentence_1": {
            "type": "choice", "choice": "direct",
            "probabilities": {"direct": .8, "degraded": .1, "insufficient": .05, "mismatch": .05},
        }}}
        post.return_value = Mock(**{"json.return_value": response})
        with tempfile.TemporaryDirectory() as directory:
            frame = Path(directory) / "frames.jpg"
            frame.write_bytes(b"test-frame")
            result = decision._call({"endpoint": "https://example.invalid/v1", "key": "dummy"}, frame, checks)
        self.assertEqual(result, response)
        self.assertEqual(post.call_args.args[0], "https://example.invalid/v1/systemone")
        self.assertTrue(post.call_args.kwargs["json"]["image"]["url"].startswith("data:image/jpeg;base64,"))

    @patch.object(decision.requests, "post")
    def test_rejects_wrong_model_or_missing_answers(self, post):
        with tempfile.TemporaryDirectory() as directory:
            frame = Path(directory) / "frames.jpg"
            frame.write_bytes(b"test-frame")
            for result in ({"model": "unexpected", "answers": {"press": {}}},
                           {"model": "decision-model", "answers": {}}):
                post.return_value = Mock(**{"json.return_value": result})
                with self.assertRaisesRegex(ValueError, "MODEL_OR_ANSWER_SET_MISMATCH"):
                    decision._call({"endpoint": "https://example.invalid/v1", "key": "dummy"},
                                   frame, {"press": {"type": "noul"}})
