"""Progress reflects executed stages and successful report publication."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
from ego_checker.app.workflow import AnalysisTask
from ego_checker.reporting import outputs
from tests.fixtures.recording_fixture import create_recording_fixture


class WorkflowProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = create_recording_fixture(self.root / 'input')
        self.events, self.logs, self.done, self.failed, self.stopped = [], [], [], [], []
        self.counts = []
        self.discovered, self.started, self.updated = [], [], []
        self.task = AnalysisTask(
            self.data, self.root / 'reports', {}, {}, log=self.logs.append,
            progress=lambda *event: self.events.append(event),
            done=lambda *args: self.done.append(args), failed=self.failed.append,
            stopped=lambda: self.stopped.append(True),
            part_counts=lambda *counts: self.counts.append(counts),
            parts_discovered=self.discovered.append,
            part_started=lambda *part: self.started.append(part),
            part_updated=lambda index, result: self.updated.append(
                (index, result.name, result.business_status)))

    def test_part_lifecycle_events_follow_discovery_start_and_analysis(self):
        self.task.run()
        self.assertFalse(self.failed)
        self.assertEqual(['part0_sync_part0', 'part1_drop_part1'], self.discovered[0])
        self.assertEqual([(0, 'part0_sync_part0'), (1, 'part1_drop_part1')],
                         self.started)
        last_results = {}
        for index, name, status in self.updated:
            last_results[index] = name, status
        self.assertEqual([result.name for result in self.done[0][0]],
                         [last_results[index][0] for index in range(2)])
        self.assertEqual([result.business_status for result in self.done[0][0]],
                         [last_results[index][1] for index in range(2)])

    def test_non_streamed_context_updates_live_part_results(self):
        updated = []
        task = AnalysisTask(
            self.data, self.root / 'non-streamed-reports', {}, {'stream_release': False},
            log=self.logs.append, progress=lambda *event: None,
            done=lambda *args: self.done.append(args), failed=self.failed.append,
            stopped=lambda: self.stopped.append(True),
            part_updated=lambda index, result: updated.append(
                (index, result.name, result.business_status)))
        task.run()
        self.assertFalse(self.failed)
        last_results = {}
        for index, name, status in updated:
            last_results[index] = name, status
        self.assertEqual([result.name for result in self.done[0][0]],
                         [last_results[index][0] for index in range(2)])
        self.assertEqual([result.business_status for result in self.done[0][0]],
                         [last_results[index][1] for index in range(2)])

    def test_stages_and_completion_follow_real_work(self):
        original = outputs.generate_html
        def write(*args, **kwargs):
            self.assertTrue(all(done < total for _, done, total in self.events))
            self.assertEqual((2, 2, 1, 1), self.counts[-1])
            return original(*args, **kwargs)
        with patch.object(outputs, 'generate_html', side_effect=write):
            self.task.run()
        self.assertFalse(self.failed)
        self.assertTrue(Path(self.done[0][2]).is_file())
        titles = [event[0] for event in self.events]
        for stage in ('IMU 跨段同步', '相机跨段同步', '跨段边界测试', '生成合并 HTML 报告'):
            self.assertTrue(any(stage in title for title in titles), stage)
            self.assertTrue(any(stage in line and '耗时' in line for line in self.logs), stage)
        values = [done for _, done, _ in self.events]
        self.assertEqual(sorted(values), values)
        self.assertEqual(self.events[-1][1], self.events[-1][2])
        self.assertEqual(['PASS', 'FAIL'], [r.business_status for r in self.done[0][0]])
        self.assertEqual([(2, 0, 0, 0), (2, 1, 1, 0), (2, 2, 1, 1)], self.counts[:3])

    def test_stop_between_parts_keeps_the_original_total_and_completed_count(self):
        def progress(title, *_):
            if title.startswith('分析 part1'):
                self.task.stop()
        self.task._emit_progress = progress
        self.task.run()
        self.assertFalse(self.failed)
        self.assertEqual([True], self.stopped)
        self.assertEqual((2, 1, 1, 0), self.counts[-1])
        self.assertTrue(self.done[0][0][1].stopped_before_analysis)

    def test_write_error_never_reaches_full_progress(self):
        with patch.object(outputs, 'generate_html', side_effect=OSError('disk full')):
            self.task.run()
        self.assertEqual(len(self.failed), 1)
        self.assertIn('OSError：disk full', self.failed[0])
        self.assertIn('发生阶段：生成合并 HTML 报告', self.failed[0])
        self.assertFalse(self.done)
        self.assertTrue(all(done < total for _, done, total in self.events))

    def test_stop_at_context_does_not_run_context_or_claim_completion(self):
        def progress(title, done, total):
            self.events.append((title, done, total))
            if title == 'IMU 跨段同步':
                self.task.stop()
        self.task._emit_progress = progress
        with patch('ego_checker.app.workflow.fc.apply_imu_segment_context') as context:
            self.task.run()
        self.assertEqual(0, context.call_count)
        self.assertFalse(self.failed)
        self.assertEqual([True], self.stopped)
        self.assertTrue(all(done < total for _, done, total in self.events))
        self.assertIn('用户已停止', Path(self.done[0][2]).read_text(encoding='utf-8'))

    def test_context_failure_is_reported_and_later_stages_continue(self):
        # GUI 默认走与 CLI 相同的流式口径：每段分析后固化固定边界样本。
        # 固化失败只影响该段的跨段参考，不中断整次分析，相机跨段同步照常完成。
        with patch('ego_checker.app.workflow.fc.extract_boundary_samples',
                   side_effect=OSError('injected context read error')):
            self.task.run()
        self.assertFalse(self.failed)
        self.assertTrue(any('injected context read error' in (r.error or '')
                            for r in self.done[0][0]))
        self.assertTrue(any('[跨段] IMU 边界参考失败' in line for line in self.logs))
        self.assertTrue(any('相机跨段同步：完成' == event[0] for event in self.events))

    def test_pause_then_stop_at_stage_checkpoint(self):
        paused = threading.Event()
        def progress(title, done, total):
            self.events.append((title, done, total))
            if title == '相机跨段同步':
                self.task.pause()
                paused.set()
        self.task._emit_progress = progress
        thread = threading.Thread(target=self.task.run, daemon=True)
        with patch('ego_checker.app.workflow.fc.apply_cam_segment_context') as context:
            thread.start()
            try:
                self.assertTrue(paused.wait(10), 'stage was not reached')
                self.assertEqual(0, context.call_count)
                self.assertTrue(thread.is_alive())
            finally:
                self.task.stop()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([True], self.stopped)
        self.assertFalse(self.failed)

    def test_optional_media_work_gets_separate_stages(self):
        # CSV-only fixture: no video process or source timestamp output is required.
        self.task.options.update(sei_align=True, capture_synced=True)
        self.task.run()
        self.assertFalse(self.failed)
        for title in ('SEI 时间戳对齐：完成', '帧图片截取：完成'):
            self.assertTrue(any(title == event[0] for event in self.events))
        values = [done for _, done, _ in self.events]
        self.assertEqual(sorted(values), values)
        # 媒体校验 1 + 分段 2 + 收尾 4 段 + SEI + 帧截取 + 流式释放，共 10 个工作单元。
        self.assertEqual(10000, self.events[-1][1])

    def test_ui_uses_completed_count_without_increment(self):
        from ego_checker.ui.window import MainWindow
        from unittest.mock import Mock
        view = Mock()
        MainWindow._on_progress(view, '生成合并 HTML 报告', 5, 6)
        view.progress.advance.assert_called_once_with(5)
        view.progress_text.setText.assert_called_once_with('83%')
        view.statusBar().showMessage.assert_called_once_with('分析中 · 生成合并 HTML 报告')


if __name__ == '__main__':
    unittest.main()
