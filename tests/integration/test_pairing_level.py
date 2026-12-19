"""多设备配对等级：meta 校验配对与父目录配对的行为契约。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.data.discovery import discover_parts


class PairingLevelTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'session_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def device(self, name, serial, start, sn):
        directory = self.root / name
        (directory / 'part0001').mkdir(parents=True)
        meta = {'device': {'name': name.split('_')[0], 'serial_number': serial},
                'recording': {'uuid': 'u-' + serial, 'start_time': start, 'sn': sn}}
        (directory / f'meta_{name}.json').write_text(json.dumps(meta), encoding='utf-8')
        (directory / 'part0001' / f'{name}_part0001_camera_left_pts.csv').write_text(
            'timestamp_us\n1000000\n1033333\n', encoding='utf-8')
        (directory / 'part0001' / f'{name}_part0001_imu.csv').write_text(
            'timestamp_us\n1000000\n1001000\n', encoding='utf-8')

    def divergent_master_slave(self):
        # 主从互指但开始时间相差 22 分钟：meta 模式按时间拆分，父目录模式强制组合。
        self.device('EGO-4B_AAA_20261112_211003', 'AAA', '2026-11-12T20:48:06.000',
                    {'self_serial_number': 'AAA', 'slave_1_sn': 'BBB', 'slave_2_sn': 'CCC'})
        self.device('WristCam-L_BBB_20261112_211005', 'BBB', '2026-11-12T21:10:08.000',
                    {'self_serial_number': 'BBB', 'master_sn': 'AAA'})
        self.device('WristCam-R_CCC_20261112_211005', 'CCC', '2026-11-12T21:10:08.000',
                    {'self_serial_number': 'CCC', 'master_sn': 'AAA'})

    def test_meta_mode_splits_divergent_start_and_errors(self):
        self.divergent_master_slave()
        parts, error = discover_parts(self.root, input_mode='multi', pairing_level='meta')
        self.assertFalse(error)
        self.assertEqual(3, len(parts))
        self.assertTrue(all(p.get('session_error') for p in parts))

    def test_parent_mode_pairs_by_directory_without_validation(self):
        self.divergent_master_slave()
        parts, error = discover_parts(self.root, input_mode='multi', pairing_level='parent')
        self.assertFalse(error)
        self.assertEqual(1, len(parts))
        self.assertTrue(parts[0].get('_multi_device'))
        self.assertFalse(parts[0].get('session_error'))
        self.assertEqual(3, len(parts[0]['device_dirs']))
        self.assertTrue(any('父目录配对' in w for w in parts[0]['session_info']['warnings']))

    def test_parent_mode_keeps_uuid_conflict_as_warning_not_error(self):
        # 不同 UUID 在 meta 模式冲突报错；父目录模式仅告警，不阻断。
        self.device('EGO-4B_AAA_20261112_211003', 'AAA', '2026-11-12T21:10:03.000',
                    {'self_serial_number': 'AAA'})
        self.device('WristCam-L_BBB_20261112_211005', 'BBB', '2026-11-12T21:10:05.000',
                    {'self_serial_number': 'BBB'})
        meta_parts, _ = discover_parts(self.root, input_mode='multi', pairing_level='meta')
        parent_parts, _ = discover_parts(self.root, input_mode='multi', pairing_level='parent')
        self.assertEqual(1, len(parent_parts))
        self.assertFalse(parent_parts[0].get('session_error'))

    def test_default_pairing_is_meta(self):
        self.divergent_master_slave()
        default_parts, _ = discover_parts(self.root, input_mode='multi')
        meta_parts, _ = discover_parts(self.root, input_mode='multi', pairing_level='meta')
        self.assertEqual(len(meta_parts), len(default_parts))

    def test_invalid_pairing_level_rejected(self):
        parts, error = discover_parts(self.root, input_mode='multi', pairing_level='bogus')
        self.assertEqual([], parts)
        self.assertIn('配对等级', error)

    def test_single_mode_ignores_pairing_level(self):
        self.divergent_master_slave()
        parts, error = discover_parts(self.root, input_mode='single', pairing_level='parent')
        self.assertFalse(error)
        self.assertEqual(3, len(parts))
        self.assertTrue(all(not p.get('_multi_device') for p in parts))


if __name__ == '__main__':
    unittest.main()