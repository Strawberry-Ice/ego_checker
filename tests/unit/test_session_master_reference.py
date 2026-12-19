"""主设备自引用 master_sn：降级为告警，不阻断会话成立。"""
from pathlib import Path
import json
import tempfile
import unittest

from ego_checker.data.sessions import SessionIndex, _group_error, _group_warnings


def _write_meta(directory, name, serial, start, master):
    directory.mkdir(parents=True, exist_ok=True)
    sn = {'self_serial_number': serial}
    if master is not None:
        sn['master_sn'] = master
    data = {
        'device': {'name': name, 'serial_number': serial, 'firmware_version': '1.0.0'},
        'recording': {'uuid': None, 'start_time': start, 'sn': sn, 'status': 'completed'},
        'session': {},
    }
    path = directory / f'meta_{name}_{serial}_{start[:10].replace("-", "")}.json'
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return path


class SelfReferencedMasterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _devices(self, master):
        start = '2026-11-11T11:30:27.897'
        for name, serial in (('EGO_Pro', 'EP11345679'),
                             ('WristCam-L-1-L', 'BM2H864007P'),
                             ('WristCam-R-2-R', 'BM1H8640060')):
            _write_meta(self.root / f'{name}_{serial}', name, serial, start, master)
        index = SessionIndex(self.root)
        return [index.identity(d, []) for d in sorted(self.root.iterdir()) if d.is_dir()]

    def test_self_reference_is_warning_not_error(self):
        devices = self._devices('EP11345679')
        self.assertEqual(_group_error(devices), [])
        warnings = _group_warnings(devices)
        self.assertEqual(len(warnings), 1)
        self.assertIn('主设备自身写为 master_sn', warnings[0])
        self.assertIn('EP11345679', warnings[0])

    def test_missing_master_still_error(self):
        devices = self._devices('NOT-IN-SESSION')
        errors = _group_error(devices)
        self.assertTrue(any('主设备引用不在本会话内' in e for e in errors), errors)
        self.assertEqual(_group_warnings(devices), [])

    def test_session_identity_shares_start_without_uuid(self):
        devices = self._devices('EP11345679')
        # 无 uuid 时仍可用开始时间判定同批；身份本身不报错。
        self.assertEqual(len({d['start'] for d in devices}), 1)
        self.assertTrue(all(not d['uuid'] for d in devices))
        self.assertEqual(_group_error(devices), [])


if __name__ == '__main__':
    unittest.main()
