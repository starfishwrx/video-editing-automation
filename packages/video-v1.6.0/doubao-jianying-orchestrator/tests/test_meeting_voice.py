import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import cli, rulepack, voice_request, voice_tts
from orchestrator.voice_catalog import VoiceResolutionError


class MeetingVoiceRequestTests(unittest.TestCase):
    def test_table_tempo_suffixes_lock_the_same_voice(self):
        for spec, tempo in (("甜美年轻女声1.2", 1.2), ("甜美年轻女声1.3倍速", 1.3),
                            ("female_sweet1.6倍", 1.6), ("female_sweet1.6倍数", 1.6)):
            with self.subTest(voice=spec):
                out = rulepack.apply_manifest_defaults({"voice": spec})
                preset, blocker = cli._lock_voice_once(out)
                self.assertIsNone(blocker)
                self.assertEqual(preset.sami, "zh_female_xiaopengyou")
                self.assertEqual(out["voice_tempo"], tempo)

    def test_integer_voice_name_is_not_treated_as_bare_tempo(self):
        from orchestrator.voice_catalog import _split_speed
        self.assertEqual(_split_speed("熊二2"), ("熊二2", None))
        self.assertEqual(_split_speed("female_sweet2倍速"), ("female_sweet", 2.0))
        with self.assertRaises(ValueError):
            voice_request.resolve_voice_request("female_sweet9.0")

    def test_explicit_tempo_overrides_suffix_without_mutating_voice(self):
        spec = "甜美年轻女声1.3倍速"
        req = voice_request.resolve_voice_request(spec, voice_tempo="1.4", category_tempo=1.1)
        self.assertEqual(req.original_voice, spec)
        self.assertEqual(req.preset.sami, "zh_female_xiaopengyou")
        self.assertEqual(req.tempo, 1.4)
        self.assertEqual(req.tempo_source, "voice_tempo")

    def test_explicit_one_times_name_and_dict_speed(self):
        self.assertEqual(voice_request.resolve_voice_request("甜美年轻女声1.0倍速",
                                                               category_tempo=1.3).tempo, 1.0)
        req = voice_request.resolve_voice_request({"key": "female_sweet", "speed": 1.0},
                                                  category_tempo=1.3)
        self.assertEqual(req.tempo, 1.0)
        self.assertEqual(req.tempo_source, "voice_name")

    def test_category_default_and_rulepack_precedence(self):
        self.assertEqual(voice_request.resolve_voice_request("female_sweet", category_tempo=1.2).tempo, 1.2)
        out = rulepack.apply_manifest_defaults({"product": "卫生巾", "voice": "甜美年轻女声1.3倍速",
                                                "voice_tempo": 1.1})
        self.assertEqual(out["voice"], "甜美年轻女声1.3倍速")
        self.assertEqual(out["voice_tempo"], 1.1)
        explicit_one = rulepack.apply_manifest_defaults({"product": "卫生巾", "voice": "female_sweet",
                                                         "voice_tempo": 1.0})
        self.assertEqual(explicit_one["voice_tempo"], 1.0)

    def test_invalid_tempo_cannot_default_through_a_voice_request(self):
        for value in ("fast", "nan", 0, -1, 9, 0.1, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                voice_request.resolve_voice_request("female_sweet", voice_tempo=value)

    def test_null_optional_field_keeps_suffix_for_pre_synthesis(self):
        out = rulepack.apply_manifest_defaults({"voice": "female_sweet1.3倍速", "voice_tempo": None})
        self.assertEqual(out["voice_tempo"], 1.3)
        with self.assertRaises(ValueError):
            voice_request.resolve_voice_request({"key": "female_sweet", "speed": "oops"})

    def test_unknown_and_ambiguous_voices_remain_errors(self):
        with self.assertRaises(VoiceResolutionError):
            voice_request.resolve_voice_request("this voice does not exist1.2倍速")
        duplicate_rows = [SimpleNamespace(to_dict=lambda: {"speaker_id": sid})
                          for sid in ("speaker_a", "speaker_b")]
        with patch("orchestrator.voice_library.find_exact_name", return_value=duplicate_rows):
            with self.assertRaisesRegex(VoiceResolutionError, "对应多个 speaker_id"):
                voice_request.resolve_voice_request("重复显示名1.2倍速")

    def test_processed_path_requires_original_cache_for_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            derived = Path(tmp) / "tts_hash.p1_k25_t130.ogg"
            derived.write_bytes(b"derived")
            with self.assertRaisesRegex(RuntimeError, "原始配音缓存不存在"):
                voice_tts.postprocess_voice(derived, tempo=1.4)

    def test_batch_postprocess_failure_propagates(self):
        with patch.object(voice_tts, "postprocess_voice", side_effect=RuntimeError("ffmpeg failed")):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg failed"):
                voice_tts._postprocess_all({"a": "raw.ogg"}, tempo=1.2, edge_trim=True)

    def test_nested_derived_paths_restart_from_original_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "tts_hash.ogg"
            derived = raw.with_name("tts_hash.p1_k25_t130.ogg")
            nested = raw.with_name("tts_hash.p1_k25_t130.p1_k25_t140.ogg")
            for path in (raw, derived, nested):
                path.write_bytes(b"audio fixture")
            with patch.object(voice_tts, "_audio_cache_is_usable", return_value=True):
                result = voice_tts.postprocess_voice(nested, tempo=1.0, edge_trim=False)
            self.assertEqual(result, str(raw))

    def test_generate_batch_uses_name_tempo_after_resolving_voice(self):
        captured = {}

        def close_and_return(coro):
            coro.close()
            return {"line": "raw.ogg"}

        def postprocess(paths, *, tempo, edge_trim):
            captured.update(tempo=tempo, edge_trim=edge_trim)
            return paths

        with patch.object(voice_tts, "_quiet_async_run", side_effect=close_and_return), \
             patch.object(voice_tts, "_postprocess_all", side_effect=postprocess):
            preset, paths = voice_tts.generate_batch(
                [{"key": "line", "text": "demo"}], Path("unused"),
                "甜美年轻女声1.3倍速", edge_trim=False)
        self.assertEqual(preset.sami, "zh_female_xiaopengyou")
        self.assertEqual(captured["tempo"], 1.3)
        self.assertEqual(paths, {"line": "raw.ogg"})


    def test_shipped_catalog_resolves_operator_voice_names(self):
        cases = (
            ("憨熊1.2", "zh_male_xionger_stream_gpu", 1.2),
            ("真人播客女1.1倍", "zh_female_mizai_saturn_bigtts", 1.1),
            ("曼波1.2", "ICL_zh_female_xinmanbo", 1.2),
            ("容嬷嬷1.6倍速", "BV430_streaming", 1.6),
        )
        for name, sami, tempo in cases:
            with self.subTest(name=name):
                req = voice_request.resolve_voice_request(name)
                self.assertEqual(req.preset.sami, sami)
                self.assertEqual(req.tempo, tempo)

    def test_missing_catalog_does_not_offer_the_preset_list(self):
        from orchestrator.audio import library_resources
        from orchestrator.voice_catalog import resolve_voice
        with tempfile.TemporaryDirectory() as tmp, patch.object(library_resources, "CATALOGS_ROOT", Path(tmp)):
            with self.assertRaisesRegex(library_resources.RuntimeCatalogError, "RUNTIME_CATALOG_MISSING"):
                resolve_voice("真人播客女")


if __name__ == "__main__":
    unittest.main()
