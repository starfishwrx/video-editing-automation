import json
import sys
import tempfile
import unittest

from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import draft_safety, migration, platform_env

from orchestrator import ship_distribute
from tools import nas_portable


class ShipMetadataGateTests(unittest.TestCase):
    def _draft(self, root):
        draft = root / "Windows Local"
        (draft / "media").mkdir(parents=True)
        (draft / "media" / "clip.mov").write_bytes(b"video")
        info = {
            "id": "DRAFT-ID", "name": draft.name,
            "platform": {"os": "windows"},
            "last_modified_platform": {"os": "windows"},
            "tracks": [],
            "materials": {"videos": [{"name": "clip.mov",
                                      "path": "C:/old/drafts/Windows Local/media/clip.mov"}],
                          "audios": [], "images": [], "gifs": []},
        }
        (draft / "draft_info.json").write_text(json.dumps(info), encoding="utf-8")
        (draft / "draft_meta_info.json").write_text("{}", encoding="utf-8")
        return draft

    def test_windows_local_ship_aligns_sidecar_identity_and_keeps_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = self._draft(Path(tmp))
            self.assertEqual(ship_distribute.rewrite(str(draft), "local"), 1)
            info = json.loads((draft / "draft_info.json").read_text())
            meta = json.loads((draft / "draft_meta_info.json").read_text())
            self.assertEqual(info["platform"]["os"], "windows")
            self.assertEqual(info["last_modified_platform"]["os"], "windows")
            self.assertEqual(meta["draft_id"], info["id"])
            self.assertEqual(meta["draft_name"], draft.name)
            self.assertEqual(meta["draft_fold_path"], str(draft))
            self.assertEqual(meta["draft_root_path"], str(draft.parent))
            self.assertEqual(info["materials"]["videos"][0]["path"], str(draft / "media" / "clip.mov"))

    def test_removed_or_unknown_style_is_rejected_before_draft_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = self._draft(Path(tmp))
            snapshot = {str(path.relative_to(draft)): path.read_bytes()
                        for path in draft.rglob("*") if path.is_file()}
            for style in ("mac", "invalid", "", None):
                with self.subTest(style=style), mock.patch.object(nas_portable, "inspect") as inspect:
                    with self.assertRaisesRegex(ValueError, "UNSUPPORTED_SHIP_STYLE"):
                        ship_distribute.rewrite(str(draft), style)
                    inspect.assert_not_called()
                    self.assertEqual({str(path.relative_to(draft)): path.read_bytes()
                                      for path in draft.rglob("*") if path.is_file()}, snapshot)

    def test_invalid_sidecar_blocks_before_material_paths_change(self):
        for content, exception, error in (
            ("not-json", nas_portable.TransportError, "ENCRYPTED_DOCUMENT"),
            ("[]", RuntimeError, "DRAFT_META_INFO_INVALID"),
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                draft = self._draft(Path(tmp))
                info = draft / "draft_info.json"
                original = info.read_bytes()
                (draft / "draft_meta_info.json").write_text(content, encoding="utf-8")
                with self.assertRaises(exception) as caught:
                    ship_distribute.rewrite(str(draft), "local")
                if isinstance(caught.exception, nas_portable.TransportError):
                    self.assertEqual(caught.exception.code, error)
                else:
                    self.assertIn(error, str(caught.exception))
                self.assertEqual(info.read_bytes(), original)


class CapacityTests(unittest.TestCase):


    def test_package_receipt_reads_named_metadata_in_either_checksum_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metadata = root / "SKILL_PACKAGE.json"
            metadata.write_text('{"version":"v1.5.3"}', encoding="utf-8")
            digest = __import__("hashlib").sha256(metadata.read_bytes()).hexdigest()
            for marker in (" ", "*"):
                with self.subTest(marker=marker):
                    (root / "PACKAGE_CONTENTS.sha256").write_text(
                        f"deadbeef  unrelated.md\n{digest} {marker}SKILL_PACKAGE.json\n", encoding="ascii")
                    with mock.patch.object(platform_env, "SKILLS_ROOT", root), \
                         mock.patch.object(platform_env, "SKILL_DIR", root / "doubao-jianying-orchestrator"), \
                         mock.patch.object(platform_env, "IS_WIN", False):
                        report = platform_env.package_installation_report()
                    self.assertTrue(report["integrity_ok"])
    def test_versioned_windows_install_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "11.3.0.14362" / "JianyingPro.exe"
            exe.parent.mkdir()
            exe.write_bytes(b"binary")
            with mock.patch.object(platform_env, "IS_WIN", True), \
                 mock.patch.object(platform_env, "IS_MAC", False), \
                 mock.patch.object(platform_env, "_jianying_install_roots", return_value=[root]), \
                 mock.patch.object(platform_env, "_windows_file_version", return_value="11.3.0.14362"), \
                 mock.patch.object(platform_env, "_jianying_process_count", return_value=0):
                report = platform_env.jianying_installation_report()
            self.assertEqual(report["executable"], str(exe.resolve()))
            self.assertEqual(report["version"], "11.3.0.14362")

    def test_windows_custom_draft_library_wins_over_local_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "JianyingPro Drafts"
            root.mkdir()
            output = "\n    currentCustomDraftPath    REG_SZ    " + str(root) + "\n"
            completed = mock.Mock(stdout=output)
            with mock.patch.object(platform_env, "IS_WIN", True), \
                 mock.patch.object(platform_env, "IS_MAC", False), \
                 mock.patch.object(platform_env.subprocess, "run", return_value=completed), \
                 mock.patch.dict(platform_env.os.environ,
                                 {"JY_DRAFTS_ROOT": "", "JY_PROJECTS_ROOT": ""}, clear=False):
                selected, source = platform_env.find_drafts_root_detail()
            self.assertEqual(selected, root.resolve())
            self.assertEqual(source, "windows_registry:currentCustomDraftPath")

    def test_draft_root_explicit_override_has_highest_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "operator-selected"
            root.mkdir()
            with mock.patch.dict(platform_env.os.environ, {"JY_DRAFTS_ROOT": str(root)}, clear=False):
                selected, source = platform_env.find_drafts_root_detail()
            self.assertEqual(selected, root.resolve())
            self.assertEqual(source, "env:JY_DRAFTS_ROOT")


class DraftRootSafetyTests(unittest.TestCase):
    def test_existing_drafts_root_is_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(draft_safety.drafts_root_access_issues(Path(tmp)), [])

    def test_file_is_not_accepted_as_drafts_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "not-a-directory"
            path.write_text("x", encoding="utf-8")
            issues = draft_safety.drafts_root_access_issues(path)
            self.assertEqual(len(issues), 1)
            self.assertIn("不是目录", issues[0])

    def test_new_draft_sidecar_matches_content_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            editor_root = Path(__file__).resolve().parents[2] / "jianying-editor"
            sys.path.insert(0, str(editor_root / "scripts"))
            from jy_wrapper import JyProject

            project = JyProject("metadata_probe", drafts_root=tmp, overwrite=True)
            project.save()
            draft = Path(project.draft_dir)
            info = json.loads((draft / "draft_info.json").read_text(encoding="utf-8"))
            meta = json.loads((draft / "draft_meta_info.json").read_text(encoding="utf-8"))
            self.assertTrue(info["id"])
            self.assertEqual(info["name"], "metadata_probe")
            self.assertEqual(meta["draft_id"], info["id"])
            self.assertEqual(meta["draft_name"], info["name"])
            self.assertEqual(Path(meta["draft_fold_path"]).resolve(), draft.resolve())
            self.assertEqual(draft_safety.post_write_validate(draft), [])


class TrackContractTests(unittest.TestCase):
    def _draft(self, root: Path, *, standard_text: bool, include_bgm: bool) -> Path:
        draft = root / "draft"
        draft.mkdir()
        video = root / "video.mov"
        narration = root / "narration.ogg"
        bgm = root / "bgm.m4a"
        for path in (video, narration, bgm):
            path.write_bytes(b"media")
        video_id, narration_id, bgm_id, text_id = "v", "n", "b", "t"
        if standard_text:
            text_material = {"id": text_id, "type": "text",
                             "content": json.dumps({"text": "测试字幕"}, ensure_ascii=False)}
        else:
            text_material = {"id": text_id, "type": "title", "text": "测试字幕",
                             "text_style": {"font_size": 12}}
        materials = {
            "videos": [{"id": video_id, "type": "video", "path": str(video)}],
            "audios": [
                {"id": narration_id, "type": "extract_music", "path": str(narration)},
                {"id": bgm_id, "type": "extract_music", "path": str(bgm)},
            ],
            "texts": [text_material],
        }
        one = lambda mid: {"material_id": mid,
                           "target_timerange": {"start": 0, "duration": 1_000_000}}
        tracks = [
            {"type": "video", "name": "Video_BRoll", "segments": [one(video_id)]},
            {"type": "audio", "name": "Narration", "segments": [one(narration_id)]},
            {"type": "text", "name": "Subtitles", "segments": [one(text_id)]},
        ]
        if include_bgm:
            tracks.append({"type": "audio", "name": "BGM", "segments": [one(bgm_id)]})
        payload = {"id": "draft-id", "name": "draft", "materials": materials,
                   "tracks": tracks}
        (draft / "draft_info.json").write_text(json.dumps(payload), encoding="utf-8")
        (draft / "draft_meta_info.json").write_text(json.dumps({
            "draft_id": "draft-id", "draft_name": "draft",
            "draft_fold_path": str(draft),
        }), encoding="utf-8")
        return draft

    def test_hand_written_title_text_without_bgm_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = self._draft(Path(tmp), standard_text=False, include_bgm=False)
            issues = draft_safety.post_write_validate(draft, expected_tracks={
                "video_segments": 1, "narration_segments": 1,
                "subtitle_segments": 1, "bgm_required": True, "bgm_segments": 1,
            })
            joined = " | ".join(issues)
            self.assertIn("BGM轨道片段数不符", joined)
            self.assertIn("字幕第 1 条素材类型不是标准", joined)
            self.assertIn("缺少可解析的 content.text", joined)

    def test_complete_standard_four_track_draft_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = self._draft(Path(tmp), standard_text=True, include_bgm=True)
            self.assertEqual(draft_safety.post_write_validate(draft, expected_tracks={
                "video_segments": 1, "narration_segments": 1,
                "subtitle_segments": 1, "bgm_required": True, "bgm_segments": 1,
            }), [])


class MigrationTests(unittest.TestCase):
    def test_plain_draft_does_not_enter_migration_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "plain"
            draft.mkdir()
            (draft / "draft_info.json").write_text("{}", encoding="utf-8")
            result = migration.migrate_encrypted(draft, "copy")
            self.assertEqual(result["status"], "MIGRATION_NOT_REQUIRED")

    def test_encrypted_draft_requires_official_client(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(migration, "IS_WIN", False), \
             mock.patch.object(migration, "environment_report", return_value={}), \
             mock.patch.object(migration, "find_drafts_root", return_value=Path(tmp) / "drafts"):
            source = Path(tmp) / "encrypted"
            source.mkdir()
            (source / "draft_info.json").write_bytes(b"AES-CIPHERTEXT")
            result = migration.migrate_encrypted(source, "copy")
            self.assertEqual(result["status"], "OFFICIAL_COPY_UI_UNAVAILABLE")
            self.assertIn("crypto_key_store.dat", " ".join(result["instructions"]))


if __name__ == "__main__":
    unittest.main()
