"""帧截取流式执行：暂存回读、与全量口径参数一致、失败降级与清理."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

import ego_checker.media.video as fe
from ego_checker.app.capture_timeline import CaptureTimelineSpool
from ego_checker.app.workflow import AnalysisTask
from tests.fixtures.recording_fixture import create_recording_fixture


def _run_task(root, out, options=None):
    done, failed, logs = [], [], []
    task = AnalysisTask(
        root, out, {}, options or {},
        log=logs.append, progress=lambda *args: None,
        done=lambda *args: done.append(args), failed=failed.append,
        stopped=lambda: None)
    task.run()
    if failed:
        raise AssertionError(f'GUI 分析失败: {failed}')
    results, _out_dir, html = done[0]
    return results, Path(html), logs


def _capture_arguments():
    """包一层记录函数：保留真实分组结果，并记录截取使用的输入时间轴."""
    original_synced = fe.make_synced_groups
    original_oos = fe.make_oos_groups
    synced, oos = [], []

    def synced_groups(timeline, count, seed=None):
        # 归一化为普通列表，便于逐角色比较数组/列表两种来源。
        synced.append({role: list(values) for role, values in timeline.items()})
        return original_synced(timeline, count, seed=11)

    def oos_groups(cam_sync, timeline, max_groups=None):
        oos.append({role: list(values) for role, values in timeline.items()})
        return original_oos(cam_sync, timeline, max_groups=max_groups)

    return (patch('ego_checker.media.video.make_synced_groups', side_effect=synced_groups),
            patch('ego_checker.media.video.make_oos_groups', side_effect=oos_groups),
            synced, oos)


class CaptureStreamingTests(unittest.TestCase):
    def test_streamed_capture_matches_full_retention_parameters(self):
        """同一份数据：流式与全量口径生成相同的同步/不同步帧组."""
        options = {'capture_oos': True, 'capture_synced': True, 'synced_groups': 4}
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            full_patches = _capture_arguments()
            with full_patches[0], full_patches[1]:
                full_results, _html, _logs = _run_task(
                    root, Path(tmp) / 'full',
                    dict(options, stream_release=False))
            full_synced, full_oos = list(full_patches[2]), list(full_patches[3])

            streamed_patches = _capture_arguments()
            with streamed_patches[0], streamed_patches[1]:
                streamed_results, _html, _logs = _run_task(
                    root, Path(tmp) / 'streamed', options)
            streamed_synced, streamed_oos = (list(streamed_patches[2]),
                                             list(streamed_patches[3]))

        self.assertFalse(any(r.streamed for r in full_results))
        self.assertTrue(all(r.streamed for r in streamed_results))
        self.assertEqual(len(full_synced), len(streamed_synced))
        self.assertEqual(full_synced, streamed_synced)
        self.assertEqual(full_oos, streamed_oos)
        self.assertEqual([r.checks for r in full_results],
                         [r.checks for r in streamed_results])

    def test_spool_dir_is_removed_after_run(self):
        roots = []
        real_create = CaptureTimelineSpool.create

        def create():
            spool = real_create()
            roots.append(spool.root)
            return spool

        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            with patch('ego_checker.app.workflow.CaptureTimelineSpool.create',
                       side_effect=create):
                results, _html, _logs = _run_task(
                    root, Path(tmp) / 'out', {'capture_synced': True})
        self.assertTrue(roots)
        self.assertFalse(roots[0].exists())
        self.assertTrue(all(r.streamed for r in results))

    def test_spool_unavailable_falls_back_to_source_reread(self):
        """临时盘不可用时按源文件重读，截取参数仍为完整时间轴."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            patches = _capture_arguments()
            with patch('ego_checker.app.workflow.CaptureTimelineSpool.create',
                       side_effect=OSError('temp disk unavailable')), \
                    patches[0], patches[1]:
                results, _html, logs = _run_task(
                    root, Path(tmp) / 'out', {'capture_synced': True})
            synced = list(patches[2])
        self.assertTrue(results)
        self.assertTrue(any('已按源文件重读相机时间轴' in line for line in logs))
        self.assertEqual(len(synced), len(results))
        for timeline, result in zip(synced, results):
            for role, values in timeline.items():
                self.assertEqual(len(values), result.cameras[role].count)
                self.assertFalse(result.cameras[role].timestamps)

    def test_unavailable_timelines_skip_capture_without_failing_analysis(self):
        """暂存与源文件重读都不可用时跳过该段截取，分析报告照常生成."""
        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            with patch('ego_checker.app.workflow.CaptureTimelineSpool.create',
                       side_effect=OSError('temp disk unavailable')), \
                    patch('ego_checker.app.workflow.reload_camera_timelines',
                          side_effect=RuntimeError('source media removed')), \
                    patch('ego_checker.media.video.capture_part_frames') as capture:
                results, html, logs = _run_task(
                    root, Path(tmp) / 'out', {'capture_synced': True})
            self.assertTrue(results)
            self.assertTrue(html.is_file())
            self.assertTrue(all(not c.timestamps for r in results
                                for c in r.cameras.values()))
        capture.assert_not_called()
        self.assertTrue(any('跳过本段截取' in line for line in logs))


if __name__ == '__main__':
    unittest.main()