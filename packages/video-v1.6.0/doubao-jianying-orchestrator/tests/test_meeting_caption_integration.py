import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import draft_safety


class CaptionIntegrationTests(unittest.TestCase):


    def test_maintained_jyproject_writes_one_native_subtitle_track_and_roundtrips(self):
        editor_root = Path(__file__).resolve().parents[2] / "jianying-editor"
        scripts = str(editor_root / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        from jy_wrapper import JyProject

        cue = {"start_us": 120_000, "end_us": 920_000, "text": "整句口播字幕"}
        expected = {
            "video_segments": 0, "narration_segments": 0, "subtitle_segments": 1,
            "bgm_required": False, "bgm_segments": 0,
            "subtitle_style_required": True, "subtitle_font_size": 8.0,
            "subtitle_bold": True, "subtitle_transform_x": 0.0,
            "subtitle_transform_y": -800 / 960, "subtitle_strip_punctuation": True,
            "native_subtitles_required": True, "subtitle_cues": [cue],
        }
        with tempfile.TemporaryDirectory() as tmp:
            project = JyProject("caption_roundtrip", drafts_root=tmp, overwrite=True)
            project.add_caption_cues([cue], track_name="Subtitles", transform_y=-800 / 960)
            expected['subtitle_layout'] = project._subtitle_layouts
            project.save()
            draft_dir = Path(project.draft_dir)
            document = json.loads((draft_dir / "draft_info.json").read_text(encoding="utf-8"))
            text_tracks = [track for track in document["tracks"] if track.get("type") == "text"]
            self.assertEqual([track["name"] for track in text_tracks], ["Subtitles"])
            self.assertEqual(len(text_tracks[0]["segments"]), 1)
            segment = text_tracks[0]["segments"][0]
            material = next(item for item in document["materials"]["texts"]
                            if item["id"] == segment["material_id"])
            self.assertEqual(material["type"], "subtitle")
            self.assertEqual(json.loads(material["content"])["text"], cue["text"])
            self.assertEqual(segment["target_timerange"], {
                "start": cue["start_us"], "duration": cue["end_us"] - cue["start_us"]})
            self.assertEqual(draft_safety.post_write_validate(draft_dir, expected_tracks=expected), [])

            for mutation, expected_issue in (
                (lambda data, mat, seg: mat.update(type="text"), "未写为原生 subtitle"),
                (lambda data, mat, seg: seg["target_timerange"].update(start=cue["start_us"] + 1),
                 "与口播时间不一致"),
                (lambda data, mat, seg: json.loads(mat["content"]).update(text="错误文本"),
                 "与原文不一致"),
            ):
                corrupted = copy.deepcopy(document)
                track = next(t for t in corrupted["tracks"] if t.get("name") == "Subtitles")
                segment = track["segments"][0]
                material = next(item for item in corrupted["materials"]["texts"]
                                if item["id"] == segment["material_id"])
                if "原文" in expected_issue:
                    content = json.loads(material["content"])
                    content["text"] = "错误文本"
                    material["content"] = json.dumps(content, ensure_ascii=False)
                else:
                    mutation(corrupted, material, segment)
                (draft_dir / "draft_info.json").write_text(
                    json.dumps(corrupted, ensure_ascii=False), encoding="utf-8")
                issues = draft_safety.post_write_validate(draft_dir, expected_tracks=expected)
                self.assertTrue(any(expected_issue in issue for issue in issues), issues)


if __name__ == "__main__":
    unittest.main()
