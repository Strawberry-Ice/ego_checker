"""多次录制平铺：按录制归属拆分共用 part 目录，并按 10s 阈值配对会话。"""
from datetime import datetime
from pathlib import Path
import json
import tempfile
import unittest

from ego_checker.app.workflow import (session_report_key, session_report_label,
                                      session_report_name, report_open_target,
                                      report_done_payload)
from ego_checker.data.discovery import discover_parts
from ego_checker.data.sessions import (_file_session_stamp, _parse_start,
                                       _same_session_start, split_flat_recordings)


def _meta(path, name, serial, uuid, start, parts, master=''):
    sn = {'self_serial_number': serial}
    if master:
        sn['master_sn'] = master
    data = {
        'device': {'name': name, 'serial_number': serial, 'firmware_version': '1.0.0'},
        'recording': {'uuid': uuid, 'start_time': start, 'sn': sn, 'status': 'completed'},
        'session': {},
        'files': {key: value for key, value in parts.items()},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


class SessionStampTests(unittest.TestCase):
    def test_filename_stamp_extracted(self):
        self.assertEqual(
            _file_session_stamp('EGO-4B_AZLV961003G_20261109_194958_camera_left_part0001_pts.csv'),
            '20261109_194958')
        self.assertEqual(_file_session_stamp('no-stamp.csv'), '')

    def test_epoch_start_is_invalid(self):
        self.assertIsNone(_parse_start('1970-01-01T08:00:00.000'))
        self.assertIsNone(_parse_start(''))
        self.assertEqual(_parse_start('2026-11-09T18:27:18.516'),
                         datetime(2026, 11, 9, 18, 27, 18, 516000))

    def test_ten_second_tolerance(self):
        base = datetime(2026, 11, 9, 18, 27, 18)
        self.assertTrue(_same_session_start(base, datetime(2026, 11, 9, 18, 27, 27)))
        self.assertFalse(_same_session_start(base, datetime(2026, 11, 9, 18, 27, 29)))
        self.assertFalse(_same_session_start(base, datetime(2026, 11, 9, 18, 41, 56)))
        self.assertTrue(_same_session_start(None, None))
        self.assertFalse(_same_session_start(base, None))


class FlatSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.device = self.root / '主设备'
        self.device.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _camera(self, part, stamp, role='camera_left'):
        folder = self.device / part
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'EGO-4B_AZLV961003G_{stamp}_{role}_{part}_pts.csv'
        path.write_text('timestamp_us\n100\n', encoding='utf-8')
        return path

    def test_shared_part_directory_split_by_session_stamp(self):
        first = self._camera('part0001', '20261109_182713')
        second = self._camera('part0001', '20261109_194958')
        _meta(self.device / 'meta_EGO-4B_X_20261109_182713.json', 'EGO-4B', 'X',
              'uuid-a', '2026-11-09T18:27:18.516', {'video_left': f'part0001/{first.name}'})
        _meta(self.device / 'meta_EGO-4B_X_20261109_194958.json', 'EGO-4B', 'X',
              'uuid-b', '2026-11-09T19:49:58.000', {'video_left': f'part0001/{second.name}'})

        parts, error = discover_parts(self.root, input_mode='multi', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 2)
        stamps = sorted(p['recording_identity']['stamp'] for p in parts)
        self.assertEqual(stamps, ['20261109_182713', '20261109_194958'])
        for part in parts:
            self.assertEqual(len(part['cameras']['left_rgb']), 1)

    def test_single_recording_keeps_original_grouping(self):
        only = self._camera('part0001', '20261109_182713')
        _meta(self.device / 'meta_EGO-4B_X_20261109_182713.json', 'EGO-4B', 'X',
              'uuid-a', '2026-11-09T18:27:18.516', {'video_left': f'part0001/{only.name}'})
        parts, error = discover_parts(self.root, input_mode='multi', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        self.assertIsNone(parts[0].get('recording_identity'))

    def test_invalid_mode_rejected(self):
        parts, error = discover_parts(self.root, input_mode='multi', layout_mode='bogus')
        self.assertEqual(parts, [])
        self.assertIn('落盘格式', error)

    def test_single_flat_splits_shared_part_directory(self):
        first = self._camera('part0001', '20261109_182713')
        second = self._camera('part0001', '20261109_194958')
        _meta(self.device / 'meta_EGO-4B_X_20261109_182713.json', 'EGO-4B', 'X',
              'uuid-a', '2026-11-09T18:27:18.516', {'video_left': f'part0001/{first.name}'})
        _meta(self.device / 'meta_EGO-4B_X_20261109_194958.json', 'EGO-4B', 'X',
              'uuid-b', '2026-11-09T19:49:58.000', {'video_left': f'part0001/{second.name}'})

        parts, error = discover_parts(self.root, input_mode='single', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 2)
        stamps = sorted(p['recording_identity']['stamp'] for p in parts)
        self.assertEqual(stamps, ['20261109_182713', '20261109_194958'])
        for part in parts:
            self.assertEqual(len(part['cameras']['left_rgb']), 1)
            info = part.get('session_info') or {}
            self.assertTrue(info.get('id'))
            self.assertTrue(info.get('session_start'))
        starts = sorted(p['session_info']['session_start'] for p in parts)
        self.assertEqual(starts, ['2026-11-09T18:27:18', '2026-11-09T19:49:58'])
        names = [p['name'] for p in parts]
        self.assertEqual(len(names), len(set(names)))

    def test_single_flat_single_recording_keeps_session_identity(self):
        only = self._camera('part0001', '20261109_182713')
        _meta(self.device / 'meta_EGO-4B_X_20261109_182713.json', 'EGO-4B', 'X',
              'uuid-a', '2026-11-09T18:27:18.516', {'video_left': f'part0001/{only.name}'})
        parts, error = discover_parts(self.root, input_mode='single', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]['session_info']['session_start'], '2026-11-09T18:27:18')

    def test_single_separate_keeps_original_grouping(self):
        self._camera('part0001', '20261109_182713')
        self._camera('part0001', '20261109_194958')
        _meta(self.device / 'meta_EGO-4B_X_20261109_182713.json', 'EGO-4B', 'X',
              'uuid-a', '2026-11-09T18:27:18.516', {})
        _meta(self.device / 'meta_EGO-4B_X_20261109_194958.json', 'EGO-4B', 'X',
              'uuid-b', '2026-11-09T19:49:58.000', {})
        parts, error = discover_parts(self.root, input_mode='single', layout_mode='separate')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        self.assertEqual(len(parts[0]['cameras']['left_rgb']), 2)
        self.assertFalse(parts[0].get('session_info'))


class MultiDeviceFlatTests(unittest.TestCase):
    """多设备共用同一平铺目录：两台设备同秒开始时时间戳相同，归属不能互相覆盖."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / '录制根'
        self.session = self.root / 'session003'
        self.part = self.session / 'part0001'
        self.part.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _csv(self, name):
        path = self.part / name
        path.write_text('timestamp_us\n100\n', encoding='utf-8')
        return name

    def _meta(self, filename, device, serial, sn, declared):
        data = {
            'device': {'name': device, 'serial_number': serial, 'firmware_version': '1.0.0'},
            'recording': {'uuid': 'shared-uuid', 'start_time': '2026-11-27T13:02:11.494',
                          'sn': sn},
            'session': {},
            'files': ({'全部': [f'part0001/{item}' for item in declared]} if declared else {}),
        }
        (self.session / filename).write_text(
            json.dumps(data, ensure_ascii=False), encoding='utf-8')

    def _fixture(self, declare_files):
        ego_cameras = ['camera_left_part0001_pts.csv',
                       'camera_right_part0001_pts.csv',
                       'camera_left_side_part0001_pts.csv',
                       'camera_right_side_part0001_pts.csv']
        ego = [self._csv(f'EGO-4B_AZRKA610017_20261127_130204_{suffix}')
               for suffix in ego_cameras]
        ego_imu = self._csv('EGO-4B_AZRKA610017_20261127_130204_imu_part0001.csv')
        left = [self._csv('WristCam-L_BM249610089_20261127_130206_part0001_pts.csv')]
        left_imu = self._csv('WristCam-L_BM249610089_20261127_130206_imu_part0001.csv')
        right = [self._csv('WristCam-R_BM17961007M_20261127_130206_part0001_pts.csv')]
        right_imu = self._csv('WristCam-R_BM17961007M_20261127_130206_imu_part0001.csv')
        declared_ego = ego + [ego_imu] if declare_files else []
        declared_left = left + [left_imu] if declare_files else []
        declared_right = right + [right_imu] if declare_files else []
        self._meta('meta_EGO-4B_AZRKA610017_20261127_130204.json', 'EGO-4B', 'AZRKA610017',
                   {'self_serial_number': 'AZRKA610017', 'slave_left_sn': 'BM249610089',
                    'slave_right_sn': 'BM17961007M'}, declared_ego)
        self._meta('meta_WristCam-L_BM249610089_20261127_130206.json', 'WristCam-L',
                   'BM249610089',
                   {'self_serial_number': 'BM249610089', 'master_sn': 'AZRKA610017'},
                   declared_left)
        self._meta('meta_WristCam-R_BM17961007M_20261127_130206.json', 'WristCam-R',
                   'BM17961007M',
                   {'self_serial_number': 'BM17961007M', 'master_sn': 'AZRKA610017'},
                   declared_right)

    def _assert_split_keeps_three_devices(self):
        parts, error = discover_parts(self.root, input_mode='single', layout_mode='separate')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        split = split_flat_recordings(self.root, parts)
        identities = sorted((p['recording_identity']['device'],
                             p['recording_identity']['serial']) for p in split)
        self.assertEqual(identities, [('EGO-4B', 'AZRKA610017'),
                                      ('WristCam-L', 'BM249610089'),
                                      ('WristCam-R', 'BM17961007M')])
        by_device = {p['recording_identity']['device']: p for p in split}
        self.assertEqual(sorted(by_device['EGO-4B']['cameras']),
                         ['left_rgb', 'right_rgb', 'side_left', 'side_right'])
        self.assertEqual(by_device['EGO-4B']['imu'],
                         [self.part / 'EGO-4B_AZRKA610017_20261127_130204_imu_part0001.csv'])
        for device, role in (('WristCam-L', 'wrist_left'), ('WristCam-R', 'wrist_right')):
            self.assertEqual(list(by_device[device]['cameras']), [role])
            self.assertEqual(len(by_device[device]['imu']), 1)

    def test_declared_files_keep_same_stamp_devices_apart(self):
        self._fixture(declare_files=True)
        self._assert_split_keeps_three_devices()

    def test_device_prefix_and_stamp_resolve_without_declarations(self):
        self._fixture(declare_files=False)
        self._assert_split_keeps_three_devices()

    def test_multi_device_flat_session_has_no_missing_slave_error(self):
        self._fixture(declare_files=True)
        parts, error = discover_parts(self.root, input_mode='multi', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        part = parts[0]
        self.assertFalse(part.get('session_error'))
        self.assertEqual(sorted(part['cameras']),
                         ['left_rgb', 'right_rgb', 'side_left', 'side_right',
                          'wrist_left', 'wrist_right'])
        self.assertEqual(len(part['imu']), 3)
        self.assertEqual(set(part['device_name_by_source'].values()),
                         {'EGO-4B', 'WristCam-L', 'WristCam-R'})

    def test_ambiguous_stamp_without_device_identity_keeps_part(self):
        # 文件名和设备身份都不参与时，同秒两台设备只剩时间戳可判，必须保留原分组。
        self._csv('camera_left_20261127_130204_part0001_pts.csv')
        self._csv('camera_right_20261127_130204_part0001_pts.csv')
        self._meta('meta_A_AA_20261127_130204.json', 'WristCam-L', 'BM249610089',
                   {'self_serial_number': 'BM249610089', 'master_sn': 'AZRKA610017'}, [])
        self._meta('meta_B_BB_20261127_130204.json', 'WristCam-R', 'BM17961007M',
                   {'self_serial_number': 'BM17961007M', 'master_sn': 'AZRKA610017'}, [])
        parts, _ = discover_parts(self.root, input_mode='single', layout_mode='separate')
        split = split_flat_recordings(self.root, parts)
        self.assertEqual(len(split), 1)
        self.assertIsNone(split[0].get('recording_identity'))


class ReportNamingTests(unittest.TestCase):
    def test_report_name_carries_session_start(self):
        key = ('H:/x|uuid|abc|2026-11-09T18:27:18.516000', '2026-11-09T18:27:18')
        self.assertEqual(session_report_label(key), '2026-11-09 18:27:18')
        self.assertTrue(session_report_name(key).startswith('Ego同步帧测试报告_2026-11-09_182718'))

    def test_same_start_time_reports_do_not_collide(self):
        left = ('H:/x|uuid|aaa', '2026-11-09T15:19:44')
        right = ('H:/x|uuid|bbb', '2026-11-09T15:19:44')
        self.assertNotEqual(session_report_name(left), session_report_name(right))

    def test_result_and_part_share_key(self):
        part = {'session_info': {'id': 'sid', 'session_start': '2026-11-09T18:27:18'}}

        class Result:
            session_info = {'id': 'sid', 'session_start': '2026-11-09T18:27:18'}

        self.assertEqual(session_report_key(part), session_report_key(Result()))

    def test_report_done_payload_keeps_multiple_paths(self):
        single = Path('H:/out/Ego同步帧测试报告_a.html')
        self.assertEqual(report_done_payload(single), str(single))
        many = [Path('H:/out/Ego同步帧测试报告_a.html'),
                Path('H:/out/Ego同步帧测试报告_b.html')]
        payload = report_done_payload(many)
        self.assertIsInstance(payload, list)
        self.assertEqual(payload, [str(p) for p in many])
        self.assertEqual(report_done_payload(many[:1]), str(many[0]))

    def test_report_open_target_single_file_multi_directory(self):
        self.assertEqual(report_open_target('H:/out/a.html'), Path('H:/out/a.html'))
        self.assertEqual(report_open_target(['H:/out/a.html']), Path('H:/out/a.html'))
        self.assertEqual(report_open_target(['H:/out/a.html', 'H:/out/b.html']),
                         Path('H:/out'))
        self.assertIsNone(report_open_target([]))
        self.assertIsNone(report_open_target(''))


if __name__ == '__main__':
    unittest.main()
