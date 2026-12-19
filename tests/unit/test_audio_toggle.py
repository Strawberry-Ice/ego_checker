"""音频测试开关：关闭时不读取音频，报告不显示音频相关列。"""
from pathlib import Path
import unittest

from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.columns import ReportColumns


def _result(audio_enabled=True):
    ts = [i * 33333 for i in range(40)]
    cams = {
        'left_rgb': CameraData(role='left_rgb', label='左目', file=Path('l'),
                               timestamps=ts, rows=list(range(len(ts)))),
        'right_rgb': CameraData(role='right_rgb', label='右目', file=Path('r'),
                                timestamps=ts, rows=list(range(len(ts)))),
    }
    r = PartResult(name='part0001', path=Path('.'))
    r.cameras = cams
    r.audio_enabled = audio_enabled
    r.checks = {'frame_count': True}
    return r


class AudioColumnTests(unittest.TestCase):
    def test_audio_columns_present_by_default(self):
        r = _result(True)
        columns = ReportColumns([r])
        headers = columns.headers()
        self.assertIn('音频时长', headers)
        self.assertIn('音频包完整性', headers)
        self.assertIn('音频丢帧结果', headers)
        self.assertEqual(len(headers), len(columns.row_cells(r)))
        self.assertEqual(len(headers), len(columns.row_details(r)))

    def test_audio_columns_removed_when_disabled(self):
        r = _result(False)
        columns = ReportColumns([r])
        headers = columns.headers()
        self.assertFalse([h for h in headers if '音频' in h], headers)
        self.assertEqual(len(headers), len(columns.row_cells(r)))
        self.assertEqual(len(headers), len(columns.row_details(r)))

    def test_disabled_audio_keeps_other_columns_aligned(self):
        r = _result(False)
        columns = ReportColumns([r])
        cells = dict(zip(columns.headers(), columns.row_cells(r)))
        self.assertEqual(cells['Part数据名称'], 'part0001')
        self.assertIn('帧数对齐', ''.join(columns.headers()))
        self.assertEqual(cells['业务结论'], r.business_status)

    def test_error_row_keeps_alignment_when_audio_disabled(self):
        r = _result(False)
        r.error = '执行中断'
        r.checks_completed = False
        columns = ReportColumns([r])
        headers = columns.headers()
        cells = columns.row_cells(r)
        self.assertEqual(len(headers), len(cells))
        self.assertTrue(cells[-1].startswith('ERROR'))


if __name__ == '__main__':
    unittest.main()
