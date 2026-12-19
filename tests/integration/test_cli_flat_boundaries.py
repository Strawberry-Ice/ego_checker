"""CLI 跨段边界必须沿用落盘格式发现分段，平铺数据不得退化为混合分组。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import run_analysis
from ego_checker.reporting.boundaries import collect_boundary_rows

STAMPS = ('20261109_182713', '20261109_194958')
BASE_US = 1_795_500_000_000_000
STEP_US = 33_333


def _write_pts(path, first_us, rows=4):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['timestamp_us'] + [str(first_us + i * STEP_US) for i in range(rows)]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _fixture(root):
    for offset, stamp in enumerate(STAMPS):
        base = BASE_US + offset * 10_000_000
        prefix = f'EGO_SN001_{stamp}'
        pts1 = root / 'part0001' / f'{prefix}_camera_left_part0001_pts.csv'
        pts2 = root / 'part0002' / f'{prefix}_camera_left_part0002_pts.csv'
        _write_pts(pts1, base)
        _write_pts(pts2, base + 4 * STEP_US)
        meta = {
            'device': {'name': 'EGO', 'serial_number': 'SN001',
                       'firmware_version': '1.2.13'},
            'recording': {'uuid': f'uuid-{offset}',
                          'start_time': f'2026-11-09T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}.000',
                          'status': 'completed',
                          'sn': {'self_serial_number': 'SN001'}},
            'session': {},
            'files': {'video_left_pts': [f'part0001/{pts1.name}',
                                         f'part0002/{pts2.name}']},
            'streams': {'color_left': {'enabled': True, 'fps': 30}},
        }
        (root / f'meta_{prefix}.json').write_text(
            json.dumps(meta, ensure_ascii=False), encoding='utf-8')


class CliFlatBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        _fixture(self.root)

    def _run(self, input_mode):
        params = {'input_mode': input_mode, 'layout_mode': 'flat',
                  'audio': False, 'meta_check': False}
        results, error = run_analysis(self.root, params)
        self.assertEqual(error, '')
        self.assertEqual(len(results), 4)
        rows = collect_boundary_rows(results, self.root, params)
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn('缺少唯一的本次分段分析结果', row['说明'])
            self.assertEqual(row['结论'], 'PASS', row)
            left = Path(row['前源文件']).name.split('_')[2:4]
            right = Path(row['后源文件']).name.split('_')[2:4]
            self.assertEqual(left, right, row)
        return rows

    def test_multi_flat_boundaries_match_session_parts(self):
        rows = self._run('multi')
        self.assertEqual(len(rows), 2)

    def test_single_flat_boundaries_match_session_parts(self):
        rows = self._run('single')
        self.assertEqual(len(rows), 2)


if __name__ == '__main__':
    unittest.main()
