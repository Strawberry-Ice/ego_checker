from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import ego_checker.media.video as fe


class FfmpegRuntimeTests(unittest.TestCase):
    def test_windows_uses_executable_next_to_bundled_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / 'ego_checker.media.video.py'
            exe = Path(tmp) / 'ffmpeg.exe'
            exe.write_bytes(b'MZ')
            with patch.object(fe, 'application_directory', return_value=Path(tmp)), patch.object(fe, 'os', SimpleNamespace(name='nt')):
                self.assertEqual(fe.ffmpeg_command(), str(exe))

    def test_windows_without_bundle_falls_back_to_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(fe, 'application_directory', return_value=Path(tmp)), patch.object(fe, 'os', SimpleNamespace(name='nt')):
                self.assertEqual(fe.ffmpeg_command(), 'ffmpeg')

    def test_linux_does_not_try_to_execute_windows_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'ffmpeg.exe').write_bytes(b'MZ')
            with patch.object(fe, 'application_directory', return_value=Path(tmp)), patch.object(fe, 'os', SimpleNamespace(name='posix')):
                self.assertEqual(fe.ffmpeg_command(), 'ffmpeg')
