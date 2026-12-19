"""CLI 跨段异常处理与 GUI 对齐：MemoryError 重新抛出，空消息异常保留类型名."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app import analyzer
from tests.fixtures.recording_fixture import create_recording_fixture


class CliCrossSegmentErrorTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'cli_cross_segment_errors'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = create_recording_fixture(Path(self.tmp.name))
        self.options = {'input_mode': 'single', 'audio': False}

    def _run(self, streamed):
        return analyzer._run_analysis(
            self.root, dict(self.options, stream_release=streamed),
            log=lambda *a: None)

    def test_non_streamed_imu_memory_error_propagates(self):
        # 内存溢出必须向上抛出（由调用方给出“内存不足”提示），
        # 不能被吞成空原因再扣到全部 Part。
        with patch('ego_checker.app.analyzer.apply_imu_segment_context',
                   side_effect=MemoryError()):
            with self.assertRaises(MemoryError):
                self._run(streamed=False)

    def test_non_streamed_camera_memory_error_propagates(self):
        with patch('ego_checker.app.analyzer.apply_cam_segment_context',
                   side_effect=MemoryError()):
            with self.assertRaises(MemoryError):
                self._run(streamed=False)

    def test_streamed_triplet_memory_error_propagates(self):
        with patch('ego_checker.analysis.context.apply_streamed_triplet',
                   side_effect=MemoryError()):
            with self.assertRaises(MemoryError):
                self._run(streamed=True)

    def test_empty_message_exception_keeps_type_name(self):
        # str(exc) 为空时仍要保留异常类型，不能出现“跨段参考失败:”空原因。
        with patch('ego_checker.app.analyzer.apply_imu_segment_context',
                   side_effect=ValueError()):
            results, _err = self._run(streamed=False)
        self.assertTrue(results)
        for result in results:
            self.assertIn('IMU跨段参考失败: ValueError', result.error)
            self.assertFalse(result.error.endswith('IMU跨段参考失败:'))

    def test_normal_exception_message_is_preserved(self):
        with patch('ego_checker.app.analyzer.apply_imu_segment_context',
                   side_effect=RuntimeError('注入的跨段错误')):
            results, _err = self._run(streamed=False)
        for result in results:
            self.assertIn('RuntimeError', result.error)
            self.assertIn('注入的跨段错误', result.error)


if __name__ == '__main__':
    unittest.main()