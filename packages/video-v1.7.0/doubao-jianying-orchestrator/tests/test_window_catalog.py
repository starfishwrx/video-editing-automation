import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import ai_editor_contract as contract
from orchestrator.vision import source_review
from orchestrator.vision import source_library, window_catalog


class WindowCatalogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.video = self.root / "source.mp4"
        self.video.write_bytes(b"isolated-media-fixture")
        self.shot = {"shot_id": "s", "video": str(self.video), "source_start": 0, "source_end": 6}
        self.raw = {"sources": [str(self.video)], "shots": [self.shot]}
        self.manifest = {"product": "test", "segments": [{"text": "抬起包装", "audio_duration_us": 1200000}]}
        self.fact = {"first": 1, "last": 2, "view": "正面包装", "before": "手放在桌上",
                     "action": "手抬起包装", "after": "包装离开桌面", "continuity": "包装持续可见",
                     "limits": "", "label": "", "confidence": .9}
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"JY_VISION_CACHE_DIR": str(self.root/"cache")}).start()
        mock.patch.object(window_catalog.evidence_store, "identity", side_effect=contract.file_sha256).start()

    def ingest(self, *, unknown=False):
        data = {"facts": [] if unknown else [self.fact], "unknown": "遮挡" if unknown else ""}
        view = {"sheet": self.root/"fixture.jpg", "times": [1.5, 1.7, 2.1]}
        with mock.patch.object(source_review, "sample_window", return_value=view) as media, \
                mock.patch.object(source_review, "observe", return_value=data) as calls:
            table = window_catalog.publish(self.raw, self.root/"one", {"product": "test"})
            again = window_catalog.publish(self.raw, self.root/"two", {"product": "test"})
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(media.call_count, 1)
        self.assertNotIn("抬起包装", calls.call_args.args[0])
        self.assertEqual(table, again)
        return table


    def test_cross_job_source_library_reuses_equal_bytes_without_vision(self):
        table = self.ingest()
        sha = contract.file_sha256(self.video)
        library = self.root / "library"
        source_library.save(library, sha, 6_000_000, table["shots"])
        renamed = self.root / "renamed.mp4"
        renamed.write_bytes(self.video.read_bytes())
        shot = {**self.shot, "video": str(renamed), "shot_id": "new-window"}
        with mock.patch.dict(os.environ, {"JY_SOURCE_LIBRARY": str(library)}), \
                mock.patch.object(source_review, "sample_window", side_effect=AssertionError), \
                mock.patch.object(source_review, "observe", side_effect=AssertionError):
            row = window_catalog._observe(shot, self.root / "other-job-cache", {})
            self.assertEqual(row["facts"], table["shots"][0]["facts"])
            self.assertEqual(row["shot_id"], "new-window")
            self.assertEqual(row["video"], str(renamed.resolve()))
            self.assertIsNone(source_library.lookup(sha, 0, 6_000_001))
            self.assertIsNone(source_library.lookup("0" * 64, 0, 1))
            location = library / "sources" / sha[:2] / (sha + ".json")
            corrupt = json.loads(location.read_text(encoding="utf-8"))
            corrupt["shots"][0]["facts"][0]["action"] = "different"
            location.write_text(json.dumps(corrupt), encoding="utf-8")
            self.assertIsNone(source_library.lookup(sha, 0, 6_000_000))


    def test_unknown_retained_and_gap_is_explicit(self):
        table = self.ingest(unknown=True)
        self.assertEqual(len(table["shots"]), 1)
        self.assertEqual(table["shots"][0]["facts"], [])
        self.assertTrue(table["shots"][0]["unknown"])

    def test_modified_observations_invalidate_the_catalog(self):
        table = self.ingest()
        window_catalog.validate(table)
        table["shots"][0]["facts"][0]["after"] = "商品未变形"
        with self.assertRaisesRegex(ValueError, "CATALOG_CHANGED"):
            window_catalog.validate(table)

    def test_zoom_supersedes_unresolved_coarse_claim_and_label_requires_same_frame(self):
        self.shot["text_agreed"] = ["十包"]
        def frames(shot, *_args, **_kwargs):
            times = [1., 2., 3.] if shot["source_start"] == 0 else [1., 1.5, 2.]
            return {"times": times, "sheet": self.root/"sheet.jpg", "frames": [{"path": str(self.root/f"{t}.jpg")} for t in times]}
        def answer(prompt, path, sheet):
            if path.name.startswith("label-"):
                self.assertEqual(sheet.name, "1.5.jpg")
                return {"text": []}
            if "detail" in path.name:
                return {"facts": [{**self.fact, "action": "手抚平纸面", "label": "十包"}], "unknown": "施力不清"}
            return {"facts": [self.fact], "unknown": "", "inspect": [{"first": 1, "last": 2}]}
        with mock.patch.object(source_review, "sample_window", side_effect=frames), mock.patch.object(source_review, "observe", side_effect=answer):
            table = window_catalog.publish(self.raw, self.root/"zoom", {"product": "test"})
        window_catalog.validate(table)
        self.assertEqual([(f["action"], f["label"]) for f in table["shots"][0]["facts"]], [("手抚平纸面", "")])
        self.assertTrue(table["shots"][0]["unknown"])
