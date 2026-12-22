# -*- coding: utf-8 -*-
import sys
import unittest

from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


from orchestrator import timing_contract as tc  # noqa: E402
from orchestrator import shot_analyzer  # noqa: E402

US = tc.US


def _fake_pymediainfo(video_ms=None, have_video=True):
    import types

    class _MediaInfo:
        video_tracks = [] if not have_video else [
            types.SimpleNamespace(duration=video_ms)]

    module = types.ModuleType("pymediainfo")

    class MediaInfo:
        @staticmethod
        def parse(path, **kwargs):
            return _MediaInfo()

    module.MediaInfo = MediaInfo
    return module


class VoiceClipSourceStartGuardTests(unittest.TestCase):
    def test_negative_source_start_rejected_before_tts_call(self):
        from orchestrator import voice_tts
        with self.assertRaises(ValueError):
            voice_tts.generate_batch(
                [{"text": "测试", "source_start": -0.5}], Path("/tmp/nonexistent_tts"))
        with self.assertRaises(ValueError):
            voice_tts.generate_batch(
                [{"text": "测试", "source_start_us": -1}], Path("/tmp/nonexistent_tts"))


class VoiceLockTests(unittest.TestCase):
    def test_default_voice_is_locked_once(self):
        from orchestrator import voice_catalog as vc
        for label in (None, "默认"):
            with self.subTest(label=label):
                manifest = {}
                preset = vc.resolve_voice_once(label, manifest=manifest, persist=True)
                self.assertEqual(manifest[vc.VOICE_LOCKED_FROM_KEY], "default")
                self.assertTrue(manifest[vc.VOICE_LOCKED_KEY])
                self.assertEqual(vc.resolve_voice_once(manifest=manifest, persist=True).key, preset.key)

    def test_recommendation_is_locked_into_manifest(self):
        from orchestrator import voice_catalog as vc
        m = {}
        preset = vc.resolve_voice_once(script="悬挂式抽纸 HelloKitty 联名 湿水不破",
                                       manifest=m, persist=True)
        self.assertTrue(m.get(vc.VOICE_LOCK_KEY))
        self.assertIn(m[vc.VOICE_LOCKED_FROM_KEY], ("recommended", "default"))
        self.assertEqual(preset.sami, vc.resolve_voice(m[vc.VOICE_LOCK_KEY]).sami)

    def test_operator_label_is_preserved_verbatim(self):
        from orchestrator import voice_catalog as vc
        m = {}
        vc.resolve_voice_once("male_energetic1.6倍速", manifest=m, persist=True)
        self.assertEqual(m[vc.VOICE_LOCK_KEY], "male_energetic1.6倍速")


class TtsCacheKeyTests(unittest.TestCase):
    def test_tts_cache_is_stable_and_separates_audio_inputs(self):
        from orchestrator.voice_tts import _cache_name

        key = _cache_name("文案", "zh_male_huoli", pipeline="1")
        self.assertTrue(key.startswith("tts_") and key.endswith(".ogg"))
        self.assertEqual(key, _cache_name("文案", "zh_male_huoli", pipeline="1"))
        self.assertNotEqual(key, _cache_name("文案", "zh_male_huoli", pipeline="2"))
        self.assertNotEqual(key, _cache_name("文案", "zh_male_huoli", pipeline="1", provider="edge"))


