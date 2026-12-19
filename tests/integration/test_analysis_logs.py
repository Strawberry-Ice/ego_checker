"""Real analysis runs have independent, durable and traceable task logs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import tempfile
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]
from ego_checker.app.cli import run_cli
from ego_checker.app.analyzer import run_analysis
from ego_checker.app.workflow import AnalysisTask
from ego_checker.runtime.run_log import RunLogWriter
from tests.fixtures.recording_fixture import create_recording_fixture



class AnalysisLogTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT/'build/analysis_log_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tool = self.root/'tool'
        location = patch('ego_checker.runtime.run_log.application_directory', return_value=self.tool)
        location.start()
        self.addCleanup(location.stop)
        self.data = create_recording_fixture(self.root/'input')

    def logs(self):
        return sorted((self.tool/'log').glob('*.log'))

    def task(self, data=None, out=None):
        events = dict(done=[], failed=[], stopped=[], logs=[])
        task = AnalysisTask(data or self.data, out or self.root/'reports', {}, {},
            log=events['logs'].append, progress=lambda *_:None,
            done=lambda *args:events['done'].append(args), failed=events['failed'].append,
            stopped=lambda:events['stopped'].append(True))
        return task, events

    def test_repeated_cli_runs_create_distinct_complete_logs(self):
        for n in range(2):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run_cli([str(self.data), '--out', str(self.root/f'out{n}')]), 1)
        logs = self.logs()
        self.assertEqual(len(logs), 2)
        for path in logs:
            content = path.read_text(encoding='utf-8-sig')
            for text in ('[分析开始]', '[分析结束]', 'COMPLETED', '[分段输入]', '[分段完成]',
                         'part1_drop_camera_right.csv', '跨段边界', 'HTML 报告:'):
                self.assertIn(text, content)
            for text in ('异常样例', 'ts_a', 'ts_b', 'total_lost_frames', 'threshold_us'):
                self.assertNotIn(text, content)

    def test_repeated_tasks_create_own_logs_and_close_them(self):
        paths = []
        for n in range(2):
            task, events = self.task(out=self.root/f'out{n}')
            task.run()
            self.assertFalse(events['failed'])
            self.assertEqual(len(events['done']), 1)
            paths.append(task.log_path)
            content = task.log_path.read_text(encoding='utf-8-sig')
            for text in ('[分析结束]', 'COMPLETED', '[分析配置]', '[分段完成]',
                         '[边界检查完成]', 'HTML 报告已保存:'):
                self.assertIn(text, content)
            # On Windows this fails if the task still owns an open log stream.
            temporary = task.log_path.with_suffix('.closed')
            task.log_path.rename(temporary)
            temporary.rename(task.log_path)
        self.assertNotEqual(*paths)
        self.assertEqual(len(self.logs()), 2)

    def test_check_substeps_and_elapsed_are_logged(self):
        task, events = self.task()
        task.run()
        self.assertFalse(events['failed'])
        content = task.log_path.read_text(encoding='utf-8-sig')
        for step in ('夹爪同步', '相机left_rgb丢帧', '相机right_rgb丢帧',
                     'IMU丢帧', '夹爪丢帧', '元数据完整性'):
            self.assertIn(
                f'[检查进度] part=part1_drop_part1 | step={step}', content)
            self.assertIn(
                f'[检查耗时] part=part1_drop_part1 | step={step}', content)
        self.assertIn('[阶段开始] 整次录制视频文件校验', content)
        self.assertIn('[阶段完成] 整次录制视频文件校验', content)
        self.assertIn('elapsed_s=', content)

    def test_stalled_recording_media_stage_writes_thread_stacks_to_log(self):
        def slow_validate(parts, opt, log=None, progress=None):
            time.sleep(2.0)
        task, events = self.task()
        with patch.dict(os.environ, {'EGO_ANALYSIS_STALL_SECONDS': '0.5'}), \
                patch('ego_checker.app.api._validate_recording_media',
                      side_effect=slow_validate):
            task.run()
        self.assertFalse(events['failed'])
        content = task.log_path.read_text(encoding='utf-8-sig')
        self.assertIn('[停滞告警]', content)
        self.assertIn('slow_validate', content)
        self.assertIn('[分析结束]', content)

    def test_invalid_cli_input_still_has_failure_log(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_cli([str(self.root/'missing')]), 1)
        self.assertEqual(len(self.logs()), 1)
        content = self.logs()[0].read_text(encoding='utf-8-sig')
        self.assertIn('数据路径不存在', content)
        self.assertIn('[分析结束]', content)
        self.assertIn('FAILED', content)

    def test_cli_report_failure_contains_stage_and_traceback(self):
        with patch('ego_checker.reporting.outputs.generate_html', side_effect=OSError('disk full')):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run_cli([str(self.data), '--out', str(self.root/'out')]), 2)
        content = self.logs()[0].read_text(encoding='utf-8-sig')
        for text in ('生成合并 HTML 报告', 'Traceback', 'OSError: disk full', 'FAILED', '[分析结束]'):
            self.assertIn(text, content)

    def test_scan_timeout_is_logged_and_closed(self):
        task, events = self.task()
        with patch('ego_checker.app.workflow.fc.discover_parts', side_effect=TimeoutError('read timeout')):
            task.run()
        self.assertEqual(len(events['failed']), 1)
        self.assertFalse(events['done'])
        content = task.log_path.read_text(encoding='utf-8-sig')
        for text in ('扫描数据目录', 'Traceback', 'TimeoutError: read timeout', 'TIMEOUT', '[分析结束]'):
            self.assertIn(text, content)

    def test_stop_preserves_own_log_and_partial_report(self):
        task, events = self.task()
        def progress(title, *_):
            if title == 'IMU 跨段同步':
                task.pause()
                task.resume()
                task.stop()
        task._emit_progress = progress
        task.run()
        self.assertFalse(events['failed'])
        self.assertEqual(events['stopped'], [True])
        content = task.log_path.read_text(encoding='utf-8-sig')
        for text in ('请求暂停', '继续分析', '请求停止', '部分报告', 'STOPPED', '[分析结束]'):
            self.assertIn(text, content)
        self.assertNotIn('状态=COMPLETED', content)

    def test_concurrent_tasks_do_not_mix_logs(self):
        second = create_recording_fixture(self.root/'second-input', include_drops=False)
        tasks = [self.task(out=self.root/'out1'), self.task(second, self.root/'out2')]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda item:item[0].run(), tasks))
        self.assertEqual(len(self.logs()), 2)
        for (task, events), own, other in ((tasks[0], self.data, second), (tasks[1], second, self.data)):
            self.assertFalse(events['failed'])
            content = task.log_path.read_text(encoding='utf-8-sig')
            self.assertIn(str(own), content)
            self.assertNotIn(str(other), content)
            self.assertIn('状态=COMPLETED', content)

    def test_log_create_failure_prevents_cli_and_task_analysis(self):
        task, events = self.task()
        with patch.object(RunLogWriter, 'create', side_effect=PermissionError('log permission denied')), \
             patch('ego_checker.app.workflow.fc.discover_parts') as discover, \
             redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO) as error:
            self.assertEqual(run_cli([str(self.data)]), 2)
            task.run()
        discover.assert_not_called()
        self.assertIn('log permission denied', error.getvalue())
        self.assertEqual(len(events['failed']), 1)
        self.assertIn('log permission denied', events['failed'][0])

    def test_log_write_failure_reports_once_and_closes_stream(self):
        task, events = self.task()
        original = RunLogWriter.write
        writers = []
        raised = False
        def write(writer, message):
            nonlocal raised
            writers.append(writer)
            if '[阶段开始]' in message and not raised:
                raised = True
                raise OSError('log disk full')
            return original(writer, message)
        with patch.object(RunLogWriter, 'write', write):
            task.run()
        self.assertEqual(len(events['failed']), 1)
        self.assertFalse(events['done'])
        self.assertTrue(all(writer._stream.closed for writer in writers))
        self.assertIn('log disk full', task.log_path.read_text(encoding='utf-8-sig'))

    def test_persistent_log_write_failure_still_reports_and_closes(self):
        task, events = self.task()
        original = RunLogWriter.write
        broken = False
        writers = []
        def write(writer, message):
            nonlocal broken
            writers.append(writer)
            broken = broken or '[阶段开始]' in message
            if broken:
                raise OSError('persistent log disk full')
            return original(writer, message)
        with patch.object(RunLogWriter, 'write', write):
            task.run()
        self.assertEqual(len(events['failed']), 1)
        self.assertIn('persistent log disk full', events['failed'][0])
        self.assertFalse(events['done'])
        self.assertTrue(all(writer._stream.closed for writer in writers))

    def test_log_finish_failure_does_not_emit_success(self):
        task, events = self.task()
        original = RunLogWriter.write
        def write(writer, message):
            if '[分析结束]' in message:
                raise OSError('final log flush failed')
            return original(writer, message)
        with patch.object(RunLogWriter, 'write', write):
            task.run()
        self.assertFalse(events['done'])
        self.assertEqual(len(events['failed']), 1)
        self.assertIn('保存分析日志', events['failed'][0])
        self.assertIn('final log flush failed', events['failed'][0])

    def test_public_analysis_entry_creates_one_log(self):
        results, error = run_analysis(self.data)
        self.assertFalse(error)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.logs()), 1)
        self.assertIn('[分析结束]', self.logs()[0].read_text(encoding='utf-8-sig'))

    def test_console_free_cli_still_logs_and_writes_report(self):
        with patch('sys.stdout', None), patch('sys.stderr', None):
            code = run_cli([str(self.data), '--out', str(self.root/'out')])
        self.assertEqual(code, 1)
        self.assertEqual(len(self.logs()), 1)
        self.assertIn('HTML 报告:', self.logs()[0].read_text(encoding='utf-8-sig'))


if __name__ == '__main__':
    unittest.main()
