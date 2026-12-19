"""MCAP 平铺落盘：同目录多录制按时间戳拆分，且各自只带自己的容器。"""
from pathlib import Path
import json
import shutil
import tempfile
import unittest

from ego_checker.data.discovery import discover_parts
from ego_checker.data.sessions import split_flat_recordings, _file_session_stamp

SOURCE = Path(r'G:\数据集\EGO_4B+wrist\1.1.8')


def _write_meta(directory, stamp, serial='EP11345679'):
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        'device': {'name': 'EGO_Pro', 'serial_number': serial},
        'recording': {'uuid': None,
                      'start_time': f'2026-11-11T{stamp[:2]}:{stamp[2:4]}:{stamp[4:6]}.000',
                      'sn': {}},
        'session': {},
        'files': {},
    }
    path = directory / f'meta_EGO_Pro_{serial}_20261111_{stamp}.json'
    path.write_text(json.dumps(data), encoding='utf-8')


@unittest.skipUnless(SOURCE.is_dir(), '需要本机 MCAP 样本')
class MccapFlatTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / 'flat'
        self.device = self.root / 'EGO_Pro_EP11345679_20261111_113019'
        part = self.device / 'part0001'
        part.mkdir(parents=True)
        sample = SOURCE / 'EGO_Pro_EP11345679_20261111_113019' / 'part0001' / (
            'EGO_Pro_EP11345679_20261111_113019_part0001.mcap')
        shutil.copy2(sample, part / sample.name)
        second = part / 'EGO_Pro_EP11345679_20261111_120000_part0001.mcap'
        shutil.copy2(sample, second)
        _write_meta(self.device, '113019')
        _write_meta(self.device, '120000')

    def tearDown(self):
        self._tmp.cleanup()

    def test_mcap_split_by_recording_stamp(self):
        parts, _ = discover_parts(self.root, input_mode='single', layout_mode='separate')
        split = split_flat_recordings(self.root, parts)
        stamps = sorted(p['recording_identity']['stamp'] for p in split)
        self.assertEqual(stamps, ['20261111_113019', '20261111_120000'])
        self.assertTrue(all(_file_session_stamp(p['mcap']) == p['recording_identity']['stamp']
                            for p in split))

    def test_flat_mode_keeps_recordings_apart(self):
        parts, error = discover_parts(self.root, input_mode='multi', layout_mode='flat')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 2)
        names = {p['name'] for p in parts}
        self.assertEqual(len(names), 2, names)
        for part in parts:
            stamp = (part.get('recording_identity') or {}).get('stamp')
            self.assertTrue(stamp, part)
            # 单设备纯 MCAP 分段：容器放在 mcap 键；多设备时汇总到 mcaps。
            containers = list(part.get('mcaps') or [])
            if not containers and part.get('mcap'):
                containers = [part['mcap']]
            self.assertEqual(len(containers), 1, containers)
            self.assertEqual(_file_session_stamp(containers[0]), stamp)


if __name__ == '__main__':
    unittest.main()
