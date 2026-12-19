"""相机视频文件校验在分析管线与 HTML 独立模块中的集成契约。"""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import run_analysis
from ego_checker.reporting.outputs import generate_html
from tests.unit.test_meta_integrity import build_device, video_edges
from tests.unit.test_video_validation import (_replace_videos, _rewrite_meta,
                                              mp4_bytes, set_video_bitrate)


class VideoFileValidationPipelineTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'video_validation_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_video_and_recording_edge_checks_attached_and_reported(self):
        meta = build_device(self.root, 'EGO', 'EGO', mutate=video_edges())
        _replace_videos(meta, mp4_bytes())
        logs = []
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False},
                                    log=logs.append)
        self.assertFalse(err)
        self.assertTrue(results)
        self.assertTrue(results[0].video_file_checks)
        self.assertTrue(any('[文件校验进度]' in line for line in logs))
        self.assertTrue(results[0].recording_edge_checks)
        self.assertTrue(all(check.status == 'PASS'
                            for check in results[0].video_file_checks))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        start = html.find('🎬 音视频包裹与相机文件校验')
        end = html.find('<h2>⚙ 评估参数</h2>')
        section = html[start:end]
        self.assertEqual(1, section.count('<table>'))
        self.assertIn('相机视频文件汇总', section)
        self.assertEqual(2, section.count('文件数 1'))
        self.assertEqual(2, section.count('PASS 1'))
        self.assertIn('代表参数：分辨率 1600x1200', section)
        self.assertIn('编码 H264', section)
        self.assertIn('编码 avc1', section)
        self.assertIn('无异常文件', section)
        self.assertIn('差+0µs', section)

    def test_recording_media_validation_runs_once_before_part_checks(self):
        meta = build_device(self.root, 'EGO', 'EGO', mutate=video_edges())
        other = build_device(self.root, 'EGO', 'EGO', serial='SN002', mutate=video_edges())
        _replace_videos(meta, mp4_bytes())
        _replace_videos(other, mp4_bytes())
        from ego_checker.app import analyzer
        original = analyzer.validate_device_media
        calls = []

        def counted(directory, **kwargs):
            calls.append(Path(directory))
            return original(directory, **kwargs)

        options = {'input_mode': 'single', 'audio': False}
        serial, serial_error = run_analysis(self.root, dict(options, analysis_workers=1))
        progress, logs = [], []
        with patch('ego_checker.app.analyzer.validate_device_media', side_effect=counted), \
                patch('ego_checker.app.parallel.available_memory', return_value=8 << 30), \
                patch('ego_checker.app.parallel.available_commit_memory', return_value=8 << 30), \
                patch('ego_checker.app.parallel.os.cpu_count', return_value=2):
            results, err = run_analysis(self.root, dict(options, analysis_workers=2),
                                        progress=lambda *args: progress.append(args), log=logs.append)
        self.assertFalse(serial_error)
        self.assertFalse(err)
        self.assertEqual(2, len(results))
        self.assertTrue(any('实际进程数=2' in line for line in logs))
        self.assertEqual([(result.name, index, 2) for index, result in enumerate(results)],
                         progress)
        for directory in (meta.parent, other.parent):
            self.assertEqual(1, calls.count(directory))
        for expected, actual in zip(serial, results):
            self.assertTrue(expected.video_file_checks)
            self.assertTrue(expected.recording_edge_checks)
            self.assertEqual(expected.video_file_checks, actual.video_file_checks)
            self.assertEqual(expected.recording_edge_checks, actual.recording_edge_checks)

    def test_video_bitrate_is_extracted_and_reported(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))
        _rewrite_meta(meta, set_video_bitrate('bitrate_bps', 24_000_000))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertFalse(err)
        self.assertTrue(all(check.status == 'PASS'
                            for check in results[0].video_file_checks))
        self.assertTrue(all(check.bitrate_actual == 24_000_000
                            for check in results[0].video_file_checks))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        self.assertIn('码率 24.00 Mbps（容器stsz）', html)

    def test_video_mismatch_is_visible_in_html(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(width=640, height=480))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertTrue(results[0].video_file_checks)
        self.assertTrue(all(check.status == 'ERROR'
                            for check in results[0].video_file_checks))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        self.assertIn('分辨率 1600x1200→640x480', html)

    def test_meta_check_off_skips_video_file_checks(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False,
                                                'meta_check': False})
        self.assertTrue(all(not r.video_file_checks for r in results))
        self.assertTrue(all(not r.recording_edge_checks for r in results))


if __name__ == '__main__':
    unittest.main()
