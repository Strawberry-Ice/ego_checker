"""meta 完整性检测管线集成：附着 PartResult、报告 section、开关、缺陷报错。"""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import run_analysis
from ego_checker.reporting.outputs import generate_html
from tests.unit.test_meta_integrity import build_device, video_edges


class MetaIntegrityPipelineTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'meta_integrity_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_meta_integrity_attached_and_reported(self):
        build_device(self.root, 'EGO', 'EGO')
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertFalse(err)
        self.assertTrue(results)
        self.assertTrue(hasattr(results[0], 'meta_integrity'))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        self.assertIn('元数据完整性与准确性', html)

    def test_defective_meta_reported_as_error(self):
        build_device(self.root, 'EGO', 'EGO', mutate=lambda m: m['device'].pop('serial_number'))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertTrue(any(i.status == 'ERROR' and i.path == 'device.serial_number'
                            for r in results for i in r.meta_integrity))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        self.assertIn('device.serial_number', html)

    def test_meta_check_off_disables(self):
        build_device(self.root, 'EGO', 'EGO', mutate=lambda m: m['device'].pop('serial_number'))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False,
                                                'meta_check': False})
        self.assertTrue(all(not r.meta_integrity for r in results))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        self.assertNotIn('元数据完整性与准确性', html)

    def test_meta_error_does_not_block_analysis(self):
        # meta 缺陷不阻断时间戳分析：相机仍被读取。
        build_device(self.root, 'EGO', 'EGO', mutate=lambda m: m['device'].pop('serial_number'))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertTrue(results[0].cameras, 'meta 缺陷不应阻断相机读取')

    def test_recording_video_edge_only_in_media_check_module(self):
        build_device(self.root, 'EGO', 'EGO',
                     mutate=video_edges(start_offset_us=2_000_000))
        results, err = run_analysis(self.root, {'input_mode': 'single', 'audio': False})
        self.assertFalse(err)
        self.assertFalse(any(
            i.path.startswith('recording.start_time->')
            or i.path.startswith('recording.end_time->')
            for r in results for i in r.meta_integrity))
        edge_checks = [check for r in results for check in r.recording_edge_checks]
        self.assertTrue(any(check.check == 'start' and check.status == 'ERROR'
                            for check in edge_checks))
        html = generate_html(results, self.root / 'r.html', self.root).read_text(encoding='utf-8')
        meta_start = html.find('🧾 元数据完整性与准确性')
        media_start = html.find('🎬 音视频包裹与相机文件校验')
        self.assertTrue(0 <= meta_start < media_start)
        self.assertNotIn('recording.start_time-&gt;streams',
                         html[meta_start:media_start])
        self.assertIn('录制起点', html[media_start:])


if __name__ == '__main__':
    unittest.main()