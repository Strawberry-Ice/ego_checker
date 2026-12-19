"""GUI 分析路径必须把落盘格式传入发现阶段，并与报告命名保持一致。"""
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from ego_checker.app import workflow
from ego_checker.app.workflow import AnalysisTask, session_report_name


class LayoutModePropagationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / 'input'
        self.data.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_flat_mode_reaches_discovery(self):
        calls = []
        real = workflow.fc.discover_parts

        def spy(root, **kwargs):
            calls.append(kwargs)
            return real(root, **kwargs)

        with patch.object(workflow.fc, 'discover_parts', side_effect=spy):
            task = AnalysisTask(self.data, self.root / 'out',
                                {'input_mode': 'multi', 'layout_mode': 'flat'}, {},
                                log=lambda *_: None, progress=lambda *_: None,
                                done=lambda *_: None, failed=lambda *_: None,
                                stopped=lambda: None)
            task.run()
        self.assertTrue(calls, '发现阶段未被调用')
        self.assertEqual(calls[0].get('layout_mode'), 'flat',
                         'GUI 路径未把 layout_mode 传入发现阶段')

    def test_separate_mode_is_default(self):
        calls = []
        real = workflow.fc.discover_parts

        def spy(root, **kwargs):
            calls.append(kwargs)
            return real(root, **kwargs)

        with patch.object(workflow.fc, 'discover_parts', side_effect=spy):
            task = AnalysisTask(self.data, self.root / 'out',
                                {'input_mode': 'multi'}, {},
                                log=lambda *_: None, progress=lambda *_: None,
                                done=lambda *_: None, failed=lambda *_: None,
                                stopped=lambda: None)
            task.run()
        self.assertEqual(calls[0].get('layout_mode'), 'separate')


class ReportNameTests(unittest.TestCase):
    def test_path_separators_never_enter_file_name(self):
        key = (r'G:\数据集\MCAP|directory|G:\数据集\MCAP', '')
        name = session_report_name(key)
        for bad in ('\\', '/', ':', '*', '?', '"', '<', '>', '|'):
            self.assertNotIn(bad, name, name)
        self.assertTrue(name.startswith('Ego同步帧测试报告_'))
        self.assertTrue(name.endswith('.html'))

    def test_session_start_still_names_the_file(self):
        key = ('id', '2026-11-11T13:19:42')
        self.assertIn('2026-11-11_131942', session_report_name(key))


if __name__ == '__main__':
    unittest.main()
