import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import resource_profile  # noqa: E402
from orchestrator.resource_profile import choose_profile  # noqa: E402


def _env(**values):
    clean = {k: v for k, v in os.environ.items()
             if k not in {"JY_EXECUTION_PROFILE", "JY_GPU_DISABLE",
                          "JY_TTS_CONCURRENCY", "JY_ANALYSIS_WORKERS"}}
    clean.update(values)
    return mock.patch.dict(os.environ, clean, clear=True)


class ChooseProfileTests(unittest.TestCase):
    def test_profile_priority_uses_valid_environment_then_manifest(self):
        for override, expected in (("gpu_balanced", "gpu_balanced"), ("turbo", "performance"), ("", "performance")):
            with self.subTest(override=override), _env(JY_EXECUTION_PROFILE=override), \
                    mock.patch.object(resource_profile, "is_jianying_running", return_value=True), \
                    mock.patch.object(resource_profile, "gpu_decode_available", return_value=False):
                self.assertEqual(choose_profile({"execution_profile": "performance"}).name, expected)

    def test_profile_depends_on_editor_and_cuda_availability(self):
        for running, cuda, expected in (
            (True, True, ("gpu_balanced", 4, 3, 1, "below_normal")),
            (True, False, ("background_friendly", 1, 3, 1, "below_normal")),
            (False, False, ("performance", 2, 3, 2, "normal")),
            (False, True, ("performance", 4, 3, 2, "normal")),
        ):
            with self.subTest(running=running, cuda=cuda), _env(), \
                 mock.patch.object(resource_profile, "is_jianying_running", return_value=running), \
                 mock.patch.object(resource_profile, "gpu_decode_available", return_value=cuda):
                profile = choose_profile({})
                self.assertEqual((profile.name, profile.analysis_workers, profile.tts_concurrency,
                                  profile.staging_workers, profile.process_priority), expected)

    def test_env_overrides_tts_and_analysis_workers(self):
        with _env(JY_TTS_CONCURRENCY="5", JY_ANALYSIS_WORKERS="6"), \
                mock.patch.object(resource_profile, "is_jianying_running", return_value=True), \
                mock.patch.object(resource_profile, "gpu_decode_available", return_value=True):
            profile = choose_profile({})
        self.assertEqual((profile.analysis_workers, profile.tts_concurrency), (6, 5))

    def test_friendly_profile_ignores_analysis_widening(self):
        with _env(JY_EXECUTION_PROFILE="background_friendly", JY_ANALYSIS_WORKERS="6"), \
                mock.patch.object(resource_profile, "gpu_decode_available", return_value=True):
            self.assertEqual(choose_profile({}).analysis_workers, 1)


class GpuAvailabilityTests(unittest.TestCase):
    def test_disabled_gpu_skips_probe_and_protects_running_editor(self):
        with _env(JY_GPU_DISABLE="1"), \
                mock.patch.object(resource_profile, "is_jianying_running", return_value=True), \
                mock.patch("orchestrator.video_decode.gpu_decode_args") as probe:
            self.assertEqual(choose_profile({}).name, "background_friendly")
            probe.assert_not_called()

    def test_cuda_probe_result_is_used(self):
        with _env(), mock.patch("orchestrator.platform_env.find_ffmpeg",
                                return_value=(Path("ffmpeg.exe"), Path("ffprobe.exe"))), \
                mock.patch("orchestrator.video_decode.gpu_decode_args",
                           return_value=["-threads", "1", "-hwaccel", "cuda"]):
            self.assertTrue(resource_profile.gpu_decode_available())
        with _env(), mock.patch("orchestrator.platform_env.find_ffmpeg",
                                return_value=(Path("ffmpeg.exe"), Path("ffprobe.exe"))), \
                mock.patch("orchestrator.video_decode.gpu_decode_args", return_value=[]):
            self.assertFalse(resource_profile.gpu_decode_available())

    def test_probe_exception_means_unavailable(self):
        with _env(), mock.patch("orchestrator.platform_env.find_ffmpeg",
                                side_effect=RuntimeError("boom")):
            self.assertFalse(resource_profile.gpu_decode_available())
        with _env(), mock.patch("orchestrator.platform_env.find_ffmpeg", return_value=(None, None)):
            self.assertFalse(resource_profile.gpu_decode_available())


if __name__ == "__main__":
    unittest.main()
