from contextlib import nullcontext
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import ai_editor_contract as contract
from orchestrator.runtime import platform_env, runtime_policy
from orchestrator.vision import source_review
from orchestrator.vision import material_cache


class PaperReviewMediaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="paper review media ")))
        self.directory = self.root / "replay"
        self.cache = self.root / "media cache"
        source = self.root / "synthetic.mp4"
        source.write_bytes(b"Offline source identity; no decoder or API is used")
        self.shot = {"shot_id": "portrait", "video": str(source),
                     "source_start": 0, "source_end": 6}
        self.frame = self.root / "portrait frame.jpg"
        image = Image.new("RGB", (180, 320), (240, 240, 240))
        draw = ImageDraw.Draw(image)
        draw.rectangle((60, 130, 119, 189), fill=(255, 0, 0))
        draw.rectangle((0, 0, 19, 19), fill=(0, 255, 0))
        draw.rectangle((160, 300, 179, 319), fill=(0, 0, 255))
        image.save(self.frame, quality=95)
        self.frames = [{"path": str(self.frame), "timestamp": n / 3} for n in range(16)]
        self.ffmpeg = platform_env.find_ffmpeg()[0]
        self.patch(material_cache, "cache_root", return_value=self.cache)
        self.patch(platform_env, "find_ffmpeg", return_value=("unused-ffmpeg", "unused-ffprobe"))
        self.patch(runtime_policy, "media_slot",
                   side_effect=lambda **kwargs: nullcontext(SimpleNamespace(acquired=True)))
        self.real_frame_cache = material_cache.cached_frames
        self.frame_cache = self.patch(material_cache, "cached_frames", side_effect=self.prepared_frames)

    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def prepared_frames(self, shot, directory, prepare, *, protocol):
        self.assertEqual(shot, self.shot)
        self.assertEqual(directory, self.directory)
        self.assertTrue(protocol.startswith("candidate-even-window-16-v1:decoded-source-pts-v1:"))
        return self.frames

    def marker_ratio(self, path):
        with Image.open(path) as image:
            crop = image.convert("RGB").crop((0, 0, 270, 480))
            points = [(x, y) for y in range(crop.height) for x in range(crop.width)
                      if (lambda p: p[0] > 180 and p[1] < 70 and p[2] < 70)(crop.getpixel((x, y)))]
            self.assertTrue(points, "The actual source marker must remain visible")
            width = max(x for x, _ in points) - min(x for x, _ in points) + 1
            height = max(y for _, y in points) - min(y for _, y in points) + 1
            return width / height

    def assert_portrait_pixels(self, sheet):
        with Image.open(sheet) as image:
            self.assertEqual(image.size, (1080, 2056))
            pixels = image.convert("RGB")
            green = pixels.getpixel((10, 10))
            blue = pixels.getpixel((260, 470))
            self.assertGreater(green[1], green[0] + 100)
            self.assertGreater(blue[2], blue[0] + 100)
        self.assertAlmostEqual(self.marker_ratio(sheet), 1, delta=.03)

    def test_cold_and_cached_pixels_keep_bound_analysis_and_detect_source_replacement(self):
        from orchestrator.media import action_frames
        from orchestrator.vision import evidence_store
        source = Path(self.shot["video"])
        self.shot["prepared_source_sha256"] = contract.file_sha256(source)
        original = dict(self.shot)
        def extract(_source, times, start, end, directory, **kwargs):
            frames = []
            for i, timestamp in enumerate(times):
                target = directory / f"{i}.jpg"
                shutil.copyfile(self.frame, target)
                frames.append({"timestamp": timestamp, "path": str(target)})
            return frames
        self.frame_cache.side_effect = self.real_frame_cache
        with mock.patch.object(evidence_store, "database", return_value=None), \
                mock.patch.object(action_frames, "sample_window", side_effect=extract) as decode:
            cold = source_review.sample_window(self.shot, self.directory)
            hot = source_review.sample_window(self.shot, self.directory)
            self.assertEqual(cold["sheet"], hot["sheet"])
            self.assertEqual(decode.call_count, 1)
            self.assertEqual(self.shot, original)
            source.write_bytes(b"different content at the same path")
            with self.assertRaisesRegex(ValueError, "SOURCE_CHANGED"):
                source_review.sample_window(self.shot, self.directory)
            self.assertEqual(self.shot, original)

    def test_pillow_fallback_preserves_portrait_marker_geometry(self):
        with mock.patch.dict(sys.modules, {"cv2": None}):
            media = source_review.sample_window(self.shot, self.directory)
        self.assert_portrait_pixels(media["sheet"])

    def test_ffmpeg_fallback_preserves_portrait_marker_geometry(self):
        if not self.ffmpeg or not (Path(self.ffmpeg).is_file() or shutil.which(str(self.ffmpeg))):
            self.skipTest("No local ffmpeg binary for the dependency-free fallback")
        with mock.patch.dict(sys.modules, {"cv2": None, "PIL": None}), \
                mock.patch.object(platform_env, "find_ffmpeg", return_value=(self.ffmpeg, None)):
            media = source_review.sample_window(self.shot, self.directory)
        self.assert_portrait_pixels(media["sheet"])

    def test_fitted_landscape_frame_is_padded_without_cropping_or_stretching(self):
        image = Image.new("RGB", (320, 180), (240, 240, 240))
        ImageDraw.Draw(image).rectangle((130, 60, 189, 119), fill=(255, 0, 0))
        image.save(self.frame, quality=95)
        media = source_review.sample_window(self.shot, self.directory)
        self.assertAlmostEqual(self.marker_ratio(media["sheet"]), 1, delta=.04)
        with Image.open(media["sheet"]) as sheet:
            pixels = sheet.convert("RGB")
            self.assertLess(max(pixels.getpixel((135, 100))), 40)
            self.assertGreater(min(pixels.getpixel((10, 170))), 200)
            self.assertLess(max(pixels.getpixel((135, 380))), 40)


if __name__ == "__main__":
    unittest.main()
