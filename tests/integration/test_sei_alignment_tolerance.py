"""SEI 与字段1时间戳按 ≤100µs 容差核对：超容差不阻断分析，由SEI对齐报告说明."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.workflow import AnalysisTask
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.media.video import run_sei_alignment
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import detail_blocks


def _task(root):
    return AnalysisTask(root, root / 'out', {}, {}, log=lambda *a: None,
                        progress=lambda *a: None, done=lambda *a: None,
                        failed=lambda *a: None, stopped=lambda *a: None)


def _mcap_part(root):
    part = PartResult(name='part0001', path=root / 'part0001')
    part.cameras['left_rgb'] = CameraData(
        role='left_rgb', label='左目', file=root / 'part0001.mcap',
        timestamps=[1_000_000, 1_033_333], rows=[0, 1])
    return part


class McapSeiToleranceReportTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'sei_tolerance_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_out_of_tolerance_and_missing_sei_are_reported_not_blocking(self):
        part = _mcap_part(self.root)
        part.sei_align_audit = {'left_rgb': dict(
            source='part0001.mcap', total=2, missing=1, out_of_tolerance=1,
            max_abs_delta_us=5000, samples=[
                dict(sequence=1, timestamp_us=1_000_000, sei_timestamp=1_005_000,
                     delta_us=5000,
                     reason='SEI与字段1时间差5000µs，超出容差100µs'),
                dict(sequence=2, timestamp_us=1_033_333, sei_timestamp=None,
                     delta_us=None, reason='SEI缺失（容差100µs）')])}
        _task(self.root)._export_sei(part, self.root / 'sei')
        # 分析未被阻断：相机时间戳保留，仅SEI对齐判定异常并有明细。
        self.assertEqual([1_000_000, 1_033_333], part.cameras['left_rgb'].timestamps)
        self.assertFalse(part.checks['sei_align'])
        details = part.over_frames_by_check['sei_align']
        self.assertEqual(len(details), 2)
        self.assertEqual(details[0].value_us, 5000)
        self.assertIn('消息序号=1', details[0].detail)
        self.assertIn('SEI缺失', details[1].detail)
        self.assertTrue(any('SEI对齐' in notice and '2条消息' in notice
                            for notice in part.notices))
        # 报告“SEI对齐”列展开后带说明列，并能读到具体原因。
        columns = ReportColumns([part])
        index = columns.headers().index('SEI对齐')
        title, headers, rows = detail_blocks(columns.row_details(part)[index])[0]
        self.assertEqual(title, 'SEI异常')
        self.assertIn('说明', headers)
        self.assertIn('超出容差', rows[0][headers.index('说明')])

    def test_mcap_comparison_csv_is_written_beside_source_when_enabled(self):
        part = _mcap_part(self.root)
        part.sei_align_audit = {'left_rgb': dict(
            source='part0001.mcap', total=2, missing=0, out_of_tolerance=0,
            max_abs_delta_us=80, samples=[])}
        part.mcap_sei_comparisons = [dict(
            mcap=str(self.root / 'part0001.mcap'), stream='left_rgb',
            timestamps=[1_000_000, 1_033_333],
            sei=[1_000_080, None])]

        _task(self.root)._export_sei(part, self.root / 'sei')

        output = self.root / 'part0001_camera_left_sei.csv'
        self.assertEqual(output.read_text(encoding='utf-8').splitlines(), [
            'frame_index,timestamp_us,sei_timestamp_us,delta_us',
            '1,1000000,1000080,80',
            '2,1033333,,',
        ])
        # sei_extracted 不再复制相机时间轴；相机对照只写在 MCAP 旁。
        self.assertFalse((self.root / 'sei' / 'part0001' / 'left_rgb_sei.csv').exists())

    def test_within_tolerance_is_not_an_anomaly(self):
        part = _mcap_part(self.root)
        part.sei_align_audit = {'left_rgb': dict(
            source='part0001.mcap', total=2, missing=0, out_of_tolerance=0,
            max_abs_delta_us=80, samples=[])}
        _task(self.root)._export_sei(part, self.root / 'sei')
        self.assertTrue(part.checks['sei_align'])
        self.assertEqual([], part.over_frames_by_check['sei_align'])
        self.assertFalse(any('SEI对齐' in notice for notice in part.notices))


class CsvSeiAlignmentToleranceTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'sei_tolerance_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.video = self.root / 'camera_left.mp4'
        self.video.touch()

    def test_alignment_allows_100us_and_rejects_beyond(self):
        with patch('ego_checker.media.video.extract_sei_timestamps',
                   return_value=[1_000_080, 2_000_000]):
            result = run_sei_alignment(
                self.root, {'left_rgb': [1_000_000, 2_000_000]},
                self.root / 'derived', video_by_role={'left_rgb': [self.video]})
        self.assertTrue(result['left_rgb']['pass'])
        self.assertEqual(0, result['left_rgb']['mismatch'])
        with patch('ego_checker.media.video.extract_sei_timestamps',
                   return_value=[1_000_101, 2_000_000]):
            result = run_sei_alignment(
                self.root, {'left_rgb': [1_000_000, 2_000_000]},
                self.root / 'derived', video_by_role={'left_rgb': [self.video]})
        self.assertFalse(result['left_rgb']['pass'])
        self.assertEqual(1, result['left_rgb']['mismatch'])

    def test_csv_path_detail_states_tolerance(self):
        part = PartResult(name='part0001', path=self.root / 'part0001')
        part.cameras['left_rgb'] = CameraData(
            role='left_rgb', label='左目', file=self.root / 'camera_left_pts.csv',
            timestamps=[1_000_000], rows=[0])
        sei_result = {'left_rgb': {'pass': False, 'mismatch': 1, 'count': 1,
                                   'sei_count': 1, 'csv_count': 1,
                                   'sei_ts': [1_000_500], 'csv_saved': ''}}
        with patch('ego_checker.media.video.run_sei_alignment',
                   return_value=sei_result):
            _task(self.root)._export_sei(part, self.root / 'sei')
        self.assertFalse(part.checks['sei_align'])
        detail = part.over_frames_by_check['sei_align'][0]
        self.assertEqual(detail.value_us, 500)
        self.assertIn('容差100µs', detail.detail)


if __name__ == '__main__':
    unittest.main()