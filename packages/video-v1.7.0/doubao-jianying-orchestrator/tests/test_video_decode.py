import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import gpu_runtime, video_decode


def _proc(code: int, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=code, stdout="", stderr=stderr, args=[])


def isolate_gpu_runtime(case: unittest.TestCase) -> None:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    env = mock.patch.dict(os.environ, {"JY_SLOT_DIR": tmp.name, "JY_GPU_SLOTS": "3",
                                       "JY_GPU_DECODE_CODECS": "*",
                                       "JY_GPU_SINGLE_FRAME": "1"})
    env.start()
    case.addCleanup(env.stop)
    os.environ.pop("JY_GPU_DISABLE", None)
    os.environ.pop("JY_GPU_DECODE_SLOTS", None)
    os.environ.pop("JY_GPU_ENCODE_SLOTS", None)
    os.environ.pop("JY_GPU_CALL_LOG", None)
    vram = mock.patch.object(gpu_runtime, "vram_ok", return_value=True)
    vram.start()
    case.addCleanup(vram.stop)
    gpu_runtime.reset_stats()
    gpu_runtime.set_call_log(None)
    case.addCleanup(gpu_runtime.reset_stats)


class DecodeSelectionTests(unittest.TestCase):
    def setUp(self):
        isolate_gpu_runtime(self)

    def tearDown(self):
        video_decode.clear_decode_cache()

    def test_decode_enables_cuda_only_when_ffmpeg_lists_it(self):
        original = ["ffmpeg", "-nostdin", "-ss", "0", "-i", "a.mov", "-f", "null", "-"]
        for has_cuda in (False, True):
            listing = "Hardware acceleration methods:\ndxva2\nd3d11va\n" + ("cuda\n" if has_cuda else "")
            available = video_decode.parse_hwaccel_names(listing)
            with self.subTest(cuda=has_cuda), mock.patch.object(video_decode, "probe_hwaccels", return_value=available):
                cmd = video_decode.with_gpu_decode(original.copy())
                if has_cuda:
                    self.assertEqual(cmd[:5], ["ffmpeg", "-threads", "1", "-hwaccel", "cuda"])
                    self.assertLess(cmd.index("-hwaccel"), cmd.index("-i"))
                else:
                    self.assertEqual(cmd, original)

    def test_success_never_decodes_twice_even_after_internal_cpu_fallback(self):
        for message, device in (
            ("Selecting decoder 'hevc' because of requested hwaccel method cuda", "cuda hwaccel"),
            ("Failed setup for format cuda: hwaccel initialisation returned error.", "CPU"),
        ):
            with self.subTest(device=device), \
                    mock.patch.object(video_decode, "probe_hwaccels", return_value={"cuda"}), \
                    mock.patch.object(video_decode.subprocess, "run", return_value=_proc(0, message)) as run, \
                    redirect_stdout(io.StringIO()) as output:
                video_decode.run_ffmpeg_decode(["ffmpeg", "-i", "a.mov"])
                run.assert_called_once()
                self.assertIn("-hwaccel", run.call_args.args[0])
                self.assertIn(device, output.getvalue())

    def test_nonzero_retries_without_hwaccel(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if "-hwaccel" in cmd:
                return _proc(1, "CUDA_ERROR_INVALID_VALUE")
            return _proc(0, "cpu")

        with mock.patch.object(video_decode, "probe_hwaccels", return_value={"cuda"}), \
                mock.patch.object(video_decode.subprocess, "run", side_effect=fake_run):
            proc = video_decode.run_ffmpeg_decode(
                ["ffmpeg", "-ss", "0", "-i", "a.mov"], check=True)
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("-hwaccel", calls[1])
        self.assertEqual(calls[1], ["ffmpeg", "-ss", "0", "-i", "a.mov"])


if __name__ == "__main__":
    unittest.main()
