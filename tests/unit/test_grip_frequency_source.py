"""Grip synchronization uses the owning JSON, never measured sample spacing."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.timing import check_grip_sync, grip_theoretical_interval_us
from ego_checker.data.grip_frequency import GRIP_RATE_FIELD, resolve_grip_frequency
from ego_checker.domain.models import CameraData


class GripFrequencySourceTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'grip_frequency_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.part = self.root / 'part0001'
        self.part.mkdir()
        self.source = self.part / 'UMI_TEST_grip_part0001.csv'
        self.source.write_text('timestamp_us\n1000000\n1010000\n1020000\n', encoding='utf-8')

    def metadata(self, rate=50, name='UMI_TEST', directory=None, profile=None):
        directory = directory or self.root
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f'meta_{name}.json'
        path.write_text(json.dumps({'streams': {'grip': profile if profile is not None else {
            'enabled': True, 'angle_sample_rate_hz': rate,
        }}}), encoding='utf-8')
        return path

    def test_exact_recording_field_and_source(self):
        path = self.metadata()
        resolved = resolve_grip_frequency(self.source)
        self.assertEqual(50, resolved.rate_hz)
        self.assertFalse(resolved.error)
        self.assertEqual(f'{path}: {GRIP_RATE_FIELD}', resolved.source)
        self.assertEqual(20000, grip_theoretical_interval_us(resolved.rate_hz))

    def test_no_matching_json_infers_from_timestamps_with_label(self):
        # 无匹配 JSON（含外来元数据）时回退时间戳推算，来源必须标注“推算”。
        grip_ts = [1_000_000 + index * 20_000 for index in range(50)]  # 50Hz
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                if foreign:
                    self.metadata(name='OTHER')
                resolved = resolve_grip_frequency(self.source, grip_ts)
                self.assertEqual(50, resolved.rate_hz)
                self.assertFalse(resolved.error)
                self.assertIn('推算', resolved.source)

    def test_no_json_and_no_timestamps_cannot_infer(self):
        resolved = resolve_grip_frequency(self.source)
        self.assertIsNone(resolved.rate_hz)
        self.assertIn('没有可用于推算夹爪频率的连续时间戳', resolved.error)

    def test_inference_snaps_to_nominal_rate(self):
        # 实测约 51Hz（间隔 19600µs）应在容差内吸附到标称 50Hz，并保留实测说明。
        grip_ts = [1_000_000 + index * 19_600 for index in range(50)]
        resolved = resolve_grip_frequency(self.source, grip_ts)
        self.assertEqual(50, resolved.rate_hz)
        self.assertIn('推算', resolved.source)
        self.assertIn('实测', resolved.source)

    def test_invalid_json_falls_back_to_inference(self):
        self.metadata(profile={'enabled': True, 'angle_sample_rate_hz': 0})
        grip_ts = [1_000_000 + index * 20_000 for index in range(50)]
        resolved = resolve_grip_frequency(self.source, grip_ts)
        self.assertEqual(50, resolved.rate_hz)
        self.assertIn('推算', resolved.source)
        self.assertIn('夹爪JSON频率无效', resolved.source)

    def test_disabled_json_does_not_fall_back(self):
        self.metadata(profile={'enabled': False, 'angle_sample_rate_hz': 50})
        grip_ts = [1_000_000 + index * 20_000 for index in range(50)]
        resolved = resolve_grip_frequency(self.source, grip_ts)
        self.assertIsNone(resolved.rate_hz)
        self.assertIn('禁用夹爪', resolved.error)

    def test_invalid_configuration_never_falls_back(self):
        for raw in (None, 0, -50, True, [], {}, 'bad', float('nan'), float('inf'), 1e-320, 10**400):
            with self.subTest(raw=raw):
                path = self.metadata(raw)
                resolved = resolve_grip_frequency(self.source)
                self.assertIsNone(resolved.rate_hz)
                self.assertIn(str(path), resolved.error)
                self.assertIn(GRIP_RATE_FIELD, resolved.error)

    def test_alias_is_not_guessed(self):
        self.metadata(profile={'enabled': True, 'sample_rate_hz': 50})
        self.assertIn('频率无效', resolve_grip_frequency(self.source).error)

    def test_disabled_and_invalid_profile_are_errors(self):
        for profile in ({'enabled': False, 'angle_sample_rate_hz': 50}, []):
            with self.subTest(profile=profile):
                self.metadata(profile=profile)
                self.assertTrue(resolve_grip_frequency(self.source).error)

    def test_declared_relative_file_matches_without_identity_prefix(self):
        for profile in ({'file': f'part0001/{self.source.name}'},
                        {'segments': [{'file': f'part0001/{self.source.name}'}]}):
            with self.subTest(profile=profile):
                self.metadata(name='OTHER', profile=dict(profile, angle_sample_rate_hz=75.5))
                self.assertEqual(75.5, resolve_grip_frequency(self.source).rate_hz)

    def test_files_grip_declaration_matches(self):
        path = self.metadata(name='OTHER')
        data = json.loads(path.read_text(encoding='utf-8'))
        data['files'] = {'grip': f'part0001/{self.source.name}'}
        path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(50, resolve_grip_frequency(self.source).rate_hz)

    def test_matching_filename_in_foreign_directory_is_not_enough(self):
        self.metadata(name='OTHER', profile={
            'file': f'foreign/{self.source.name}', 'angle_sample_rate_hz': 50})
        self.assertIsNone(resolve_grip_frequency(self.source).rate_hz)

    def test_root_metadata_precedes_calib_and_calib_is_supported(self):
        calib = self.metadata(100, directory=self.root / 'calib')
        self.assertIn(str(calib), resolve_grip_frequency(self.source).source)
        root = self.metadata(50)
        resolved = resolve_grip_frequency(self.source)
        self.assertEqual(50, resolved.rate_hz)
        self.assertIn(str(root), resolved.source)

    def test_malformed_selected_json_does_not_use_calib_fallback(self):
        self.metadata(100, directory=self.root / 'calib')
        path = self.metadata()
        path.write_text('{broken', encoding='utf-8')
        resolved = resolve_grip_frequency(self.source)
        self.assertIsNone(resolved.rate_hz)
        self.assertIn(str(path), resolved.error)

    def test_multiple_matching_metadata_are_ambiguous(self):
        self.metadata()
        other = self.metadata(name='OTHER', profile={
            'file': f'part0001/{self.source.name}', 'angle_sample_rate_hz': 50})
        self.assertIn(str(other), resolve_grip_frequency(self.source).error)
        self.assertIn('不唯一', resolve_grip_frequency(self.source).error)

    def test_mcap_identity_matches_its_recording_json(self):
        self.metadata()
        self.assertEqual(50, resolve_grip_frequency(self.part / 'UMI_TEST_part0001.mcap').rate_hz)
        self.assertEqual(50, resolve_grip_frequency(self.root / 'UMI_TEST.mcap').rate_hz)

    def metadata_gripper(self, rate=50, name='UMI_TEST', directory=None, profile=None):
        directory = directory or self.root
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f'meta_{name}.json'
        path.write_text(json.dumps({'streams': {'gripper': profile if profile is not None else {
            'enabled': True, 'angle_sample_rate_hz': rate,
        }}}), encoding='utf-8')
        return path

    def test_gripper_key_alone_is_accepted(self):
        path = self.metadata_gripper()
        resolved = resolve_grip_frequency(self.source)
        self.assertEqual(50, resolved.rate_hz)
        self.assertFalse(resolved.error)
        self.assertEqual(f'{path}: streams.gripper.angle_sample_rate_hz', resolved.source)
        self.assertEqual(20000, grip_theoretical_interval_us(resolved.rate_hz))

    def test_gripper_key_invalid_configuration_never_falls_back(self):
        for raw in (None, 0, -50, True, [], {}, 'bad', float('nan'), float('inf')):
            with self.subTest(raw=raw):
                path = self.metadata_gripper(raw)
                resolved = resolve_grip_frequency(self.source)
                self.assertIsNone(resolved.rate_hz)
                self.assertIn(str(path), resolved.error)
                self.assertIn('streams.gripper.angle_sample_rate_hz', resolved.error)

    def test_gripper_disabled_profile_is_error(self):
        self.metadata_gripper(profile={'enabled': False, 'angle_sample_rate_hz': 50})
        self.assertIn('禁用夹爪', resolve_grip_frequency(self.source).error)

    def write_streams(self, streams, name='UMI_TEST'):
        path = self.root / f'meta_{name}.json'
        path.write_text(json.dumps({'streams': streams}), encoding='utf-8')
        return path

    def test_both_keys_agree_use_primary_grip_source(self):
        path = self.write_streams({
            'grip': {'enabled': True, 'angle_sample_rate_hz': 50},
            'gripper': {'enabled': True, 'angle_sample_rate_hz': 50},
        })
        resolved = resolve_grip_frequency(self.source)
        self.assertEqual(50, resolved.rate_hz)
        self.assertEqual(f'{path}: {GRIP_RATE_FIELD}', resolved.source)

    def test_both_keys_conflicting_rates_are_error(self):
        self.write_streams({
            'grip': {'enabled': True, 'angle_sample_rate_hz': 50},
            'gripper': {'enabled': True, 'angle_sample_rate_hz': 100},
        })
        resolved = resolve_grip_frequency(self.source)
        self.assertIsNone(resolved.rate_hz)
        self.assertIn('冲突', resolved.error)
        self.assertIn('streams.grip.angle_sample_rate_hz=50', resolved.error)
        self.assertIn('streams.gripper.angle_sample_rate_hz=100', resolved.error)

    def test_gripper_declared_relative_file_matches_without_identity_prefix(self):
        for profile in ({'file': f'part0001/{self.source.name}'},
                        {'segments': [{'file': f'part0001/{self.source.name}'}]}):
            with self.subTest(profile=profile):
                self.metadata_gripper(name='OTHER', profile=dict(profile, angle_sample_rate_hz=75.5))
                self.assertEqual(75.5, resolve_grip_frequency(self.source).rate_hz)

    def test_files_gripper_declaration_matches(self):
        path = self.metadata_gripper(name='OTHER')
        data = json.loads(path.read_text(encoding='utf-8'))
        data['files'] = {'gripper': f'part0001/{self.source.name}'}
        path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(50, resolve_grip_frequency(self.source).rate_hz)

    def test_sync_uses_json_period_instead_of_measured_ten_ms(self):
        self.metadata()
        rate = resolve_grip_frequency(self.source).rate_hz
        grip = [1_000_000, 1_010_000, 1_020_000]
        for delta, passed in ((19999, True), (20000, False), (20001, False)):
            with self.subTest(delta=delta):
                cam = CameraData(role='left_rgb', label='左目', file=self.source,
                                 timestamps=[1_000_000 - delta], rows=[0])
                sync = check_grip_sync({cam.role: cam}, grip, frequency_hz=rate)[cam.role]
                self.assertEqual(20000, sync.threshold_us)
                self.assertEqual(passed, sync.passed)

    def test_fractional_period_is_not_snapped_or_rounded(self):
        for rate in (75.5, 1016):
            with self.subTest(rate=rate):
                self.metadata(rate)
                resolved = resolve_grip_frequency(self.source)
                self.assertEqual(rate, resolved.rate_hz)
                cam = CameraData(role='left_rgb', label='左目', file=self.source,
                                 timestamps=[1_000_984], rows=[0])
                sync = check_grip_sync({cam.role: cam}, [1_000_000],
                                       frequency_hz=resolved.rate_hz)[cam.role]
                self.assertEqual(1_000_000 / rate, sync.threshold_us)
                self.assertTrue(sync.passed)

    def test_direct_matcher_requires_explicit_frequency_or_threshold(self):
        cam = CameraData(role='left_rgb', label='左目', file=self.source,
                         timestamps=[1_000_000], rows=[0])
        with self.assertRaisesRegex(ValueError, 'JSON'):
            check_grip_sync({cam.role: cam}, [1_000_000, 1_010_000])
        self.assertTrue(check_grip_sync({cam.role: cam}, [1_000_000], threshold_us=1)[cam.role].passed)
        for rate in (None, True, [], float('inf'), -1):
            with self.subTest(rate=rate), self.assertRaises(ValueError):
                grip_theoretical_interval_us(rate)


if __name__ == '__main__':
    unittest.main()
