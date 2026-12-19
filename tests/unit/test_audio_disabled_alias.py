"""音频证据路径兼容录制端短名 audio_enabled（与 meta 校验同口径）。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.audio import _check_profile, audio_enabled_flag
from ego_checker.app.audio import missing_audio
from ego_checker.domain.audio import AudioEvidence, CorruptAudio


def _part_with_meta(tmp, audio_profile):
    dev = tmp / 'EGO_SN001_20261109_182713'
    dev.mkdir(parents=True, exist_ok=True)
    meta = {
        'device': {'name': 'EGO', 'serial_number': 'SN001'},
        'recording': {'uuid': 'u', 'start_time': '2026-11-09T18:27:18.000',
                      'sn': {'self_serial_number': 'SN001'}},
        'streams': {'audio': audio_profile},
    }
    (dev / 'meta_EGO_SN001_20261109_182713.json').write_text(
        json.dumps(meta), encoding='utf-8')
    imu = dev / 'EGO_SN001_20261109_182713_imu_part0001.csv'
    imu.write_text('timestamp_us,x,y,z,type\n1,1,1,1,accel\n', encoding='utf-8')
    return {'path': dev, 'cameras': {}, 'imu': [imu]}


class AudioEnabledFlagTests(unittest.TestCase):
    def test_canonical_and_alias(self):
        self.assertIs(audio_enabled_flag({'enabled': False}), False)
        self.assertIs(audio_enabled_flag({'audio_enabled': False}), False)
        self.assertIs(audio_enabled_flag({'audio_enabled': True}), True)
        self.assertIsNone(audio_enabled_flag({}))
        self.assertIs(audio_enabled_flag({'enabled': False, 'audio_enabled': True}), False)


class MissingAudioAliasTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_alias_disabled_is_na(self):
        part = _part_with_meta(self.root, {'audio_enabled': False})
        evidence = missing_audio(part)
        self.assertEqual(evidence.status, 'N/A')
        self.assertEqual(evidence.reason, '明确禁用音频')

    def test_canonical_disabled_still_na(self):
        part = _part_with_meta(self.root, {'enabled': False})
        evidence = missing_audio(part)
        self.assertEqual(evidence.status, 'N/A')
        self.assertEqual(evidence.reason, '明确禁用音频')

    def test_alias_enabled_missing_file_fails(self):
        part = _part_with_meta(self.root, {'audio_enabled': True})
        evidence = missing_audio(part)
        self.assertEqual(evidence.status, 'FAIL')
        self.assertEqual(evidence.reason, '缺失文件')

    def test_unknown_flag_stays_unproven(self):
        part = _part_with_meta(self.root, {})
        evidence = missing_audio(part)
        self.assertIn('未证明音频已禁用', evidence.reason)


class CheckProfileAliasTests(unittest.TestCase):
    def test_alias_disabled_rejects_payload(self):
        evidence = AudioEvidence('x.wav')
        with self.assertRaises(CorruptAudio):
            _check_profile(evidence, {'streams': {'audio': {'audio_enabled': False}}})

    def test_canonical_disabled_rejects_payload(self):
        evidence = AudioEvidence('x.wav')
        with self.assertRaises(CorruptAudio):
            _check_profile(evidence, {'streams': {'audio': {'enabled': False}}})

    def test_alias_enabled_matching_format_passes(self):
        evidence = AudioEvidence('x.wav')
        evidence.rate, evidence.channels, evidence.bits = 48000, 1, 16
        _check_profile(evidence, {'streams': {'audio': {
            'audio_enabled': True, 'sample_rate_hz': 48000,
            'channels': 1, 'bits_per_sample': 16}}})


if __name__ == '__main__':
    unittest.main()
