"""Synthetic shots and isolated local observations for the vision and cache tests."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from orchestrator import vision_analyzer

SHOT_ID = "source_001_shot_001"


def first_pass(**overrides) -> str:
    row = {
        "shot_id": SHOT_ID,
        "description": "单手从挂钩上的包装抽出一张，盒口留出下一张的头",
        "visual_tags": ["挂钩", "单手抽取"], "evidence_tags": ["单手抽出一张"],
        "action_complete": True, "head_waste": 0.0, "tail_waste": 0.1,
        "evidence_time": 7.4, "evidence_intervals": [{"start": 6.0, "end": 8.0}],
        "action_segments": [{"start": 6.0, "end": 7.8, "action": "单手抽出一张",
                             "result": "盒口留出下一张的头"}],
        "text_tiles": [3], "confidence": 0.8, "action": "抽出", "object": "湿厕纸",
        "result": "留出下一张的头", "role": "usage_demo", "evidence_strength": "B",
        "action_phase": "perform", "setup_id": "wall_hook", "has_subject": True,
        "readable_claims": ["80抽", "0酒精"], "pointing_to_text": False,
        "pointing_action": "", "gesture": "",
    }
    row.update(overrides)
    return json.dumps({"shots": [row]}, ensure_ascii=False)


def text_response(claims: list[str]) -> tuple[bool, str]:
    return True, json.dumps({"shot_id": SHOT_ID, "readable_claims": claims,
                             "pointed_text": []}, ensure_ascii=False)


class VisionFixture(unittest.TestCase):
    timestamps = (1.0, 4.0, 7.4)
    video_name = "IMG_0001.MOV"

    def setUp(self):
        from PIL import Image

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.video = self.root / self.video_name
        self.video.write_bytes(b"source")
        self.frames = []
        for i, t in enumerate(self.timestamps, 1):
            path = self.root / f"f{i}.jpg"
            Image.new("RGB", (108, 192), (40 * i, 80, 120)).save(path)
            self.frames.append({"path": str(path), "timestamp": t, "suffix": f"t{i}"})
        self.manifest = {"category": "纸品", "product": "纯水湿厕纸", "product_id": "p41"}
        self.report = self.root / "task" / "report"
        self.enterContext(mock.patch.dict(os.environ, {
            "JY_VISION_CACHE_DIR": str(self.root / "cache"),
            "JY_VISION_TEXT_PASS": "1",
            "JY_VISION_TEXT_MIN_SHOTS": "1",
        }))

    def _shot(self) -> dict:
        return {"shot_id": SHOT_ID, "video": str(self.video), "source_start": 0.0,
                "source_end": 9.4, "frame_exists": True, "status": "pending_analysis",
                "description": ""}

    def observe(self, analysis: dict, responses: list, manifest: dict | None = None):
        prompts: list[str] = []

        def fake(sheet, prompt, *_a, on_attempt=None, **_kw):
            prompts.append(prompt)
            if on_attempt is not None:
                on_attempt(1, 1, "")
            if not responses:
                raise TimeoutError("build killed mid text pass")
            return responses.pop(0)

        with mock.patch.object(vision_analyzer, "_sample_frames", return_value=self.frames), \
                mock.patch.object(vision_analyzer, "_run_vision_with_retry", side_effect=fake):
            result = vision_analyzer.enrich_with_vision(
                manifest or self.manifest, analysis, self.report)
        return result, prompts

    def _cache(self) -> dict:
        path = self.root / "cache" / "material_vision.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
