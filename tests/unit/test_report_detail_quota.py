"""多相机合并异常详情：按相机平均分配显示配额（≤50）并显示每相机异常数。"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.domain.models import AbnormalFrame, DropResult, SyncResult
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import (
    _alloc_drop_rows, _cam_sync_over_summary, _drop_quota, _render_detail, detail_rows)


def make_rd(role, n_abnormal, total):
    rd = DropResult(role=role, label=role, total_frames=total)
    rd.abnormal = [AbnormalFrame(csv_line=i + 2, row_index=i, value_us=60000,
                                 threshold_us=50000, ts_a=1000000 + i, ts_b=1060000 + i,
                                 lost=1, anomaly_type='丢帧') for i in range(n_abnormal)]
    return rd


class DetailQuotaTests(unittest.TestCase):
    def test_quota_even_and_cap(self):
        self.assertEqual(12, _drop_quota(4))   # 50//4
        self.assertEqual(50, _drop_quota(1))
        self.assertEqual(25, _drop_quota(2))
        self.assertEqual(1, _drop_quota(60))  # 取整至少1

    def test_alloc_total_not_exceed_50(self):
        entries = [(f'cam{i}', make_rd(f'cam{i}', 100, 300)) for i in range(4)]
        rows, total = _alloc_drop_rows(entries, lambda k, rd, a: [k, a.ts_a])
        self.assertEqual(400, total)
        self.assertLessEqual(len(rows), 50)
        self.assertEqual(48, len(rows))  # 12 per camera * 4

    def test_rgb_drop_render_quota_without_redundant_summary_counts(self):
        entries = [(f'cam{i}', make_rd(f'cam{i}', 100, 300)) for i in range(4)]
        html = _render_detail('rgb_drop', entries)
        # 摘要不再重复每相机计数（单元格已显示），仅保留配额行
        self.assertNotIn('100/300', html)
        self.assertIn('还有 352 条', html)
        self.assertEqual(48, html.count('<tr><td>cam'))

    def test_rgb_drop_detail_rows_quota(self):
        entries = [(f'cam{i}', make_rd(f'cam{i}', 100, 300)) for i in range(4)]
        title, headers, rows = detail_rows(('rgb_drop', entries))
        self.assertNotIn('100/300', title)
        self.assertEqual(48, len(rows))

    def test_single_camera_keeps_up_to_50(self):
        entries = [('cam0', make_rd('cam0', 100, 300))]
        rows, total = _alloc_drop_rows(entries, lambda k, rd, a: [k])
        self.assertEqual(50, len(rows))
        self.assertEqual(100, total)

    def test_cam_sync_summary_labels_over_per_peer_camera(self):
        sr = SyncResult(base_role='left_rgb', base_label='左目', total_frames=1800,
                        matched_frames=9437, over_count=140)
        for label, n in (('左侧目', 20), ('右目', 80), ('右侧目', 40)):
            sr.abnormal += [AbnormalFrame(csv_line=i + 2, row_index=i, value_us=2000,
                                          threshold_us=1000, b_role=label, b_label=label)
                            for i in range(n)]
        self.assertEqual('同步异常 左侧目20/1800 右目80/1800 右侧目40/1800',
                         _cam_sync_over_summary(sr))
        title, _h, _r = detail_rows(('cam_sync', (sr, 'left_rgb')))
        self.assertIn('左侧目20/1800', title)
        self.assertNotIn('140/9437', title)

    def test_sync_group_cell_labels_over_per_camera(self):
        cols = ReportColumns([])
        results = {
            'left_rgb': SyncResult(base_role='left_rgb', base_label='左目',
                                   over_count=3, max_diff_us=2000, passed=False),
            'right_rgb': SyncResult(base_role='right_rgb', base_label='右目',
                                    over_count=2, max_diff_us=1500, passed=False),
        }
        cell = cols._sync_group_cell(results)
        self.assertIn('左目超3', cell)
        self.assertIn('右目超2', cell)
        self.assertNotIn('超5', cell)  # 不再显示各相机总数

    def test_imu_drop_devices_quota(self):
        entries = [(f'dev{i}', make_rd(f'dev{i}', 100, 300)) for i in range(3)]
        html = _render_detail('imu_drop_devices', entries)
        self.assertNotIn('100/300', html)  # 摘要不重复计数
        self.assertLessEqual(html.count('<tr><td>'), 50)


if __name__ == '__main__':
    unittest.main()