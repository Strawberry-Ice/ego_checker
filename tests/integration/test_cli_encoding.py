from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import io
from types import SimpleNamespace
import unittest
import tempfile
from pathlib import Path
import sys
from unittest.mock import patch

from tests.fixtures.recording_fixture import create_recording_fixture

import ego_checker.app.cli as main


class WindowsOutputTests(unittest.TestCase):
    def test_redirected_chinese_output_works_on_english_windows(self):
        output = io.BytesIO()
        stream = io.TextIOWrapper(output, encoding='cp1252')
        with patch.object(main, 'sys', SimpleNamespace(platform='win32', stdout=stream, stderr=None)):
            main.configure_windows_output()
        stream.write('Part 总数=2 正常=1 异常=1\n')
        stream.flush()
        self.assertEqual(output.getvalue().decode('utf-8').splitlines(), ['Part 总数=2 正常=1 异常=1'])

    def test_linux_output_encoding_is_preserved(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding='latin-1')
        with patch.object(main, 'sys', SimpleNamespace(platform='linux', stdout=stream, stderr=None)):
            main.configure_windows_output()
        self.assertEqual(stream.encoding, 'latin-1')

    def test_windowed_cli_generates_reports_without_standard_streams(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = create_recording_fixture(Path(tmp) / 'recordings')
            output = Path(tmp) / 'output'
            with patch.object(main.sys, 'stdout', None), patch.object(main.sys, 'stderr', None):
                main.configure_windows_output()
                code = main.run_cli([str(sample), '--out', str(output)])
            # The fixture includes a real bad video part: FAIL (1). Unknown audio
            # is diagnostic under the current README, not execution ERROR (2).
            self.assertEqual(code, 1)
            reports=list(output.glob('*.html'))
            self.assertEqual(len(reports), 1)
            self.assertEqual(set(output.iterdir()),set(reports))
            # The two fixture directories are different series, not adjacent parts.
            self.assertNotIn('id="segment-boundaries"',reports[0].read_text(encoding='utf-8'))
            self.assertNotIn('id="analysis-evidence"',reports[0].read_text(encoding='utf-8'))
            self.assertFalse((output / '跨段边界测试报告.html').exists())
