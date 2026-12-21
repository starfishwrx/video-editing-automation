from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from orchestrator.media.temporal_samples import prepare,validate
from orchestrator.media.action_frames import identity, monotonic_pts, probe

FFMPEG=shutil.which('ffmpeg');FFPROBE=shutil.which('ffprobe')
FONT=next((Path(p)for p in ('C:/Windows/Fonts/arial.ttf','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')if Path(p).is_file()),None)


class ActionSourcePtsTests(unittest.TestCase):
    def test_rounding_ties_and_one_frame_reversals_are_repaired(self):
        self.assertEqual(monotonic_pts([0, 33333, 33333, 66667]), [0, 33333, 33334, 66667])
        self.assertEqual(monotonic_pts([0, 16667, 16666]), [0, 16667, 16668])

    def test_large_reversal_stays_an_error(self):
        with self.assertRaisesRegex(ValueError, "ACTION_SOURCE_PTS_NOT_STRICTLY_INCREASING"):
            monotonic_pts([0, 100_000, 50_000])

@unittest.skipUnless(FFMPEG and FFPROBE and FONT,'FFmpeg, ffprobe and a fixture font are required')
class TemporalSampleMediaTests(unittest.TestCase):
    def test_owned_proxy_and_numbered_frames_keep_observed_source_pts(self):
        with tempfile.TemporaryDirectory()as tmp:
            root=Path(tmp);original=root/'original.mp4'
            subprocess.run([FFMPEG,'-v','error','-nostdin','-f','lavfi','-i',
                'testsrc2=size=108x192:rate=60:duration=1','-c:v','libx264','-pix_fmt','yuv420p',str(original)],
                check=True,capture_output=True,timeout=30)
            before=identity(original)
            samples=prepare(original,root/'samples',ffmpeg=FFMPEG,ffprobe=FFPROBE,font_path=FONT)
            self.assertEqual(identity(original),before);self.assertEqual(samples['original'],before)
            self.assertNotEqual(samples['source']['path'],str(original))
            self.assertEqual([f['source_frame']for f in samples['frames']],list(range(0,60,6)))
            self.assertEqual([f['pts_us']for f in samples['frames']],list(range(0,1_000_000,100_000)))
            self.assertEqual(len(probe(samples['video']['path'],root,ffprobe=FFPROBE)['frames']),10)
            self.assertEqual(validate(samples),samples)
            with self.assertRaises(FileExistsError):prepare(original,root/'samples',ffmpeg=FFMPEG,ffprobe=FFPROBE,font_path=FONT)
            self.assertEqual(identity(original),before)


if __name__=='__main__':unittest.main()
