"""GUI 分析路径与 CLI 共用流式释放：分段释放、判定一致、帧截取按暂存回读."""
from array import array
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

import ego_checker.media.video as fe
from ego_checker.app.workflow import AnalysisTask
from ego_checker.reporting.columns import ReportColumns
from tests.fixtures.recording_fixture import create_recording_fixture


def _run_task(root, out, options=None, params=None):
    """跑一次 GUI 分析，返回 (results, 报告路径, 日志行)."""
    done, failed, logs = [], [], []
    task = AnalysisTask(
        root, out, params or {}, options or {},
        log=logs.append, progress=lambda *a: None,
        done=lambda *a: done.append(a), failed=failed.append, stopped=lambda: None)
    task.run()
    if failed:
        raise AssertionError(f"GUI 分析失败: {failed}")
    results, _out, html = done[0]
    return results, Path(html), logs


class GuiStreamedReleaseTests(unittest.TestCase):
    def test_gui_path_releases_segment_timestamps(self):
        """开启流式后，报告完成后不应再持有全量时间戳."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            results, _html, _logs = _run_task(root, Path(tmp) / 'out')
            self.assertTrue(results)
            self.assertTrue(all(r.streamed for r in results),
                            '分段分析结果必须标记为已流式释放')
            for result in results:
                for role, camera in result.cameras.items():
                    self.assertFalse(camera.timestamps,
                                     f'{result.name}/{role} 释放后仍持有时间戳')
                    self.assertFalse(camera.rows,
                                     f'{result.name}/{role} 释放后仍持有行号')
                self.assertIsNone(result.imu)
                self.assertEqual({}, result.imu_by_device)
                self.assertEqual({}, result.frequency_cache)
                self.assertEqual([], result.grip_drop_sources)
                self.assertEqual({}, result.grip_drop_sources_by_device)

    def test_single_device_results_carry_device_and_data_dirs(self):
        """单设备 CSV 分析也必须记录设备归属和实际数据目录."""
        from ego_checker import history
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            results, _html, _logs = _run_task(root, Path(tmp) / 'out')
        self.assertTrue(history.device_labels_of(results))
        for result in results:
            self.assertTrue(result.device_labels)
            self.assertTrue(result.data_dirs)
            self.assertIn(str(result.path), result.data_dirs)
            summary = history.summarize_parts([result])[0]
            self.assertTrue(summary["data_dirs"])

    def test_gui_run_shares_frequency_cache_across_parts(self):
        """同一轮 GUI 分析的所有分段共用一份按路径键的配置缓存."""
        from ego_checker.data.camera_frequency import resolve_camera_frequency
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            caches = []

            def spy(source, role, cache=None):
                caches.append(cache)
                return resolve_camera_frequency(source, role, cache)

            with patch('ego_checker.app.analyzer.resolve_camera_frequency',
                       side_effect=spy):
                results, _html, _logs = _run_task(root, Path(tmp) / 'out')
        self.assertGreaterEqual(len(caches), 2)
        self.assertEqual(1, len({id(cache) for cache in caches}))
        self.assertTrue(caches[0])
        self.assertTrue(all(r.frequency_cache == {} for r in results))

    def test_streamed_and_full_gui_paths_agree(self):
        """GUI 开关 stream_release 时判定与报告单元格必须一致."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            full, _f_html, _ = _run_task(
                root, Path(tmp) / 'full', {'stream_release': False})
            streamed, _s_html, _ = _run_task(
                root, Path(tmp) / 'streamed', {'stream_release': True})

            self.assertEqual(len(full), len(streamed))
            self.assertFalse(any(r.streamed for r in full))
            self.assertTrue(all(r.streamed for r in streamed))

            full_cols = ReportColumns(full)
            streamed_cols = ReportColumns(streamed)
            self.assertEqual(full_cols.headers(), streamed_cols.headers())
            for left, right in zip(full, streamed):
                self.assertEqual(left.name, right.name)
                self.assertEqual(left.business_status, right.business_status, left.name)
                self.assertEqual(dict(left.checks), dict(right.checks), left.name)
                self.assertEqual(left.over_frames_by_check,
                                 right.over_frames_by_check, left.name)
                self.assertEqual(full_cols.row_cells(left),
                                 streamed_cols.row_cells(right), left.name)

    def test_gui_path_runs_recording_window_checks(self):
        """GUI 工作流必须通过公共接口执行整次录制首尾核对."""
        from ego_checker.app import api
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            calls = []
            original = api.apply_recording_window_checks

            def spy(results, parts):
                calls.append((len(results), len(parts)))
                return original(results, parts)

            with patch('ego_checker.app.api.apply_recording_window_checks',
                       side_effect=spy):
                _run_task(root, Path(tmp) / 'out')
        self.assertEqual(1, len(calls))
        self.assertEqual(calls[0][0], calls[0][1])

    def test_frame_capture_keeps_streamed_release(self):
        """开启帧截取时仍流式释放；截取按暂存回读完整时间轴分组."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            calls = []
            original = fe.make_synced_groups

            def fixed_groups(timeline, count, seed=None):
                calls.append(timeline)
                return original(timeline, count, seed=7)

            with patch('ego_checker.media.video.make_synced_groups',
                       side_effect=fixed_groups):
                results, _html, _logs = _run_task(
                    root, Path(tmp) / 'out',
                    {'capture_synced': True, 'synced_groups': 5})
            self.assertTrue(results)
            self.assertTrue(all(r.streamed for r in results),
                            '开启帧截取时不得退回全量驻留')
            for result in results:
                for camera in result.cameras.values():
                    self.assertFalse(camera.timestamps,
                                     f'{result.name}/{camera.role} 释放后仍持有时间戳')
            # 截取参数来自暂存回读的完整时间轴，帧数必须与分析记录一致。
            self.assertEqual(len(calls), len(results))
            for timeline, result in zip(calls, results):
                self.assertEqual(set(timeline), set(result.cameras))
                for role, values in timeline.items():
                    self.assertIsInstance(values, array)
                    self.assertEqual(len(values), result.cameras[role].count)

    def test_sei_alignment_runs_before_release(self):
        """SEI 对齐依赖全量时间戳，必须在释放前完成并写出文件."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            results, _html, _logs = _run_task(
                root, Path(tmp) / 'out', {'sei_align': True})
            self.assertTrue(all(r.streamed for r in results))
            # 夹具为纯 CSV 无视频，SEI 判定按原口径置 True，且段内已释放。
            for result in results:
                self.assertTrue(result.checks.get('sei_align'), result.name)
                for camera in result.cameras.values():
                    self.assertFalse(camera.timestamps)

    def test_report_rendered_after_release(self):
        """释放后报告仍须含音频与相机列，不是空表."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            _results, html, _logs = _run_task(root, Path(tmp) / 'out')
            text = html.read_text(encoding='utf-8')
            self.assertIn('明细表', text)
            self.assertIn('帧间隔波动', text)


if __name__ == '__main__':
    unittest.main()