class MaterialDurationProbeTests(unittest.TestCase):
    def test_parallel_sources_keep_the_legacy_writer_duration(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        library = _fake_pymediainfo(video_ms=5303)
        parse = library.MediaInfo.parse
        busy = threading.Lock()
        start = threading.Barrier(4)

        def parse_one(path, **kwargs):
            if not busy.acquire(blocking=False):
                raise ValueError("overlapping library options")
            try:
                time.sleep(.02)
                return parse(path, **kwargs)
            finally:
                busy.release()

        def probe(index):
            start.wait(5)
            return tc.probe_material_duration_us(f"{index}.mov", ffprobe="ffprobe")

        with mock.patch.dict(sys.modules, {"pymediainfo": library}), \
                mock.patch.object(library.MediaInfo, "parse", side_effect=parse_one), \
                mock.patch.object(tc.subprocess, "run", return_value=mock.Mock(stdout="5.303333")), \
                ThreadPoolExecutor(4) as pool:
            results = list(pool.map(probe, range(4)))
        self.assertEqual([r["duration_us"] for r in results], [5_303_000] * 4)

    def test_pymediainfo_video_track_is_the_truth(self):
        """4.984s 视频轨一期到位，与容器 4.99 无关；来源/置信度必须如实带出。"""
        fake = _fake_pymediainfo(video_ms=4984)
        with mock.patch.dict(sys.modules, {"pymediainfo": fake}):
            got = tc.probe_material_duration_us(r"\\nas\a.MOV", ffprobe=None, ffmpeg=None)
        self.assertEqual(got["duration_us"], 4_984_000)
        self.assertEqual(got["source"], "pymediainfo_video_track")
        self.assertEqual(got["confidence"], tc.PROBE_CONFIDENCE_HIGH)

    def test_both_video_writers_use_the_smaller_measured_bound(self):
        for mediainfo_ms, stream_s, expected, source in (
                (4167, "4.166667", 4_166_667, "ffprobe_video_stream"),
                (4166, "4.166667", 4_166_000, "pymediainfo_video_track")):
            with self.subTest(source=source), \
                    mock.patch.dict(sys.modules, {"pymediainfo": _fake_pymediainfo(video_ms=mediainfo_ms)}), \
                    mock.patch.object(tc.subprocess, "run", return_value=mock.Mock(stdout=stream_s)):
                got = tc.probe_material_duration_us("source.mp4", ffprobe="ffprobe")
            self.assertEqual(got, {"duration_us": expected, "source": source, "confidence": "HIGH"})

    def test_missing_or_nonfinite_stream_duration_cannot_certify_metadata_alone(self):
        for duration in ("", "inf"):
            with self.subTest(duration=duration), \
                    mock.patch.dict(sys.modules, {"pymediainfo": _fake_pymediainfo(video_ms=4167)}), \
                    mock.patch.object(tc.subprocess, "run", return_value=mock.Mock(stdout=duration)):
                got = tc.probe_material_duration_us("source.mp4", ffprobe="ffprobe")
                self.assertEqual(got["confidence"], "LOW")
                self.assertEqual(got["duration_us"], 4_167_000)

    def test_ffprobe_video_stream_fallback_truncates(self):
        """无 pymediainfo 时退 ffprobe v:0：4.983333s → 4983333µs（截断），HIGH。"""
        fake = _fake_pymediainfo(video_ms=None, have_video=False)
        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            if "-select_streams" in cmd:
                return mock.Mock(stdout="4.983333\n", stderr="", returncode=0)
            return mock.Mock(stdout="4.990000\n", stderr="", returncode=0)

        with mock.patch.dict(sys.modules, {"pymediainfo": fake}), \
                mock.patch.object(tc.subprocess, "run", side_effect=fake_run):
            got = tc.probe_material_duration_us(r"\\nas\a.MOV", ffprobe="ffprobe", ffmpeg=None)
        self.assertEqual(got["duration_us"], 4_983_333)
        self.assertEqual(got["source"], "ffprobe_video_stream")
        self.assertEqual(got["confidence"], tc.PROBE_CONFIDENCE_HIGH)
        self.assertEqual(len(runs), 1, "视频轨命中即返，不再问容器/末帧 PTS")

    def test_missing_stream_duration_uses_uncertified_last_pts_or_guarded_container(self):
        fake = _fake_pymediainfo(video_ms=None, have_video=False)
        for pts, duration, source in (("0.0\n0.033333\n4.95\n", 4_950_000, "last_video_pts"),
                                      ("", 4_990_000 - 33_333, "container_duration")):
            def probe(cmd, **kwargs):
                value = "" if "stream=duration" in cmd else pts if "packet=pts_time" in cmd else "4.990000"
                return mock.Mock(stdout=value, stderr="", returncode=0)

            with self.subTest(source=source), mock.patch.dict(sys.modules, {"pymediainfo": fake}), \
                    mock.patch.object(tc.subprocess, "run", side_effect=probe):
                got = tc.probe_material_duration_us("source.mov", ffprobe="ffprobe", ffmpeg=None)
                self.assertEqual((got["duration_us"], got["source"]), (duration, source))
                self.assertEqual(got["confidence"], tc.PROBE_CONFIDENCE_LOW)

    def test_nonzero_pts_and_rounded_mediainfo_never_certify_missing_stream_duration(self):
        fake = _fake_pymediainfo(video_ms=4167)
        def run(cmd, **kwargs):
            return mock.Mock(stdout="10.000000\n14.150000\n" if "packet=pts_time" in cmd else "N/A")
        with mock.patch.dict(sys.modules, {"pymediainfo": fake}), \
                mock.patch.object(tc.subprocess, "run", side_effect=run):
            got = tc.probe_material_duration_us("source.mp4", ffprobe="ffprobe")
        self.assertEqual(got["duration_us"], 4_167_000)
        self.assertEqual(got["confidence"], tc.PROBE_CONFIDENCE_LOW)

    def test_probe_failure_is_conservative(self):
        """连保守降级都做不了 → duration_us=0/probe_failed，调用方报探测失败。"""
        fake = _fake_pymediainfo(video_ms=None, have_video=False)
        with mock.patch.dict(sys.modules, {"pymediainfo": fake}):
            got = tc.probe_material_duration_us(r"\\nas\x.MOV", ffprobe=None, ffmpeg=None)
        self.assertEqual(got["duration_us"], 0)
        self.assertEqual(got["source"], "probe_failed")
        self.assertEqual(got["confidence"], tc.PROBE_CONFIDENCE_LOW)

    def test_boundaries_us_never_rounded_up(self):
        """尾边界 = 实测 µs 本身；旧的 round(,3) 会把 4.9835 上舍成 4.984 → 越界。"""
        for duration_us, scenes in [(4_984_000, [4.59]), (3_883_333, [])]:
            wins = shot_analyzer._boundaries_us(duration_us, scenes, min_shot_s=0.45)
            self.assertTrue(wins, "有素材就该有窗口")
            self.assertEqual(wins[-1][1], duration_us,
                             "最后一格出点必须恒等于实测总长，不容舍入")
            for start, end in wins:
                self.assertLessEqual(end, duration_us)


if __name__ == "__main__":
    unittest.main(verbosity=2)
