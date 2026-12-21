from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import build_manifest as builder

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "doubao-jianying-orchestrator"))
from orchestrator import __version__  # noqa: E402


class ReleaseVersionTests(unittest.TestCase):
    def test_published_entrypoint_help_returns_success(self):
        package = json.loads((ROOT / "SKILL_PACKAGE.json").read_text(encoding="utf-8"))
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / package["entrypoint"]), "--help"],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("build", result.stdout)

    def test_package_and_components_share_current_version(self):
        package = json.loads((ROOT / "SKILL_PACKAGE.json").read_text(encoding="utf-8"))
        policy = json.loads((ROOT / "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json").read_text(encoding="utf-8"))
        current = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(package["version"], "v" + current)
        for component in ("jianying-editor", "doubao-jianying-orchestrator"):
            self.assertEqual((ROOT / component / "VERSION").read_text(encoding="utf-8").strip(), current)
        self.assertEqual(__version__, current)
        self.assertEqual(policy["video_tool_version"], current)

    def test_credentials_are_environment_bound(self):
        paths = [
            ROOT / "RULES.md",
            ROOT / "jy_poll.ps1",
            ROOT / "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json",
            ROOT / "tools" / "workflow" / "closed_loop.py",
            ROOT / "run_task.template.ps1",
        ]
        text = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in paths)
        self.assertNotRegex(text, r"--base-token\s+[A-Za-z0-9]{8,}")
        self.assertNotRegex(text, r"NAS_PASSWORD\s*=\s*['\"][^$'\"]+['\"]")

    @staticmethod
    def _resources(root):
        for relative in builder.REQUIRED_RUNTIME_RESOURCES:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n", encoding="utf-8")

    def test_manifest_binds_version_and_ships_source_without_private_data(self):
        source = "doubao-jianying-orchestrator/orchestrator/media/frames.py"
        self.assertIn(ROOT / source, builder.files())
        private = ("jianying-editor/data/cloud_music_library.csv", "jianying-editor/.cache/cloud/a.json",
                   "logs/a.json", "reports/a.json", ".jy_run/a.json", "media/private.json",
                   "doubao-jianying-orchestrator/bin/ffmpeg.exe",
                   "doubao-jianying-orchestrator/orchestrator/media/media/private.json")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(builder, "ROOT", Path(tmp)):
            root = Path(tmp)
            (root / "VERSION").write_text("9.8.7\n", encoding="utf-8")
            self._resources(root)
            for name in (*private, source):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                builder.main()
            manifest = json.loads((root / "release-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "9.8.7")
            self.assertEqual(manifest["release_id"], "video-v9.8.7")
            included = {row["path"] for row in manifest["files"]}
            self.assertFalse(included.intersection(private))
            self.assertTrue({source, *builder.REQUIRED_RUNTIME_RESOURCES}.issubset(included))
            self.assertTrue(all((root / relative).is_file() for relative in private))

    def test_missing_catalog_cannot_be_blessed_by_regenerating_the_manifest(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(builder, "ROOT", Path(tmp)):
            for relative in builder.REQUIRED_RUNTIME_RESOURCES:
                self._resources(builder.ROOT)
                (builder.ROOT / relative).unlink()
                with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, "PACKAGE_RUNTIME_RESOURCE_MISSING"):
                    builder.main()


if __name__ == "__main__":
    unittest.main()
