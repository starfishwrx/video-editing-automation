import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))

from orchestrator.runtime_policy import RuntimePolicy
from tools import batch_dispatch
from tools.acceptance import delivery_gate, evaluation, finalization, task_review, catalog_draft as catalog_intake
from tools.workflow import catalog_intake as catalog_flow
from tools.workflow import ledger as scheduled, closed_loop
from tools import draft_delivery
from tools.delivery_identity import tree_identity
import batch_worker


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class CatalogIntakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.draft = self.root / "drafts" / "d1"
        self.draft.mkdir(parents=True)
        self.video = self.root / "video.mp4"
        self.video.write_bytes(b"synthetic selected video")
        self.voice = self.root / "voice.wav"
        self.full = self.root / "full.wav"
        self.bgm = self.root / "music.wav"
        for audio in (self.voice, self.full, self.bgm):
            with wave.open(str(audio), "wb") as stream:
                stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                stream.writeframes(b"\x01\x00" * 48000)
        self.timing = self.root / "timing.json"
        put(self.timing, {"voice_original": "测试音色1.2", "voice_id": "fixture", "tempo": 1.2,
                          "full_audio": str(self.full), "full_audio_sha256": evaluation.file_hash(self.full),
                          "rows": [{"text": "商品100%", "start_us": 0, "end_us": 1000000,
                                    "tts_path": str(self.full), "audio_sha256": evaluation.file_hash(self.full)}]})
        self.bgm_receipt = self.root / "bgm.json"
        put(self.bgm_receipt, {"status": "BGM_PREPARED", "task_id": "rec1", "path": str(self.bgm),
                               "event_duration_us": 1000000, "selected": {"music_id": "test"}})
        self.edl = self.root / "edl.json"
        self.timeline = {"task_id": "rec1", "record_id": "rec1", "fps": 30, "duration_us": 1000000,
            "width": 1080, "height": 1920,
            "shots": [{"source": str(self.video), "start_us": 0, "duration_us": 1000000,
                       "source_start_us": 0, "source_end_us": 1000000}],
            "subtitles": [{"text": "商品100%", "start_us": 0, "duration_us": 1000000}],
            "voice": {"file": str(self.voice), "start_us": 0, "duration_us": 1000000},
            "music": {"file": str(self.bgm), "start_us": 0, "duration_us": 1000000, "volume": 1.0},
            "provenance": {"voice_request": "测试音色1.2", "voice_sami": "fixture", "voice_tempo": 1.2,
                "voice_sha256": evaluation.file_hash(self.voice), "narration_timing": str(self.timing),
                "bgm_receipt": str(self.bgm_receipt)}}
        put(self.edl, self.timeline)
        def seg(mid):
            return {"material_id": mid, "target_timerange": {"start": 0, "duration": 1000000},
                    "source_timerange": {"start": 0, "duration": 1000000}, "volume": 1.0, "speed": 1.0}
        text = {"id": "text", "type": "subtitle", "content": json.dumps({"text": "商品100%",
                "styles": [{"bold": True, "size": 8}]}, ensure_ascii=False)}
        caption = seg("text")
        caption["clip"] = {"transform": {"x": 0, "y": -0.55}}
        self.draft_json = {"id": "test-id", "name": "d1", "duration": 1000000, "fps": 30,
            "canvas_config": {"width": 1080, "height": 1920},
            "materials": {"videos": [{"id": "video", "path": str(self.video)}],
                "audios": [{"id": "voice", "path": str(self.voice)}, {"id": "bgm", "path": str(self.bgm)}],
                "texts": [text]},
            "tracks": [{"name": "Video", "type": "video", "segments": [seg("video")]},
                       {"name": "Narration", "type": "audio", "segments": [seg("voice")]},
                       {"name": "BGM", "type": "audio", "segments": [seg("bgm")]},
                       {"name": "Subtitles", "type": "text", "segments": [caption]}]}
        put(self.draft / "draft_info.json", self.draft_json)
        put(self.draft / "draft_meta_info.json", {"draft_name": "d1", "draft_id": "test-id",
                                                  "draft_fold_path": str(self.draft)})
        self.task = {"record_id": "rec1", "task_id": "rec1", "category": "zhipin", "script": "商品100%", "voice": "测试音色1.2",
                     "material_dir": str(self.root / "not-enumerated"), "delivery_mode": "formal",
                     "catalog_draft": {"draft": str(self.draft), "edl": str(self.edl)}}
        self.real_media_probe = catalog_intake._media_probe
        self.patches = [mock.patch("orchestrator.audio.voice_catalog.resolve_voice",
                                   return_value=SimpleNamespace(sami="fixture", speed=1.2)),
                        mock.patch.object(catalog_intake, "_media_probe", return_value=1000000)]
        for patch in self.patches:
            self.enterContext(patch)

    def test_selected_inputs_and_actual_windows_detect_changed_content(self):
        result = catalog_intake.windows_check(self.task, self.draft)
        self.assertEqual(result["status"], "PASS")
        self.assertIn(self.edl.resolve(), catalog_intake.selected_inputs(self.task))
        self.assertNotIn(Path(self.task["material_dir"]), catalog_intake.selected_inputs(self.task))
        self.draft_json["materials"]["texts"][0]["content"] = json.dumps({"text": "商品100",
            "styles": [{"bold": True, "size": 8}]}, ensure_ascii=False)
        put(self.draft / "draft_info.json", self.draft_json)
        with self.assertRaisesRegex(ValueError, "ACTUAL_SUBTITLE_TEXT_MISMATCH"):
            catalog_intake.windows_check(self.task, self.draft)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_build_from_source_edl_keeps_full_media_across_delivery(self):
        self.video = self.root / "original.avi"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x96:r=30:d=5",
                        "-an", "-c:v", "mpeg4", "-y", str(self.video)], check=True)
        self.task["catalog_draft"] = {"edl": str(self.edl)}
        self.timeline["shots"] = [
            {"source": str(self.video), "source_start_us": 1100000, "source_end_us": 1900000,
             "start_us": 0, "duration_us": 400000},
            {"source": str(self.video), "source_start_us": 3000000, "source_end_us": 3300000,
             "start_us": 400000, "duration_us": 600000}]
        put(self.edl, self.timeline)
        from tools.native_drafts import timeline
        draft_root = self.root / "generated"
        index = draft_root / "root_meta_info.json"
        existing = {"draft_id": "other-id", "draft_name": "other", "draft_fold_path": str(self.draft)}
        put(index, {"all_draft_store": [existing]})
        with mock.patch.object(catalog_intake, "_media_probe", self.real_media_probe):
            output = catalog_flow.adopt(self.task, self.root / "work", draft_root)
            self.assertEqual(catalog_flow.adopt(self.task, self.root / "work", output.parent), output)
            registered, other = evaluation.read(index)["all_draft_store"]
            self.assertEqual((registered["draft_id"], other), (timeline(output)["id"], existing))
            delivered = self.root / "collected"
            draft_delivery.collect_delivery_stage(output, delivered, self.root / "portable")
            catalog_intake.windows_check(self.task, delivered)
            self.assertTrue(closed_loop._catalog_source_check(delivered)["ok"])
            with mock.patch.object(batch_worker.acceptance_finalization, "finalize_closed_loop") as finish:
                batch_worker.finalize_closed_loop(self.root / "work", self.task, [delivered.name], [])
                self.assertTrue(finish.call_args.kwargs["validate_package"](delivered)["ok"])
            with mock.patch.object(task_review, "evaluate_task") as evaluate:
                batch_worker.evaluate_task(self.root / "work", self.task, [delivered.name], [], {})
                self.assertTrue(evaluate.call_args.kwargs["package_validator"](delivered)["ok"])
            info = timeline(delivered)
            materials = info["materials"]["videos"]
            self.assertEqual(len(materials), 1)
            self.assertEqual(materials[0]["duration"], 5000000)
            self.assertEqual(Path(materials[0]["path"]).read_bytes(), self.video.read_bytes())
            video = next(t["segments"] for t in info["tracks"] if t["name"] == "Video")
            self.assertEqual([s["speed"] for s in video], [2, .5])
            self.assertEqual([s["source_timerange"]["start"] for s in video], [1100000, 3000000])
            materials[0]["duration"] = 3300000
            put(delivered / "draft_info.json", info)
            with self.assertRaisesRegex(ValueError, "FULL_MATERIAL_DURATION_MISMATCH"):
                catalog_intake.windows_check(self.task, delivered)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_mkv_full_duration_ends_with_video_even_when_audio_is_longer(self):
        from tools.native_drafts import timeline
        from tools.acceptance import catalog_cut_qc as qc
        path = self.root / "source.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x96:r=25:d=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:v", "libx264",
                        "-c:a", "pcm_s16le", str(path)], check=True)
        self.task["catalog_draft"] = {"edl": str(self.edl)}
        self.timeline["shots"][0].update(source=str(path), source_start_us=1000000, source_end_us=2000000)
        put(self.edl, self.timeline)
        with mock.patch.object(catalog_intake, "_media_probe", self.real_media_probe):
            output = catalog_flow.adopt(self.task, self.root / "work", self.root / "generated")
        material = timeline(output)["materials"]["videos"][0]
        self.assertEqual((material["width"], material["height"], material["duration"]), (64, 96, 3000000))
        current = qc._load_current(output, self.task)
        scope = qc._scope(self.task, current, [1], "sentence")
        proof = qc._ensure_render(scope, self.root, self.root / "mkv-cut.mp4")
        self.assertEqual(proof["output"]["frames"], 30)
        outside = dict(scope["windows"][0], source_start=3100000, source_end=3300000)
        with self.assertRaisesRegex(ValueError, "SOURCE_WINDOW_OUTSIDE_MEDIA"):
            qc._source_seek(outside, 1)

    def test_narration_and_bgm_evidence_cannot_be_relabelled(self):
        with self.assertRaisesRegex(ValueError, "VOICE_IDENTITY_MISMATCH"):
            catalog_intake.windows_check({**self.task, "voice": "另一音色"}, self.draft)
        put(self.bgm_receipt, {"status": "BGM_PREPARED", "task_id": "other", "path": str(self.bgm),
                               "event_duration_us": 1000000, "selected": {"music_id": "test"}})
        with self.assertRaisesRegex(ValueError, "BGM_IDENTITY_MISMATCH"):
            catalog_intake.windows_check(self.task, self.draft)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_rotated_edl_uses_full_upright_source_after_interrupted_write(self):
        plain = self.root / "landscape.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=30:d=3",
                        "-an", "-c:v", "libx264", str(plain)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", str(plain),
                        "-c", "copy", "-y", str(self.video)], check=True)
        self.task["catalog_draft"] = {"edl": str(self.edl)}
        shot = self.timeline["shots"][0]
        shot.update(source_start_us=1100000, source_end_us=2100000)
        put(self.edl, self.timeline)
        from tools.native_drafts import timeline
        work, draft_root = self.root / "work", self.root / "generated"
        with (mock.patch.dict(os.environ, {"JY_WORK_ROOT": str(work)}),
              mock.patch.object(catalog_intake, "_media_probe", self.real_media_probe)):
            with mock.patch.object(catalog_intake, "windows_check", side_effect=ValueError("interrupted")):
                with self.assertRaisesRegex(ValueError, "interrupted"):
                    catalog_flow.adopt(self.task, work, draft_root)
            self.assertEqual(list(draft_root.iterdir()), [])
            output = catalog_flow.adopt(self.task, work, draft_root)
            material = timeline(output)["materials"]["videos"][0]
            self.assertEqual((material["width"], material["height"], material["duration"]), (64, 96, 3000000))
            self.assertNotEqual(Path(material["path"]), self.video)
            self.assertEqual(catalog_intake.windows_check(self.task, output)["status"], "PASS")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_legacy_rotated_material_registers_display_size_and_rejects_old_draft(self):
        from tools.native_drafts import timeline
        plain = self.root / "landscape.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=30:d=1",
                        "-c:v", "libx264", str(plain)], check=True)
        self.task["catalog_draft"] = {"edl": str(self.edl)}
        for angle, size in ((90, (64, 96)), (-90, (64, 96)), (180, (96, 64)), (0, (96, 64))):
            with self.subTest(angle=angle):
                subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", str(angle), "-i", str(plain),
                                "-c", "copy", "-y", str(self.video)], check=True)
                # Legacy rendering keeps the full original when normalization cannot preserve its metadata.
                with (mock.patch.object(catalog_intake, "full_video_source", side_effect=lambda path, _: path),
                      mock.patch.object(catalog_intake, "_media_probe", self.real_media_probe)):
                    output = catalog_flow.adopt(self.task, self.root / f"work{angle}", self.root / f"out{angle}")
                    data = timeline(output)
                    material = data["materials"]["videos"][0]
                    self.assertEqual((material["width"], material["height"]), size)
                    self.assertEqual(catalog_intake.windows_check(self.task, output)["status"], "PASS")
                    if abs(angle) == 90:
                        material.update(width=96, height=64)
                        put(output / "draft_info.json", data)
                        with self.assertRaisesRegex(ValueError, "ROTATED_MATERIAL_SIZE_MISMATCH"):
                            catalog_intake.windows_check(self.task, output)

    def test_verified_sami_receipt_requires_real_cache_and_pcm(self):
        raw, processed = self.root / "raw.ogg", self.root / "processed.ogg"
        raw.write_bytes(b"raw sample")
        processed.write_bytes(b"processed sample")
        raw, processed = raw.resolve(), processed.resolve()
        marker = self.root / "raw.ogg.backend"
        marker.write_text("sami\n", encoding="utf-8")
        data = evaluation.read(self.timing)
        data.update(schema="verified-narration-binding-v1", task_id="rec1")
        data["rows"][0].update(raw_sami=str(raw), raw_sha256=evaluation.file_hash(raw),
            backend_marker=str(marker), tts_path=str(processed), tts_sha256=evaluation.file_hash(processed),
            pcm_sample_count=48000, pcm_match="EXACT")
        put(self.timing, data)
        from orchestrator.audio import voice_tts
        with mock.patch.object(voice_tts, "_cache_name", return_value=raw.name), \
             mock.patch.object(voice_tts, "_post_name", return_value=processed), \
             mock.patch.object(catalog_intake._MediaCommands, "read", return_value=b"\x01\x00" * 48000):
            self.assertEqual(catalog_intake.windows_check(self.task, self.draft)["status"], "PASS")
            marker.write_text("edge\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "TTS_PROVENANCE_INVALID"):
                catalog_intake.windows_check(self.task, self.draft)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_binding_rechecks_each_real_pcm_and_rejects_corrupt_or_missing_media(self):
        from orchestrator.audio import voice_tts

        rows, chunks = [], []
        for index in range(3):
            raw = self.root / f"sentence{index}.wav"
            processed = self.root / f"sentence{index}.processed.wav"
            chunk = bytes((index + 1, 1)) * 4800
            with wave.open(str(raw), "wb") as stream:
                stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                stream.writeframes(chunk)
            shutil.copyfile(raw, processed)
            marker = Path(str(raw) + ".backend")
            marker.write_text("sami", encoding="utf-8")
            rows.append({"text": f"sentence{index}", "start_us": index * 100000,
                         "end_us": (index + 1) * 100000, "raw_sami": str(raw),
                         "raw_sha256": evaluation.file_hash(raw), "backend_marker": str(marker),
                         "tts_path": str(processed), "tts_sha256": evaluation.file_hash(processed),
                         "pcm_sample_count": 4800, "pcm_match": "EXACT"})
            chunks.append(chunk)
        def write_full(data):
            with wave.open(str(self.full), "wb") as stream:
                stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                stream.writeframes(data)
        expected = b"".join(chunks)
        write_full(expected)
        timing = {"task_id": "rec1", "tempo": 1.2, "rows": rows}
        preset = SimpleNamespace(sami="fixture")
        with mock.patch.object(voice_tts, "_cache_name", side_effect=lambda text, _: text + ".wav"), \
             mock.patch.object(voice_tts, "_post_name", side_effect=lambda raw, *_: raw.with_name(raw.stem + ".processed.wav")):
            catalog_intake._verify_narration_binding(self.task, timing, self.full, preset)
            changed = bytearray(expected)
            changed[-2] ^= 1
            write_full(changed)
            with self.assertRaisesRegex(ValueError, "TTS_PCM_MISMATCH"):
                catalog_intake._verify_narration_binding(self.task, timing, self.full, preset)
            write_full(expected)
            processed = Path(rows[2]["tts_path"])
            processed.write_bytes(b"not a valid audio file")
            rows[2]["tts_sha256"] = evaluation.file_hash(processed)
            with self.assertRaises(subprocess.CalledProcessError):
                catalog_intake._verify_narration_binding(self.task, timing, self.full, preset)
            Path(rows[0]["backend_marker"]).unlink()
            with self.assertRaisesRegex(ValueError, "TTS_BACKEND_NOT_READABLE"):
                catalog_intake._verify_narration_binding(self.task, timing, self.full, preset)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are required")
    def test_real_media_and_copied_bytes_are_rechecked_on_each_run(self):
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "color=c=white:s=64x64:r=30:d=1", "-an", "-c:v", "mpeg4",
                        "-y", str(self.video)], check=True, capture_output=True)
        copied = self.root / "copied.mp4"
        shutil.copyfile(self.video, copied)
        self.draft_json["materials"]["videos"][0]["path"] = str(copied)
        put(self.draft / "draft_info.json", self.draft_json)

        def fixture_pool(*args, **kwargs):
            pool = ThreadPoolExecutor(*args, **kwargs)
            self.addCleanup(pool.shutdown, wait=True)
            return pool

        with (
            mock.patch.object(catalog_intake, "ThreadPoolExecutor", side_effect=fixture_pool),
            mock.patch.object(catalog_intake, "_media_probe", side_effect=self.real_media_probe),
        ):
            self.assertEqual(catalog_intake.windows_check(self.task, self.draft)["status"], "PASS")
            metadata = self.draft / "draft_meta_info.json"
            metadata_bytes = metadata.read_bytes()
            metadata.unlink()
            with self.assertRaisesRegex(ValueError, "WINDOWS_CHECK_FAILED"):
                catalog_intake.windows_check(self.task, self.draft)
            metadata.write_bytes(metadata_bytes)
            copied.write_bytes(b"changed draft media")
            with self.assertRaisesRegex(ValueError, "DRAFT_MEDIA_MISMATCH"):
                catalog_intake.windows_check(self.task, self.draft)
            shutil.copyfile(self.video, copied)
            self.timeline["shots"][0]["source_end_us"] = 2000000
            self.draft_json["tracks"][0]["segments"][0]["source_timerange"]["duration"] = 2000000
            self.draft_json["tracks"][0]["segments"][0]["speed"] = 2.0
            put(self.edl, self.timeline)
            put(self.draft / "draft_info.json", self.draft_json)
            with self.assertRaisesRegex(ValueError, "SOURCE_WINDOW_OUT_OF_RANGE"):
                catalog_intake.windows_check(self.task, self.draft)
            self.timeline["shots"][0]["source_end_us"] = 1000000
            self.draft_json["tracks"][0]["segments"][0]["source_timerange"]["duration"] = 1000000
            self.draft_json["tracks"][0]["segments"][0]["speed"] = 1.0
            put(self.edl, self.timeline)
            put(self.draft / "draft_info.json", self.draft_json)
            self.video.write_bytes(b"same corrupt media")
            copied.write_bytes(self.video.read_bytes())
            with self.assertRaises(subprocess.CalledProcessError):
                catalog_intake.windows_check(self.task, self.draft)
            self.video.unlink()
            with self.assertRaisesRegex(ValueError, "SHOT_SOURCE_NOT_READABLE"):
                catalog_intake.windows_check(self.task, self.draft)

    def test_concurrent_checks_share_a_bounded_media_limit_without_reusing_results(self):
        lock = threading.Lock()
        active, peak, calls = 0, 0, []
        def probe(path, kind, ffprobe, commands, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                calls.append((path, kind))
            try:
                time.sleep(0.05)
                return 1000000
            finally:
                with lock:
                    active -= 1
        with mock.patch.object(catalog_intake, "_media_probe", side_effect=probe):
            with ThreadPoolExecutor(max_workers=2) as pool:
                checks = [pool.submit(catalog_intake.windows_check, self.task, self.draft) for _ in range(2)]
                self.assertEqual([check.result()["status"] for check in checks], ["PASS", "PASS"])
        self.assertEqual(len(calls), 6)
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, catalog_intake._MEDIA_WORKERS)

    def test_failed_or_closed_media_check_releases_inflight_file_before_return(self):
        child = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "with open(sys.argv[1], 'rb'):\n"
            "    Path(sys.argv[2]).touch()\n"
            "    deadline = time.monotonic() + 15\n"
            "    while not Path(sys.argv[3]).exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
        )
        for fail_first in (True, False):
            with self.subTest(fail_first=fail_first):
                media = self.root / f"input-{fail_first}.wav"
                media.write_bytes(b"fixture")
                ready = media.with_suffix(".ready")
                release = media.with_suffix(".release")
                opened = threading.Event()

                def probe(index, commands):
                    if index == 1:
                        return commands.read([sys.executable, "-c", child, str(media), str(ready), str(release)])
                    deadline = time.monotonic() + 8
                    while not ready.exists():
                        if time.monotonic() >= deadline:
                            raise TimeoutError("child did not open media")
                        time.sleep(0.01)
                    opened.set()
                    if fail_first:
                        raise ValueError("invalid first media")
                    return "first"

                def consume_first():
                    results = catalog_intake._ordered_media_results(probe, [0, 1])
                    try:
                        return next(results)
                    finally:
                        results.close()

                with ThreadPoolExecutor(max_workers=1) as caller:
                    result = caller.submit(consume_first)
                    try:
                        self.assertTrue(opened.wait(10))
                        if fail_first:
                            with self.assertRaisesRegex(ValueError, "invalid first media"):
                                result.result(timeout=3)
                        else:
                            self.assertEqual(result.result(timeout=3), "first")
                        media.unlink()
                    finally:
                        release.touch()

    def test_repeated_source_is_probed_once_but_every_window_is_checked(self):
        shot = self.timeline["shots"][0]
        first = {**shot, "duration_us": 500000, "source_end_us": 500000}
        second = {**shot, "start_us": 500000, "duration_us": 500000,
                  "source_start_us": 500000, "source_end_us": 1000000}
        self.timeline["shots"] = [first, second]
        segment = self.draft_json["tracks"][0]["segments"][0]
        first_segment = {**segment, "target_timerange": {"start": 0, "duration": 500000},
                         "source_timerange": {"start": 0, "duration": 500000}}
        second_segment = {**segment, "target_timerange": {"start": 500000, "duration": 500000},
                          "source_timerange": {"start": 500000, "duration": 500000}}
        self.draft_json["tracks"][0]["segments"] = [first_segment, second_segment]
        put(self.edl, self.timeline)
        put(self.draft / "draft_info.json", self.draft_json)
        with mock.patch.object(catalog_intake, "_media_probe", return_value=1000000) as probe:
            result = catalog_intake.windows_check(self.task, self.draft)
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["media_probed"], 3)
            self.assertEqual(probe.call_count, 3)
        second["source_end_us"] = 1600000
        second_segment["source_timerange"]["duration"] = 1100000
        second_segment["speed"] = 2.2
        put(self.edl, self.timeline)
        put(self.draft / "draft_info.json", self.draft_json)
        with self.assertRaisesRegex(ValueError, "SOURCE_WINDOW_OUT_OF_RANGE"):
            catalog_intake.windows_check(self.task, self.draft)

    def test_dispatch_does_not_prepare_or_scan_catalog_task(self):
        policy = RuntimePolicy(task_workers=1, prep_workers=1, slot_dir=str(self.root / "slots"))
        runner = mock.Mock(return_value={"status": "PARTIAL"})
        with mock.patch.object(batch_dispatch, "_production_preflight", return_value={"ready": True, "runtime": {}}):
            result = batch_dispatch.dispatch([self.task], work=self.root / "work", policy=policy,
                                             runner=runner)
        self.assertEqual(len(result), 1)
        self.assertFalse((self.root / "work" / "products").exists())
        runner.assert_called_once()

    def test_external_draft_import_is_reusable_and_does_not_overwrite(self):
        task_dir = self.root / "work" / "rec1"
        task_dir.mkdir(parents=True)
        target_root = self.root / "final-drafts"
        adopted = catalog_flow.adopt(self.task, task_dir, target_root)
        self.assertEqual(catalog_intake.windows_check(self.task, adopted)["status"], "PASS")
        self.assertEqual(catalog_flow.adopt(self.task, task_dir, target_root), adopted)
        before = evaluation.output_identity([adopted])
        self.video.write_bytes(b"changed after adoption")
        with self.assertRaises(ValueError):
            catalog_flow.adopt(self.task, task_dir, target_root)
        self.assertEqual(evaluation.output_identity([adopted]), before)

    def test_catalog_visual_and_windows_checks_are_both_required(self):
        report = self.root / "report" / "catalog_cut_qc.json"
        put(report, {"draft": str(self.draft), "status": "PASS"})
        done = {"drafts": ["d1"], "qc_reports": [{"draft": "d1", "report": str(report)}]}
        with mock.patch.object(catalog_intake, "qc_status", return_value="PASS"):
            self.assertEqual(delivery_gate.qc_statuses(self.root, done, self.draft.parent, task=self.task), ["PASS"])
            self.draft_json["tracks"][2]["segments"][0]["volume"] = 0
            put(self.draft / "draft_info.json", self.draft_json)
            self.assertEqual(delivery_gate.qc_statuses(self.root, done, self.draft.parent, task=self.task), ["UNCERTIFIED"])
        with mock.patch.object(catalog_intake, "qc_status", return_value="UNCERTIFIED"):
            self.assertEqual(delivery_gate.qc_statuses(self.root, done, self.draft.parent, task=self.task), ["UNCERTIFIED"])

    def test_current_qc_schema_is_shared_and_old_report_is_not_certified(self):
        from tools.acceptance import catalog_cut_qc
        self.assertEqual("catalog-agent-qc-v1", catalog_cut_qc.selected_schema(self.task))
        with mock.patch.object(catalog_cut_qc, "_load_current", return_value={}):
            self.assertEqual(catalog_cut_qc.report_status({"schema": "catalog-cut-qc-v1", "status": "PASS"},
                draft=self.draft, task=self.task, report_dir=self.root), "UNCERTIFIED")

    def test_evaluation_rechecks_report_and_frozen_input(self):
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        frozen = evaluation.freeze(self.task, "run1", catalog_intake.selected_inputs(self.task), runtime)
        report = self.root / "report" / "catalog_cut_qc.json"
        put(report, {"draft": str(self.draft), "status": "PASS"})
        refs = [{"draft": "d1", "report": str(report)}]
        with mock.patch.object(catalog_intake, "qc_status", return_value="PASS"), \
             mock.patch.object(evaluation, "runtime_identity", return_value=runtime):
            result = task_review.evaluate_task(self.root / "task", self.task, ["d1"], refs, frozen,
                draft_root=self.draft.parent, runtime_root=self.root,
                package_validator=lambda path: {"ok": True}, read_json=evaluation.read)
            self.assertEqual(result["status"], "PASS")
            qc_proof = next(row for row in result["criteria"] if row["id"] == "VISUAL-QC")
            self.assertEqual(evaluation.read(Path(qc_proof["evidence"][0]["path"]))["response_version"],
                             frozen["content_qc"])
            self.assertTrue(evaluation.verify_receipt({k:v for k,v in result.items() if k != "receipt_path"},
                                                     frozen, self.task, runtime, [self.draft]))
            self.video.write_bytes(b"changed video")
            self.assertFalse(evaluation.verify_receipt({k:v for k,v in result.items() if k != "receipt_path"},
                                                      frozen, self.task, runtime, [self.draft]))

    def test_frozen_review_survives_only_matching_schema(self):
        from tools.acceptance import catalog_cut_qc as cut
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        report = self.root / "proof.json"
        put(report, {"status": "PASS"})
        for category in ("weipin", "general", "unknown"):
            task = dict(self.task, category=category)
            frozen = evaluation.freeze(task, "run1", catalog_intake.selected_inputs(task), runtime)
            self.assertEqual(frozen["content_qc"], cut.selected_schema(task))
            put(self.root / "eval" / "active_contract.json", frozen)
            done = dict(run_id="run1", drafts=["d1"], qc_reports=[dict(draft="d1", report=str(report))])
            with mock.patch.object(catalog_intake, "qc_status", return_value="PASS"), \
                 mock.patch.dict("os.environ", JY_CATALOG_QC_REVIEWER="legacy"):
                self.assertEqual(cut.selected_schema(task), frozen["content_qc"])
                self.assertEqual(delivery_gate.qc_statuses(self.root, done, self.draft.parent, task=task), ["PASS"])
                changed = dict(task, category="zhipin")
                self.assertEqual(delivery_gate.qc_statuses(self.root, done, self.draft.parent, task=changed),
                                 ["UNCERTIFIED"])

    def test_agent_unavailable_retries_same_draft_and_keeps_legacy_report(self):
        work = self.root / "work"
        folder = work / self.task["record_id"]
        reports = folder / "report" / self.draft.name
        old = reports / "catalog_cut_qc.json"
        put(old, {"status": "PASS", "schema": "catalog-cut-qc-v2"})
        original = old.read_bytes()
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        with (mock.patch.object(batch_worker, "WORK", work), mock.patch.object(batch_worker, "SKIP_SHIP", True),
              mock.patch.object(batch_worker, "DRAFTS", self.draft.parent),
              mock.patch.object(batch_worker, "_runtime_facts", return_value={}),
              mock.patch.object(evaluation, "runtime_identity", return_value=runtime),
              mock.patch.object(catalog_flow, "adopt", return_value=self.draft) as build,
              mock.patch.object(catalog_flow, "qc_status", side_effect=lambda report, **kw: report["status"]),
              mock.patch("tools.acceptance.catalog_cut_qc.check", side_effect=[
                  {"status": "UNCERTIFIED", "error": "QC_AGENT_TIMEOUT"}, {"status": "PASS"}]) as inspect):
            first = catalog_flow.process(self.task, stage="build", worker=batch_worker)
            self.assertEqual("qc", first["resume_stage"])
            self.assertEqual("QC_AGENT_TIMEOUT", first["failures"][0]["message"])
            self.assertEqual("QC_OBSERVATION_UNVERIFIED", first["failure_code"])
            self.assertTrue(first["retryable"])
            for _ in range(2):
                resumed = catalog_flow.process(self.task, stage="qc", worker=batch_worker)
                self.assertEqual(first["run_id"], resumed["run_id"])
                self.assertEqual("QC_READY_FOR_DELIVERY", resumed["terminal_state"])
            self.assertEqual(2, inspect.call_count)
            build.assert_called_once()
        self.assertEqual(original, old.read_bytes())
        self.assertEqual("QC_AGENT_TIMEOUT", evaluation.read(next(reports.glob("previous-*.json")))["error"])

    def test_interrupted_catalog_build_resumes_the_same_draft_before_qc(self):
        work = self.root / "work"
        prior = {"input_key": scheduled._input_key(self.task), "build_attempts": 1}
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        with (mock.patch.object(batch_worker, "WORK", work), mock.patch.object(batch_worker, "SKIP_SHIP", True),
              mock.patch.object(batch_worker, "DRAFTS", self.draft.parent),
              mock.patch.object(batch_worker, "_runtime_facts", return_value={}),
              mock.patch.object(evaluation, "runtime_identity", return_value=runtime),
              mock.patch.object(catalog_flow, "qc_status", return_value="PASS"),
              mock.patch("tools.acceptance.catalog_cut_qc.check", return_value={"status": "PASS"})):
            with mock.patch.object(catalog_flow, "adopt", side_effect=subprocess.TimeoutExpired("ffprobe", 1)):
                before = catalog_flow.process(self.task, stage="build", worker=batch_worker)
            self.assertEqual((before["drafts"], before["retryable"], before["resume_stage"]), ([], True, "draft_write"))
            with mock.patch.object(catalog_flow, "_activate", side_effect=TimeoutError("locked")):
                retained = catalog_flow.process(self.task, stage="build", worker=batch_worker)
            self.assertEqual((retained["drafts"], retained["resume_stage"]), (["d1"], "draft_write"))
            self.assertEqual(scheduled._plan(self.task, work.resolve(), prior), ("build", "BOUNDED_TRANSIENT_RETRY"))
            self.assertEqual(scheduled._plan(self.task, work.resolve(), dict(prior, build_attempts=2))[1],
                             "BUILD_RETRY_LIMIT")
            self.assertFalse(batch_dispatch._qc_pending(self.task, work))
            recovered = catalog_flow.process(self.task, stage="build", worker=batch_worker)
            self.assertEqual((recovered["drafts"], recovered["terminal_state"]), (["d1"], "QC_READY_FOR_DELIVERY"))
            self.assertTrue((work / "rec1" / "eval" / "active_contract.json").is_file())

    def test_failed_v1_can_be_revised_and_delivery_reuses_frozen_run(self):
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        draft2 = self.draft.parent / "d2"
        draft2.mkdir()
        edl2 = self.root / "edl2.json"
        put(edl2, self.timeline)
        task2 = {**self.task, "catalog_draft": {"draft": str(draft2), "edl": str(edl2)}}
        work = self.root / "work"
        td = work / "rec1"
        def fake_check(draft, task, directory):
            return {"draft": str(draft), "status": "FAIL" if Path(draft).name == "d1" else "PASS"}
        def fake_status(report, **kwargs):
            return report.get("status", "UNCERTIFIED")
        delivery_runs = []
        def fake_delivery(task_dir, task, drafts, reports):
            active = evaluation.read(task_dir / "eval" / "active_contract.json")
            delivery_runs.append(active["run_id"])
            if len(delivery_runs) == 1:
                return {"ok": False, "reason": "synthetic_interruption"}
            current = evaluation.read(task_dir / "done.json")
            put(task_dir / "done.json", dict(current, status="OK", distribution_status="SHIPPED_VERIFIED"))
            return {"ok": True}
        with mock.patch.object(batch_worker, "WORK", work), \
             mock.patch.object(batch_worker, "DRAFTS", self.draft.parent), \
             mock.patch.object(batch_worker, "SKIP_SHIP", True), \
             mock.patch.object(batch_worker, "_runtime_facts", return_value={}), \
             mock.patch.object(batch_worker, "finalize_closed_loop", side_effect=fake_delivery), \
             mock.patch.object(evaluation, "runtime_identity", return_value=runtime), \
             mock.patch.object(catalog_flow, "windows_check", return_value={"status": "PASS"}), \
             mock.patch.object(catalog_flow, "qc_status", side_effect=fake_status), \
             mock.patch("tools.acceptance.catalog_cut_qc.check", side_effect=fake_check):
            first = catalog_flow.process(self.task, stage="build", worker=batch_worker)
            self.assertEqual(first["qc_reports"][0]["status"], "FAIL")
            old_run = first["run_id"]
            stage, reason = scheduled._plan(task2, work.resolve(), {"input_key": scheduled._input_key(self.task)})
            self.assertEqual((stage, reason), ("build", "CATALOG_NEW_DRAFT_REVISION"))
            policy = RuntimePolicy(task_workers=1, prep_workers=1, slot_dir=str(self.root / "revision-slots"))
            runner = mock.Mock(return_value={"status": "PARTIAL"})
            with mock.patch.object(batch_dispatch, "_production_preflight", return_value={"ready": True, "runtime": {}}):
                rows = batch_dispatch.dispatch([task2], work=work, policy=policy,
                    runner=runner)
            self.assertEqual(rows[0]["stage"], "build")
            self.assertEqual(runner.call_args.args[1], "build")
            with mock.patch.object(batch_worker, "_save_frozen_task", side_effect=OSError("interrupted")):
                retained = catalog_flow.process(task2, stage="build", worker=batch_worker)
            self.assertEqual(retained["run_id"], old_run)
            self.assertEqual(retained["attempt_error"], "interrupted")
            self.assertEqual(evaluation.read(td / "done.json")["run_id"], old_run)
            self.assertEqual(evaluation.read(td / "catalog_revision_pending.json")["status"], "PENDING")
            self.assertEqual(scheduled._plan(task2, work.resolve(), {"input_key": scheduled._input_key(task2)})[0], "build")
            revised = catalog_flow.process(task2, stage="build", worker=batch_worker)
            self.assertEqual(revised["qc_reports"][0]["status"], "PASS")
            new_run = revised["run_id"]
            self.assertNotEqual(old_run, new_run)
            self.assertEqual(revised["parent_run_id"], old_run)
            self.assertEqual(evaluation.read(td / "eval" / old_run / "catalog_prior_done.json")["run_id"], old_run)
            self.assertTrue((td / "report" / "d1" / "catalog_agent_qc.json").exists())
            self.assertTrue((td / "report" / "d2" / "catalog_agent_qc.json").exists())
            self.assertFalse(catalog_flow.revision_allowed({**task2, "script": "变更文案"}, td, revised))
            with mock.patch.object(batch_worker, "SKIP_SHIP", False):
                with mock.patch.dict("os.environ", {"JY_DISPATCH_DELIVERY_RUN": old_run}):
                    stale = catalog_flow.process(task2, stage="delivery", worker=batch_worker)
                    self.assertEqual(stale["attempt_error"], "CATALOG_DELIVERY_HANDOFF_CHANGED")
                    self.assertEqual(evaluation.read(td / "done.json"), revised)
                with mock.patch.dict("os.environ", {"JY_DISPATCH_DELIVERY_RUN": new_run}):
                    interrupted = catalog_flow.process(task2, stage="delivery", worker=batch_worker)
                self.assertEqual(interrupted["resume_stage"], "delivery")
                self.assertEqual(interrupted["run_id"], new_run)
                completed = catalog_flow.process(task2, stage="delivery", worker=batch_worker)
            self.assertEqual(completed["status"], "OK")
            self.assertEqual(completed["terminal_state"], "DELIVERED")
            self.assertIsNone(completed["resume_stage"])
            self.assertEqual(completed["run_id"], new_run)
            self.assertEqual(delivery_runs, [new_run, new_run])
            self.assertFalse(catalog_flow.revision_allowed(self.task, td, completed))

    def test_catalog_finalizer_reaches_verified_archive_and_table_readback(self):
        """Exercise real local gates; transport and provider are offline fixtures."""
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "color=c=white:s=64x64:r=30:d=1", "-an", "-c:v", "mpeg4",
                        "-y", str(self.video)], check=True, capture_output=True)
        self.assertFalse((self.draft / "media").exists())
        task = dict(self.task, title="测试订单", category="纸品", product="棉柔巾", row=344,
                    lark_table_id="fixture-table")
        task_dir = self.root / "work" / "rec1"
        task_dir.mkdir(parents=True)
        put(task_dir / "task.json", task)
        runtime = {"tool_version": "test", "visual_policy_version": "test",
                   "package_sha256": "a" * 64, "visual_policy_sha256": "b" * 64}
        frozen = evaluation.freeze(task, "catalog-run", catalog_intake.selected_inputs(task), runtime)
        put(task_dir / "eval" / "active_contract.json", frozen)
        report = task_dir / "report" / "d1" / "catalog_cut_qc.json"
        put(report, {"status": "PASS", "draft": str(self.draft)})
        refs = [{"draft": "d1", "status": "PASS", "report": str(report)}]
        share = self.root / "simulated-share"
        named = Path("棉柔巾AI智能剪辑Rev1任务344")
        reference, target = draft_delivery.delivery_paths(share, named)
        state = {"脚本文案": task["script"], "视频标题": task["title"], "配音名称": task["voice"],
                 "分镜素材": task["material_dir"], "草稿文件": None, "任务状态": ["待完成"]}
        calls = []
        real_subprocess_run = subprocess.run
        def ship(source, *, task_dir, frozen, delivery_path):
            self.assertEqual(delivery_path, named)
            draft_delivery.archive_shared_copy(source, reference)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(reference, target)
            draft_delivery.verify_shared(target, reference)
            return {"rc": 0, "receipt": {"status": "VERIFIED", "draft_name": source.name,
                "task_id": frozen["task_id"], "run_id": frozen["run_id"], "contract_hash": frozen["contract_hash"],
                "source_output_sha256": evaluation.output_identity([source])["sha256"], "nas_target": str(target),
                "delivery_path": delivery_path.as_posix(),
                "transformed_tree_sha256": tree_identity(target)["sha256"],
                "shared_reference_root": str(reference),
                "shared_media_references_verified": True}}
        def lark(args, **kwargs):
            if Path(args[0]).name.lower().startswith("ffprobe"):
                return real_subprocess_run(args, **kwargs)
            calls.append(args[1])
            if "+record-batch-update" in args:
                body = json.loads(args[args.index("--json") + 1])
                state.update(body["update_records"]["rec1"])
                value = {"ok": True}
            else:
                value = {"ok": True, "data": {"record_id_list": ["rec1"], "fields": list(state),
                                                 "data": [list(state.values())]}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(value, ensure_ascii=False), stderr="")
        policy = ROOT / "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json"
        context = finalization.DeliveryContext(self.draft.parent, ROOT, ROOT / "doubao-jianying-orchestrator",
            self.root / "work", ROOT, ROOT / "tools" / "closed_loop.py", policy, "fixture-python")
        def evaluate(task_dir, task, drafts, reports, contract):
            return task_review.evaluate_task(task_dir, task, drafts, reports, contract,
                draft_root=self.draft.parent, runtime_root=ROOT, package_validator=batch_worker.validate_draft_package,
                read_json=evaluation.read)
        def closed(args, **kwargs):
            cmd = args[2]
            candidate = Path(args[args.index("--done-json") + 1])
            if cmd == "archive-parent":
                result = closed_loop.archive_parent(task_dir / "task.json", candidate, policy)
                ok = result.get("verified") is True
            else:
                with mock.patch.object(closed_loop.subprocess, "run", side_effect=lark):
                    result = closed_loop.table_update(task_dir / "task.json", candidate, policy)
                ok = result.get("ok") is True
            return SimpleNamespace(returncode=0 if ok else 2, stdout=json.dumps(result, ensure_ascii=False), stderr="")
        with mock.patch.object(catalog_intake, "qc_status", return_value="PASS"), \
             mock.patch.object(catalog_intake, "_media_probe", side_effect=self.real_media_probe), \
             mock.patch.object(evaluation, "runtime_identity", return_value=runtime), \
             mock.patch.object(closed_loop, "DRAFTS", self.draft.parent), \
             mock.patch.object(closed_loop, "lark_cli_executable", return_value="fixture"), \
             mock.patch("tools.lark_command.command", side_effect=lambda args, **kwargs: args), \
             mock.patch.dict(os.environ, {"LARK_BASE_TOKEN": "fixture-token", "LARK_ACTOR": "user"}):
            result = finalization.finalize_closed_loop(task_dir, task, ["d1"], refs, context=context,
                read_json=batch_worker._read_json, evaluate=evaluate, validate_package=batch_worker.validate_draft_package,
                ship=ship, run=closed, verify_shared=draft_delivery.verify_shared, tree_identity=tree_identity)
            self.assertTrue(result.get("ok"), result)
            self.assertEqual(state["草稿文件"], str(target))
            done_path, task_path = task_dir / "done.json", task_dir / "task.json"
            self.assertTrue(closed_loop.audit(task_path, done_path, policy)["eligible"])

            original_video = self.video.with_suffix(".saved")
            fallback = self.draft / "media" / self.video.name
            self.video.rename(original_video)
            fallback.parent.mkdir()
            shutil.copyfile(original_video, fallback)
            try:
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertFalse(audit["eligible"])
                self.assertIn("PACKAGE_INCOMPLETE", audit["reasons"])
                self.assertEqual(closed_loop.archive_parent(task_path, done_path, policy)["status"], "BLOCKED")
            finally:
                fallback.unlink()
                fallback.parent.rmdir()
                original_video.rename(self.video)

            source_bytes = self.video.read_bytes()
            try:
                self.video.write_bytes(b"modified source")
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertFalse(audit["eligible"])
            finally:
                self.video.write_bytes(source_bytes)
            target_media = next((target / "media").iterdir())
            target_bytes = target_media.read_bytes()
            try:
                target_media.write_bytes(b"modified distributed media")
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertFalse(audit["eligible"])
                self.assertTrue(any(reason.startswith("DISTRIBUTION_") for reason in audit["reasons"]))
            finally:
                target_media.write_bytes(target_bytes)
            reference_media = reference / "media" / target_media.name
            reference_bytes = reference_media.read_bytes()
            try:
                reference_media.write_bytes(b"modified referenced media")
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertFalse(audit["eligible"])
                self.assertTrue(any(reason.startswith("DISTRIBUTION_") for reason in audit["reasons"]))
            finally:
                reference_media.write_bytes(reference_bytes)

            done = evaluation.read(done_path)
            try:
                put(done_path, dict(done, distribution_receipts=[]))
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertIn("DISTRIBUTION_RECEIPTS_MISSING", audit["reasons"])
                forged = dict(done["distribution_receipts"][0], shared_reference_root=str(share / "wrong"))
                body = {key: value for key, value in forged.items()
                        if key not in {"receipt_path", "receipt_sha256"}}
                forged["receipt_sha256"] = evaluation.digest(body)
                put(done_path, dict(done, distribution_receipts=[forged]))
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertIn("DISTRIBUTION_RECEIPT_INVALID:d1", audit["reasons"])
                forged = dict(done["distribution_receipts"][0], delivery_path="rec2/" + named.name)
                body = {key: value for key, value in forged.items()
                        if key not in {"receipt_path", "receipt_sha256"}}
                forged["receipt_sha256"] = evaluation.digest(body)
                put(done_path, dict(done, distribution_receipts=[forged]))
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertIn("DISTRIBUTION_READBACK_INVALID:d1", audit["reasons"])
                put(done_path, dict(done, nas_links=[str(share / "d1")]))
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertIn("DISTRIBUTION_LINKS_MISMATCH", audit["reasons"])
            finally:
                put(done_path, done)
            self.assertTrue(closed_loop.audit(task_path, done_path, policy)["eligible"])
            self.assertFalse(closed_loop.package_check(self.draft)["ok"])
            put(task_path, {key: value for key, value in task.items() if key != "catalog_draft"})
            try:
                audit = closed_loop.audit(task_path, done_path, policy)
                self.assertIn("PACKAGE_INCOMPLETE", audit["reasons"])
            finally:
                put(task_path, task)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["table"]["status"], "TABLE_UPDATE_VERIFIED")
        self.assertEqual(calls, ["+record-get", "+record-batch-update", "+record-get"])
        self.assertEqual(evaluation.read(task_dir / "done.json")["status"], "OK")


    def test_terminal_schema_pending_needs_identical_receipts(self):
        d = self.root / "record"
        old = dict(record_id=d.name, script="text", catalog_draft=dict(edl="old", draft="old"))
        candidate = dict(old, catalog_draft=dict(edl="new", draft="new"))
        put(d / "task.json", old)
        media = d / "media"
        media.write_bytes(b"original")
        runtime = dict(tool_version="tool", visual_policy_version="policy",
                       package_sha256="0"*64, visual_policy_sha256="1"*64)
        parent, active = [evaluation.freeze(old, run, [media], runtime) for run in ("parent", "run")]
        for contract in (parent, active):
            put(d / "eval" / contract["run_id"] / "contract.json", contract)
        put(d / "eval/active_contract.json", active)
        pending = dict(status="PENDING", run_id="run", task_sha256=evaluation.digest(old),
                       prior_contract_hash=parent["contract_hash"])
        put(d / "catalog_revision_pending.json", pending)
        error = "QWEN_REQUEST_FAILED:SCHEMA_INVALID"
        done = dict(status="PARTIAL", record_id=d.name, run_id="run", parent_run_id="parent",
                    manifest_sha256=evaluation.digest(old), terminal_state="UNCERTIFIED", error=error,
                    failures=[dict(phase="catalog_intake", type="error", message=error,
                                   retryable=False, resume_stage=None)])
        allowed = catalog_flow.revision_allowed
        self.assertFalse(allowed(candidate, d, done))
        put(d / "report/catalog-run-run-attempt/result.json", done)
        self.assertTrue(allowed(candidate, d, done))
        for delta in (dict(run_id="other"), dict(nas_links=["duplicate"]), dict(error="timeout")):
            self.assertFalse(allowed(candidate, d, dict(done, **delta)))
        self.assertFalse(allowed(dict(candidate, script="changed"), d, done))
        media.write_bytes(b"changed")
        self.assertFalse(allowed(candidate, d, done))


if __name__ == "__main__":
    unittest.main()
