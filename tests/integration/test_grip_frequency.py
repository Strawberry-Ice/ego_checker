"""JSON grip rates flow through CSV/session analysis and visible report errors."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import analyze_part, _record_grip_frequency, _run_checks
from ego_checker.analysis.timing import check_grip_sync
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import detail_rows, generate_html, _render_detail


class GripFrequencyIntegrationTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'grip_frequency_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = 1_790_000_000_000_000

    def part(self, name='UMI_TEST', rate=50, delta=19999):
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        camera = directory / f'{name}_camera_left_part0001_pts.csv'
        grip = directory / f'{name}_grip_part0001.csv'
        imu = directory / f'{name}_imu_part0001.csv'
        camera.write_text(f'timestamp_us\n{self.base - delta}\n{self.base + 10000}\n', encoding='utf-8')
        grip.write_text(f'timestamp_us\n{self.base}\n{self.base + 10000}\n{self.base + 20000}\n', encoding='utf-8')
        imu.write_text(f'timestamp_us\n{self.base}\n{self.base + 1000}\n', encoding='utf-8')
        meta = directory / f'meta_{name}.json'
        meta.write_text(json.dumps({'streams': {
            'grip': {'angle_sample_rate_hz': rate, 'enabled': True},
            'imu': {'accel_sample_rate_hz': 1000, 'gyro_sample_rate_hz': 1000},
        }}), encoding='utf-8')
        return {'name': 'part0001', 'path': directory, 'cameras': {'left_rgb': [camera]},
                'imu': [imu], 'extra': {'grip': [grip]}}

    def test_csv_pipeline_uses_json_in_both_modes_and_preserves_sources(self):
        part = self.part()
        files = list(part['path'].iterdir())
        hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        for adaptive in (False, True):
            with self.subTest(adaptive=adaptive):
                result = analyze_part(part, {'adaptive_thresholds': adaptive})
                sync = result.grip_sync['left_rgb']
                self.assertTrue(sync.passed)
                self.assertEqual(20000, sync.threshold_us)
                self.assertEqual(50, sync.frequency_hz)
                self.assertIn('meta_UMI_TEST.json', sync.frequency_source)
                self.assertIn('imu_sync_left_rgb', result.checks)
        self.assertEqual(hashes, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def test_csv_exact_threshold_is_fail(self):
        result = analyze_part(self.part(delta=20000))
        self.assertFalse(result.checks['grip_sync_left_rgb'])
        self.assertEqual(20000, result.grip_sync['left_rgb'].abnormal[0].value_us)

    def test_missing_or_invalid_json_falls_back_to_inference(self):
        # 夹具夹爪间隔 10000µs=100Hz；JSON 缺失/无效时回退推算并标注“推算”，
        # 夹爪同步仍执行（不再整项 ERROR），完好数据继续分析。
        for rate in (None, 0):
            with self.subTest(rate=rate):
                part = self.part(rate=rate)
                if rate is None:
                    next(part['path'].glob('meta_*.json')).unlink()  # Generated fixture only.
                result = analyze_part(part)
                self.assertEqual(100, result.grip_frequency_hz)
                self.assertIn('推算', result.grip_frequency_source)
                self.assertFalse(result.grip_frequency_error)
                self.assertIn('grip_sync_left_rgb', result.checks)
                self.assertIn('imu_sync_left_rgb', result.checks)
                html = generate_html([result], self.root / 'infer.html', self.root).read_text(encoding='utf-8')
                self.assertIn('推算', html)

    def test_no_grip_data_and_no_json_is_error(self):
        # 无夹爪数据可推算且无 JSON：夹爪同步不可用并报错，其它检查继续。
        part = self.part(rate=None)
        next(part['path'].glob('meta_*.json')).unlink()
        part['extra'] = {}
        result = analyze_part(part)
        self.assertIn('imu_sync_left_rgb', result.checks)
        self.assertFalse(result.grip_sync)

    def test_report_shows_json_source_and_actual_applied_threshold(self):
        result = analyze_part(self.part(rate=1016, delta=984))
        title, headers, rows = detail_rows(('grip_frequency', (result, 'left_rgb')))
        self.assertIn('夹爪频率', title)
        self.assertEqual('1016', rows[0][1])
        self.assertEqual('<0.984251969', rows[0][2])
        self.assertIn('streams.grip.angle_sample_rate_hz', rows[0][3])
        self.assertIn('已使用JSON频率', rows[0][4])
        html = generate_html([result], self.root / 'normal.html', self.root).read_text(encoding='utf-8')
        # 参数卡保留3位小数；详情表阈值列仍保留全精度（见上行断言）。
        self.assertIn('1016 Hz / 0.984 ms', html)
        self.assertIn('&lt; 0.984 ms', html)
        self.assertIn('1016 Hz', html)

    def test_session_csv_rates_stay_with_their_own_device(self):
        parts = [self.part('UMI_A', 50, 15000), self.part('UMI_B', 100, 15000)]
        session = {'name': 'part0001', 'path': self.root, '_multi_device': True,
                   'cameras': {}, 'camera_entries': [], 'imu': [], 'extra': {'grip': []}}
        for part in parts:
            session['camera_entries'].extend(part['cameras'].items())
            session['imu'].extend(part['imu'])
            session['extra']['grip'].extend(part['extra']['grip'])
        result = analyze_part(session)
        self.assertFalse(result.error)
        self.assertEqual(2, len(result.grip_sync))
        by_rate = {sync.frequency_hz: sync for sync in result.grip_sync.values()}
        self.assertEqual({50, 100}, set(by_rate))
        self.assertTrue(by_rate[50].passed)
        self.assertFalse(by_rate[100].passed)
        self.assertEqual({20000, 10000}, {sync.threshold_us for sync in by_rate.values()})

    def test_html_limits_detail_rows_and_keeps_full_abnormal_count(self):
        timestamps = [self.base - 20000 - index for index in range(60)]
        camera = CameraData('left_rgb', '左目', self.root / 'camera.csv',
                            timestamps, list(range(60)), 60)
        sync = check_grip_sync({'left_rgb': camera}, [self.base], frequency_hz=50)['left_rgb']
        descriptor = ('grip_sync', (sync, 'left_rgb'))
        self.assertEqual(60, len(detail_rows(descriptor)[2]))
        html = _render_detail(*descriptor)
        self.assertIn('还有 10 条', html)
        self.assertIn('60/', html)
        self.assertNotIn(str(timestamps[-1]), html)

    def test_missing_device_rate_is_not_borrowed(self):
        result = PartResult('part0001', self.root, multi_device=True)
        for role, device in (('left_rgb', 'UMI_A'), ('right_rgb', 'UMI_B')):
            result.cameras[role] = CameraData(role, role, self.root / f'{role}.csv',
                                            [self.base, self.base + 33333], [0, 1], 2)
            result.camera_device_by_role[role] = device
            result.grip_by_device[device] = [self.base, self.base + 10000]
        result.grip_frequency_hz_by_device['UMI_A'] = 50
        _run_checks(result, {})
        self.assertIn('left_rgb', result.grip_sync)
        self.assertNotIn('right_rgb', result.grip_sync)
        self.assertIn('不借用', result.unavailable_checks['grip_sync_right_rgb'])
        self.assertEqual('ERROR', result.business_status)

    def test_same_device_conflicting_sources_are_error(self):
        first = self.part('UMI_A', 50)
        second = self.part('UMI_B', 100)
        result = PartResult('part0001', self.root)
        _record_grip_frequency(result, first['extra']['grip'][0])
        _record_grip_frequency(result, second['extra']['grip'][0])
        self.assertIn('冲突', result.grip_frequency_error)
        self.assertIn('meta_UMI_A.json', result.grip_frequency_error)
        self.assertIn('meta_UMI_B.json', result.grip_frequency_error)
        self.assertEqual('ERROR', result.business_status)

    def test_no_grip_needs_no_grip_configuration_or_report_details(self):
        part = self.part()
        part['extra'] = {}
        no_grip = analyze_part(part)
        self.assertFalse(no_grip.grip_frequency_error)
        self.assertFalse(ReportColumns([no_grip]).grip_roles)
        with_grip = analyze_part(self.part('UMI_B'))
        columns = ReportColumns([with_grip, no_grip])
        index = columns.headers().index('夹爪与左目同步')
        self.assertIsNone(columns.row_details(no_grip)[index])


class GripDiscoveryAndResilienceTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'grip_frequency_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = 1_790_000_000_000_000

    def test_mag_encoder_csv_discovered_as_grip(self):
        from ego_checker.data.discovery import _csv_source_kind, discover_parts
        device = self.root / 'UMI_TEST-H264-20261111_140344_995'
        device.mkdir()
        (device / 'UMI_TEST_20261111_140344_camera_left_pts.csv').write_text(
            'timestamp_us\n1000000\n1033333\n', encoding='utf-8')
        mag = device / 'UMI_TEST_20261111_140344_mag_encoder.csv'
        mag.write_text('timestamp_us,angle_degree,status\n1000000,8.4,0\n1020000,8.5,0\n',
                       encoding='utf-8')
        self.assertEqual('grip', _csv_source_kind(mag))
        parts, error = discover_parts(self.root, input_mode='single', layout_mode='separate')
        self.assertFalse(error)
        grip = parts[0].get('extra', {}).get('grip', [])
        self.assertIn(mag, grip)

    def test_mcap_grip_topic_variants_recognized(self):
        from ego_checker.data.mcap import _is_grip_topic
        for topic in ('/grip', '/gripper', '/mag_encoder', '/camera/gripper'):
            self.assertTrue(_is_grip_topic(topic), topic)
        self.assertTrue(_is_grip_topic('/encoder', 'ego.MagEncoder'))
        self.assertFalse(_is_grip_topic('/camera/left'))

    def test_check_stage_failure_does_not_abort_part(self):
        # 需求3：某检查阶段评估参数计算抛错时，仅该项报错，其它检查继续完成。
        from unittest.mock import patch
        part = GripFrequencyIntegrationTests.part(self)
        with patch('ego_checker.app.analyzer.check_grip_sync',
                   side_effect=ValueError('夹爪同步缺少JSON配置频率')):
            result = analyze_part(part)
        self.assertTrue(result.checks_completed)
        self.assertIn('imu_sync_left_rgb', result.checks)
        self.assertIn('interval_left_rgb', result.checks)
        self.assertIn('grip_sync_left_rgb', result.unavailable_checks)
        self.assertIn('计算失败', result.unavailable_checks['grip_sync_left_rgb'])


if __name__ == '__main__':
    unittest.main()
