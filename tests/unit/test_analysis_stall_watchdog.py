"""分析日志停滞看门狗：无输出时落栈、持续输出时不误报、关闭后不再写。"""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.runtime.run_log import (
    AnalysisRunLog, RunLogWriter, STALL_DUMP_ENV, STALL_DUMP_SECONDS,
    _StallWatchdog, stall_threshold_seconds,
)


class StallWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.writer = RunLogWriter(Path(self.temp.name) / 'analysis.log')
        self.addCleanup(self.writer.close)

    def _watchdog(self, **overrides):
        options = dict(threshold=0.2, poll=0.02, max_dumps=1)
        options.update(overrides)
        watchdog = _StallWatchdog(self.writer, **options)
        watchdog.start()
        self.addCleanup(watchdog.stop)
        return watchdog

    def _content(self) -> str:
        return self.writer.path.read_text(encoding='utf-8-sig')

    def test_silence_dumps_all_thread_stacks_into_log(self):
        watchdog = self._watchdog()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and '停滞告警' not in self._content():
            time.sleep(0.02)
        watchdog.stop()
        watchdog.join(5)
        content = self._content()
        self.assertIn('[停滞告警]', content)
        self.assertIn('无新输出', content)
        self.assertIn('Thread', content)
        self.assertIn('File "', content)

    def test_regular_writes_reset_the_silence_episode(self):
        watchdog = self._watchdog(threshold=0.4, max_dumps=1)
        for _ in range(12):
            self.writer.write('progress')
            time.sleep(0.05)
        watchdog.stop()
        watchdog.join(5)
        self.assertNotIn('停滞告警', self._content())

    def test_dumps_are_capped_per_silence(self):
        watchdog = self._watchdog(threshold=0.15, max_dumps=2)
        time.sleep(0.8)
        watchdog.stop()
        watchdog.join(5)
        self.assertEqual(2, self._content().count('[停滞告警] 分析日志已连续'))

    def test_stopped_watchdog_does_not_write(self):
        watchdog = self._watchdog(threshold=0.1, max_dumps=1)
        watchdog.stop()
        watchdog.join(5)
        time.sleep(0.4)
        self.assertNotIn('停滞告警', self._content())

    def test_dump_after_close_is_skipped(self):
        self.writer.close()
        self.assertFalse(self.writer.dump_thread_stacks(60, 1))

    def test_analysis_log_starts_and_stops_watchdog(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                'ego_checker.runtime.run_log.application_directory',
                return_value=Path(directory)):
            with AnalysisRunLog() as log:
                self.assertIsNotNone(log._watchdog)
                self.assertTrue(log._watchdog.is_alive())
                path = log.path
            self.assertIsNone(log._watchdog)
            content = path.read_text(encoding='utf-8-sig')
            self.assertIn('[分析开始]', content)
            self.assertIn('[分析结束]', content)

    def test_stall_threshold_reads_env_and_falls_back(self):
        with patch.dict(os.environ, {STALL_DUMP_ENV: '0.5'}):
            self.assertEqual(0.5, stall_threshold_seconds())
        for invalid in ('not-a-number', '0', '-3', ''):
            with patch.dict(os.environ, {STALL_DUMP_ENV: invalid}):
                self.assertEqual(STALL_DUMP_SECONDS, stall_threshold_seconds())


if __name__ == '__main__':
    unittest.main()