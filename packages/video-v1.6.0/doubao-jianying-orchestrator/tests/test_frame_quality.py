from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import frame_quality, vision_analyzer  # noqa: E402


def _save(path: Path, color, size=(160, 90), blur: bool = False) -> Path:
    image = Image.new("RGB", size, color)
    if blur:
        image = image.filter(ImageFilter.GaussianBlur(radius=12))
    image.save(path, quality=95)
    return path


def _textured(path: Path, size=(160, 90)) -> Path:
    image = Image.new("RGB", size, (40, 40, 40))
    draw = ImageDraw.Draw(image)
    for x in range(0, size[0], 4):
        draw.line([(x, 0), (x, size[1])], fill=(220, 220, 220))
    for y in range(0, size[1], 4):
        draw.line([(0, y), (size[0], y)], fill=(180, 180, 180))
    image.save(path, quality=95)
    return path


class QcFrameRecoveryTests(unittest.TestCase):
    def test_last_regular_sample_retries_with_true_timestamp(self):
        from orchestrator import draft_visual_qc
        with mock.patch.object(draft_visual_qc, "_resume_frame", side_effect=[(False, "eof"), (True, "")]) as extract:
            ok, error, actual = draft_visual_qc._resume_sample_frame(
                "ffmpeg", Path("source"), 1.64, Path("frame"), source_start=0.3, suffix="p1_t7")
        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertAlmostEqual(actual, 1.60)
        self.assertAlmostEqual(extract.call_args.args[2], actual)

    def test_evidence_frame_never_shifts_to_invent_proof(self):
        from orchestrator import draft_visual_qc
        with mock.patch.object(draft_visual_qc, "_resume_frame", return_value=(False, "eof")) as extract:
            ok, _, actual = draft_visual_qc._resume_sample_frame(
                "ffmpeg", Path("source"), 1.64, Path("frame"), source_start=0.3, suffix="p1_ev0_result")
        self.assertFalse(ok)
        self.assertAlmostEqual(actual, 1.64)
        extract.assert_called_once()


class UnicodeContactSheetTests(unittest.TestCase):
    def test_chinese_frame_and_output_paths_are_readable(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "东方纸上"
            root.mkdir()
            frame = _save(root / "亲肤画面.jpg", (50, 100, 200))
            for fit in (False, True):
                output = root / ("质量检查贴合.jpg" if fit else "质量检查.jpg")
                self.assertTrue(vision_analyzer._write_sheet(
                    [{"path": str(frame), "label": "S01"}], output,
                    columns=1, tile_width=160, tile_height=124, fit=fit))
                with Image.open(output) as result:
                    red, green, blue = result.convert("RGB").getpixel((80, 45))
                    self.assertGreater(blue, red + 70)
                    self.assertGreater(blue, green + 50)


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="fq_score_")))

    def test_black_overexposed_flat_blurry_and_sharp(self):
        black = frame_quality.score(_save(self.root / "black.jpg", (0, 0, 0)))
        white = frame_quality.score(_save(self.root / "white.jpg", (255, 255, 255)))
        flat = frame_quality.score(_save(self.root / "flat.jpg", (128, 128, 128)))
        blur_path = self.root / "blur.jpg"
        image = Image.new("RGB", (160, 90), (0, 0, 0))
        draw = ImageDraw.Draw(image)
        for x in range(0, 160, 16):
            for y in range(0, 90, 16):
                if ((x // 16) + (y // 16)) % 2 == 0:
                    draw.rectangle([x, y, x + 15, y + 15], fill=(255, 255, 255))
        image = image.filter(ImageFilter.GaussianBlur(radius=8))
        image.save(blur_path, quality=95)
        soft = frame_quality.score(blur_path)
        sharp = frame_quality.score(_textured(self.root / "sharp.jpg"))
        self.assertEqual(black["reject_reason"], "black")
        self.assertEqual(white["reject_reason"], "overexposed")
        self.assertEqual(flat["reject_reason"], "flat")
        self.assertEqual(soft["reject_reason"], "")
        self.assertTrue(soft.get("soft_blur"))
        self.assertEqual(sharp["reject_reason"], "")
        self.assertTrue(sharp["ok"])
        self.assertGreater(sharp["sharpness"], soft["sharpness"])


class VisionWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fq_vision_")
        self.root = Path(self.tmp.name)
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith("JY_VISION_") and k != "JY_FRAME_QUALITY"}
        clean["JY_FRAME_QUALITY"] = "1"
        self.env = mock.patch.dict(os.environ, clean, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_cache_key_changes_with_quality_protocol(self):
        video = self.root / "clip.mp4"
        video.write_bytes(b"fake")
        shot = {"video": str(video), "source_start": 0.0, "source_end": 3.0}
        manifest = {"product": "demo"}
        key_on = vision_analyzer._vision_cache_key(manifest, shot)
        os.environ["JY_FRAME_QUALITY"] = "0"
        key_off = vision_analyzer._vision_cache_key(manifest, shot)
        self.assertNotEqual(key_on, key_off)

    def test_sample_frames_drops_all_hard_rejected(self):
        video = self.root / "clip.mp4"
        video.write_bytes(b"x")
        frame_dir = self.root / "frames"
        frame_dir.mkdir()

        def extract(path, timestamp, output, ffmpeg=None):
            _save(Path(output), (0, 0, 0))
            return True

        def extract_batch(path, requests, ffmpeg=None):
            return [extract(path, ts, out, ffmpeg=ffmpeg) for ts, out in requests]

        shot = {"shot_id": "s1", "video": str(video),
                "source_start": 0.0, "source_end": 3.0}
        with mock.patch("orchestrator.shot_analyzer.extract_frame", side_effect=extract), \
             mock.patch("orchestrator.shot_analyzer.extract_frames_batch",
                        side_effect=extract_batch):
            frames = vision_analyzer._sample_frames(shot, frame_dir, ffmpeg=None)
        self.assertEqual(frames, [])
        self.assertTrue(any(frame_dir.glob("*.jpg")))

    def test_sample_frames_records_quality_and_uses_actual_timestamp(self):
        video = self.root / "clip.mp4"
        video.write_bytes(b"x")
        frame_dir = self.root / "frames"
        frame_dir.mkdir()
        sharp = self.root / "sharp.jpg"
        _textured(sharp)

        def extract(path, timestamp, output, ffmpeg=None):
            Image.open(sharp).save(output)
            return True

        shot = {"shot_id": "s1", "video": str(video),
                "source_start": 0.0, "source_end": 3.0}
        with mock.patch("orchestrator.shot_analyzer.extract_frame", side_effect=extract):
            frames = vision_analyzer._sample_frames(shot, frame_dir, ffmpeg=None)
        self.assertGreaterEqual(len(frames), 2)
        self.assertTrue(all("quality" in f for f in frames))
        self.assertTrue(all(0.0 <= f["timestamp"] <= 3.0 for f in frames))


if __name__ == "__main__":
    unittest.main()
