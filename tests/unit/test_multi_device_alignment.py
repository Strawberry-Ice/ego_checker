"""多设备帧数对齐/同行对齐按设备分组，单目设备跳过。"""
from pathlib import Path
import unittest

from ego_checker.analysis.timing import check_frame_count, check_row_align
from ego_checker.app.analyzer import _camera_device_groups
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.columns import ReportColumns


def _camera(role: str, label: str, timestamps):
    return CameraData(role=role, label=label, file=Path(role),
                      timestamps=list(timestamps), rows=list(range(len(timestamps))))


class CameraDeviceGroupTests(unittest.TestCase):
    def test_groups_split_by_device_when_multiple_devices(self):
        cams = {
            'left_rgb__EGO_4B': _camera('left_rgb__EGO_4B', 'EGO 左目', [0, 1]),
            'right_rgb__EGO_4B': _camera('right_rgb__EGO_4B', 'EGO 右目', [0, 1]),
            'color_rgb__UMI_F_3_L': _camera('color_rgb__UMI_F_3_L', 'UMI RGB', [0, 1]),
        }
        owners = {'left_rgb__EGO_4B': 'EGO-4B',
                  'right_rgb__EGO_4B': 'EGO-4B',
                  'color_rgb__UMI_F_3_L': 'UMI-F-3-L'}
        groups = _camera_device_groups(cams, owners)
        self.assertEqual(groups, {'EGO-4B': ['left_rgb__EGO_4B', 'right_rgb__EGO_4B'],
                                  'UMI-F-3-L': ['color_rgb__UMI_F_3_L']})

    def test_single_device_keeps_original_single_group(self):
        cams = {
            'left_rgb': _camera('left_rgb', '左目', [0, 1]),
            'right_rgb': _camera('right_rgb', '右目', [0, 1]),
        }
        owners = {'left_rgb': 'EGO-4B', 'right_rgb': 'EGO-4B'}
        self.assertEqual(_camera_device_groups(cams, owners), {})

    def test_unknown_owner_cameras_stay_out_of_device_groups(self):
        cams = {
            'left_rgb__A': _camera('left_rgb__A', 'A 左目', [0, 1]),
            'right_rgb__A': _camera('right_rgb__A', 'A 右目', [0, 1]),
            'color_rgb__B': _camera('color_rgb__B', 'B RGB', [0, 1]),
            'camera_unknown': _camera('camera_unknown', '未知', [0, 1]),
        }
        owners = {'left_rgb__A': 'A', 'right_rgb__A': 'A', 'color_rgb__B': 'B'}
        groups = _camera_device_groups(cams, owners)
        self.assertNotIn('camera_unknown', sum(groups.values(), []))

    def test_cross_device_offset_does_not_fail_sync_when_grouped_per_device(self):
        # 两台设备整体错开 333ms：按设备分组后各自组内完全对齐，不应判失败。
        base = [i * 33333 for i in range(60)]
        shifted = [t + 333873 for t in base]
        ego = {'left_rgb__EGO_4B': _camera('left_rgb__EGO_4B', 'EGO 左目', base),
               'right_rgb__EGO_4B': _camera('right_rgb__EGO_4B', 'EGO 右目', base)}
        umi = {'color_rgb__UMI_F_3_L': _camera('color_rgb__UMI_F_3_L', 'UMI RGB', shifted),
               'left_rgb__UMI_F_3_L': _camera('left_rgb__UMI_F_3_L', 'UMI 左目', shifted)}

        merged = {**ego, **umi}
        self.assertFalse(check_frame_count(merged).passed)
        self.assertFalse(check_row_align(merged).passed)

        for group in (ego, umi):
            self.assertTrue(check_frame_count(group).passed)
            self.assertTrue(check_row_align(group).passed)


class DeviceCellRenderingTests(unittest.TestCase):
    def _result(self):
        ts = [i * 33333 for i in range(40)]
        cams = {
            'left_rgb__A': _camera('left_rgb__A', 'A 左目', ts),
            'right_rgb__A': _camera('right_rgb__A', 'A 右目', ts),
            'color_rgb__B': _camera('color_rgb__B', 'B RGB', ts),
        }
        r = PartResult(name='part0001', path=Path('.'))
        r.cameras = cams
        r.camera_device_by_role = {'left_rgb__A': 'A', 'right_rgb__A': 'A',
                                   'color_rgb__B': 'B'}
        r.multi_device = True
        r.frame_count_by_device = {'A': check_frame_count(
            {'left_rgb__A': cams['left_rgb__A'], 'right_rgb__A': cams['right_rgb__A']})}
        r.row_align_by_device = {'A': check_row_align(
            {'left_rgb__A': cams['left_rgb__A'], 'right_rgb__A': cams['right_rgb__A']})}
        r.frame_count_skipped_devices = {'B': 'B为单目相机'}
        r.checks = {'frame_count': True, 'row_align': True}
        return r

    def test_monocular_device_marked_skipped_and_not_failed(self):
        r = self._result()
        columns = ReportColumns([r])
        cells = dict(zip(columns.headers(), columns.row_cells(r)))
        frame_cell = cells['相机帧数对齐']
        row_cell = cells['同行同步对齐(ms)']
        self.assertTrue(frame_cell.startswith('PASS'), frame_cell)
        self.assertIn('B:跳过（单目相机）', frame_cell)
        self.assertTrue(row_cell.startswith('PASS'), row_cell)
        self.assertIn('B:跳过（单目相机）', row_cell)

    def test_per_device_verdicts_shown_separately(self):
        r = self._result()
        columns = ReportColumns([r])
        cells = dict(zip(columns.headers(), columns.row_cells(r)))
        self.assertIn('A:PASS', cells['相机帧数对齐'])
        self.assertIn('A:PASS', cells['同行同步对齐(ms)'])


if __name__ == '__main__':
    unittest.main()
