"""Page retrieval keeps only real candidates and does not certify their claims."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.selection import ai_editor, catalog_editor


def rows():
    # Two real candidates per page and three pages, large enough to exercise
    # the same paginated path as the observed production failures.
    return [{"shot": f"s{i}", "window_s": [0, 2], "unknown": [],
             "overview": "x" * 10000, "prior_uses": [],
             "facts": [{"id": f"s{i}/1", "action": "real observation"}]}
            for i in range(6)]


class CatalogRetrievalPageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def call(self, model):
        with mock.patch.object(ai_editor, "_call", side_effect=model):
            return catalog_editor._menu(rows(), {"lines": []}, self.root)

    def test_page_numbers_map_to_actual_page_candidates(self):
        seen = []

        def model(prompt, path):
            page = json.loads(prompt.rsplit("\n", 1)[-1])
            self.assertEqual([e["n"] for e in page], [1, 2])
            seen.append(path.name)
            return {"picks": [1]}

        selected = self.call(model)
        self.assertEqual([e["fact"]["id"] for e in selected], ["s0/1", "s2/1", "s4/1"])
        self.assertEqual(seen, ["retrieve-0.json", "retrieve-1.json", "retrieve-2.json"])

    def test_invalid_answer_is_repaired_once_then_mapped(self):
        calls = []

        def model(prompt, path):
            calls.append(path.name)
            if path.name == "retrieve-0.json":
                return {"picks": [999]}
            return {"picks": [2]}

        selected = self.call(model)
        self.assertEqual([e["fact"]["id"] for e in selected], ["s1/1", "s3/1", "s5/1"])
        self.assertEqual(calls.count("retrieve-0-retry-1.json"), 1)
        receipt = json.loads((self.root / "retrieve-0.menu-resolution.json").read_text(encoding="utf8"))
        self.assertEqual([x["valid"] for x in receipt["attempts"]], [False, True])
        self.assertIsNone(receipt["fallback"])

    def test_second_invalid_answer_forwards_only_real_page_candidates(self):
        # Actual 160 history returned a mixture of page and foreign IDs.
        recorded_bad_response = {"ids": ["s0001_w001/3", "s0020_w001/2", "s9999_w001/1"]}

        def model(prompt, path):
            if path.name == "retrieve-0.json":
                return recorded_bad_response
            if path.name == "retrieve-0-retry-1.json":
                return {"picks": [True, 999]}
            return {"picks": [1]}

        selected = self.call(model)
        ids = [e["fact"]["id"] for e in selected]
        self.assertEqual(ids, ["s0/1", "s1/1", "s2/1", "s4/1"])
        self.assertNotIn("s9999_w001/1", ids)
        receipt = json.loads((self.root / "retrieve-0.menu-resolution.json").read_text(encoding="utf8"))
        self.assertEqual(receipt["fallback"], "all_real_page_facts")
        self.assertEqual(receipt["ids"], ["s0/1", "s1/1"])
        self.assertEqual(len(receipt["attempts"]), 2)

    def test_prior_wrapper_native_ids_remain_compatible(self):
        def model(prompt, path):
            page = json.loads(prompt.rsplit("\n", 1)[-1])
            return {"ids": [page[-1]["fact"]["id"]]}

        selected = self.call(model)
        self.assertEqual([e["fact"]["id"] for e in selected], ["s1/1", "s3/1", "s5/1"])

    def test_provider_failure_does_not_become_fallback(self):
        model = mock.Mock(side_effect=RuntimeError("vision request failed [BALANCE]"))
        with self.assertRaisesRegex(RuntimeError, "BALANCE"):
            self.call(model)
        self.assertEqual(model.call_count, 1)
        self.assertFalse((self.root / "retrieve-0.menu-resolution.json").exists())


if __name__ == "__main__":
    unittest.main()
