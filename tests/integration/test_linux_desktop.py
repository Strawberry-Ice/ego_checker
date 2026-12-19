"""Validate actual desktop-launch parsing without building or registering an app."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from tools.desktop.launcher import write_desktop_entry


class LinuxDesktopTests(unittest.TestCase):
    def test_missing_target_does_not_publish_launcher(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / 'EGOChecker.desktop'
            with self.assertRaises(ValueError):
                write_desktop_entry(output, [root / 'missing'], root / 'missing.png')
            self.assertFalse(output.exists())

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('gio')
                         and shutil.which('desktop-file-validate'), 'requires Linux desktop tools')
    def test_gio_launch_preserves_special_paths_without_a_terminal(self):
        with tempfile.TemporaryDirectory(prefix='checker-desktop-') as temporary:
            root = Path(temporary) / '录制目录 with "quotes" $cash `tick` %f \\slash'
            root.mkdir()
            script = root / 'capture.py'
            result = root / 'result.json'
            script.write_text(
                'import json,os,sys\nfrom pathlib import Path\n'
                'Path(os.environ["CHECKER_LAUNCH_RESULT"]).write_text('
                'json.dumps({"argv":sys.argv,"tty":os.isatty(0)}),encoding="utf-8")\n',
                encoding='utf-8')
            icon = root / 'icon.png'
            shutil.copy2(Path(__file__).resolve().parents[2] / 'src/ego_checker/resources/app_icon.png', icon)
            desktop = write_desktop_entry(root / 'EGOChecker.desktop', [Path(sys.executable), script], icon)
            contents = desktop.read_text(encoding='utf-8')
            self.assertIn('Terminal=false\n', contents)
            self.assertIn('StartupWMClass=EGOChecker\n', contents)
            self.assertNotIn('\r', contents)
            subprocess.run(['desktop-file-validate', str(desktop)], check=True,
                           capture_output=True, timeout=10)
            subprocess.run(['gio', 'launch', str(desktop)], check=True,
                           env=dict(os.environ, CHECKER_LAUNCH_RESULT=str(result)),
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            deadline = time.monotonic() + 5
            while not result.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            data = json.loads(result.read_text(encoding='utf-8'))
            self.assertEqual(data['argv'], [str(script)])
            self.assertFalse(data['tty'])


if __name__ == '__main__':
    unittest.main()
