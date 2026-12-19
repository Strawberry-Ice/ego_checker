"""A magnetic reference controls triad checks; configuration errors remain visible."""
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import analyze_part
from ego_checker.analysis.context import apply_imu_segment_context
from ego_checker.analysis.imu_frequency import audit_magnetic_frequency
from ego_checker.data.csv_readers import SensorSequence
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import detail_rows, generate_html


class MagneticFrequencyTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'imu_frequency_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = 1_790_000_000_000_000

    def part(self, identity='EGO-D3B_TEST', configured=(500,500,500),
             steps=(2000,2000,2000), sensors=('accel','gyro','mag'), count=21,
             number=1, separate=False):
        root = self.root / identity
        part = root / f'part{number:04d}'
        part.mkdir(parents=True, exist_ok=True)
        meta = root / f'meta_{identity}.json'
        profile = {f'{sensor}_sample_rate_hz':rate for sensor,rate in zip(('accel','gyro','mag'),configured)}
        profile.update({f'{sensor}_enabled':True for sensor in sensors})
        if 'mag' not in sensors:
            profile.pop('mag_sample_rate_hz')
        meta.write_text(json.dumps({'streams':{'imu':profile}}),encoding='utf-8')
        camera = part / f'{identity}_camera_left_part{number:04d}_pts.csv'
        camera.write_text(f'timestamp_us\n{self.base+1000}\n{self.base+11000}\n',encoding='utf-8')
        files=[]
        for group in ([sensor] for sensor in sensors) if separate else [sensors]:
            suffix = '_' + group[0] if separate else ''
            path = part / f'{identity}_imu{suffix}_part{number:04d}.csv'
            with path.open('w',encoding='utf-8',newline='') as stream:
                writer=csv.writer(stream)
                writer.writerow(['timestamp_us','type'])
                for index in range(count):
                    for sensor in group:
                        step=steps[('accel','gyro','mag').index(sensor)]
                        writer.writerow([self.base+index*step,sensor])
            files.append(path)
        return dict(name=part.name,path=part,cameras={'left_rgb':[camera]},imu=files,extra={})

    def test_valid_triad_uses_magnetic_period(self):
        result=analyze_part(self.part(),{'adaptive_thresholds':True})
        self.assertEqual(500,result.imu_frequency_hz)
        self.assertEqual(3000,result.imu_drop.threshold_us)
        self.assertEqual(0,result.imu_drop.total_lost_frames)
        self.assertEqual(2000,result.imu_sync['left_rgb'].threshold_us)
        self.assertTrue(result.checks['imu_frequency'])
        self.assertTrue(result.checks['imu_sync_left_rgb'])
        self.assertEqual([500,500,500],[row['rounded_hz'] for row in result.imu_frequency_audit])

    def test_wrong_json_keeps_reference_and_reports_error(self):
        part=self.part(configured=(1000,1000,500))
        files=[*part['imu'],next(part['path'].parent.glob('meta_*.json'))]
        hashes={path:hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        result=analyze_part(part,{'adaptive_thresholds':True})
        self.assertEqual(500,result.imu_frequency_hz)
        self.assertFalse(result.imu_frequency_error)
        self.assertEqual('ERROR',result.business_status)
        self.assertFalse(result.checks['imu_frequency'])
        self.assertTrue(result.checks['imu_drop'])
        self.assertTrue(result.checks['imu_sync_left_rgb'])
        self.assertEqual(0,result.imu_drop.total_lost_frames)
        self.assertEqual(['ERROR','ERROR','PASS'],[row['status'] for row in result.imu_frequency_audit])
        self.assertEqual(hashes,{path:hashlib.sha256(path.read_bytes()).hexdigest() for path in files})

    def test_measured_sensor_rate_mismatch_reports_error(self):
        result=analyze_part(self.part(steps=(2000,1000,2000)),{'adaptive_thresholds':True})
        gyro=result.imu_frequency_audit[1]
        self.assertEqual(1000,gyro['rounded_hz'])
        self.assertIn('与mag基准',gyro['reason'])
        self.assertEqual('ERROR',result.business_status)
        self.assertEqual(500,result.imu_frequency_hz)

    def test_integer_hz_comparison_uses_average_coverage(self):
        part=self.part(count=100)
        path=part['imu'][0]
        with path.open(encoding='utf-8',newline='') as stream:
            rows=list(csv.reader(stream))
        for row in rows[-3:]:row[0]=str(int(row[0])+4)
        with path.open('w',encoding='utf-8',newline='') as stream:csv.writer(stream).writerows(rows)
        result=analyze_part(part)
        for row in result.imu_frequency_audit:
            self.assertLess(row['measured_hz'],500)
            self.assertEqual(500,row['rounded_hz'])
        self.assertTrue(result.checks['imu_frequency'])

    def test_half_hz_boundary_rounds_up_without_nominal_snapping(self):
        profile=dict(device='',reference_hz=500,sensor_rates_hz=dict.fromkeys(('accel','gyro','mag'),500),
                     configuration_source='synthetic metadata',configuration_errors=())
        sequences=[SensorSequence([i*2_000_000//1001 for i in range(1002)],sensor_type=sensor)
                   for sensor in ('accel','gyro','mag')]
        rows=audit_magnetic_frequency(profile,sequences)
        self.assertEqual([500.5]*3,[row['measured_hz'] for row in rows])
        self.assertEqual([501]*3,[row['rounded_hz'] for row in rows])
        self.assertEqual(['ERROR']*3,[row['status'] for row in rows])

    def test_missing_sensor_records_are_not_filled(self):
        part=self.part()
        path=part['imu'][0]
        lines=path.read_text(encoding='utf-8').splitlines()
        path.write_text('\n'.join(line for line in lines if not line.endswith(',gyro'))+'\n',encoding='utf-8')
        result=analyze_part(part)
        row=result.imu_frequency_audit[1]
        self.assertIsNone(row['measured_hz'])
        self.assertEqual(0,row['record_count'])
        self.assertEqual('ERROR',result.business_status)

    def test_single_record_per_sensor_is_unverified_error(self):
        result=analyze_part(self.part(count=1))
        self.assertEqual('ERROR',result.business_status)
        self.assertTrue(all(row['measured_hz'] is None for row in result.imu_frequency_audit))

    def test_invalid_magnetic_reference_never_falls_back(self):
        for rate in (None,0,-1,True,float('nan'),float('inf'),1e-320):
            with self.subTest(rate=rate):
                result=analyze_part(self.part(configured=(500,500,rate)),{'adaptive_thresholds':True})
                self.assertIsNone(result.imu_frequency_hz)
                self.assertTrue(result.imu_frequency_error)
                self.assertFalse(result.imu_sync)
                self.assertIsNone(result.imu_drop)
                self.assertEqual('ERROR',result.business_status)

    def test_missing_json_with_mag_data_never_uses_timestamp_baseline(self):
        part=self.part()
        next(part['path'].parent.glob('meta_*.json')).unlink()  # Generated fixture only.
        result=analyze_part(part,{'adaptive_thresholds':True})
        self.assertIsNone(result.imu_frequency_hz)
        self.assertTrue(result.imu_frequency_error)
        self.assertFalse(result.imu_sync)

    def test_separate_sensor_files_are_checked_together(self):
        result=analyze_part(self.part(separate=True),{'adaptive_thresholds':True})
        self.assertEqual(1,len(result.imu_frequency_profiles))
        self.assertEqual(3,len(result.imu_frequency_audit))
        self.assertTrue(result.checks['imu_frequency'])
        self.assertEqual([21]*3,[row['record_count'] for row in result.imu_frequency_audit])

    def test_duplicates_remain_in_actual_frequency_and_continuity(self):
        part=self.part()
        path=part['imu'][0]
        lines=path.read_text(encoding='utf-8').splitlines()
        lines[1:1]=lines[1:4]
        path.write_text('\n'.join(lines)+'\n',encoding='utf-8')
        result=analyze_part(part)
        self.assertEqual([22]*3,[row['record_count'] for row in result.imu_frequency_audit])
        self.assertEqual(3,result.imu_drop.duplicate_count)
        self.assertFalse(result.checks['imu_frequency'])

    def test_fixed_sync_input_stays_explicit_and_drop_uses_mag(self):
        result=analyze_part(self.part(),{'adaptive_thresholds':False,'imu_sync_ms':0.5})
        self.assertEqual(500,result.imu_sync['left_rgb'].threshold_us)
        self.assertEqual(3000,result.imu_drop.threshold_us)

    def test_context_recompute_keeps_magnetic_threshold_and_configuration_error(self):
        part=self.part(configured=(1000,1000,500))
        result=analyze_part(part,{'adaptive_thresholds':True})
        apply_imu_segment_context([part],[result],{'adaptive_thresholds':True})
        self.assertEqual(2000,result.imu_sync['left_rgb'].threshold_us)
        self.assertTrue(result.imu_frequency_validation_errors)
        self.assertEqual('ERROR',result.business_status)

    def test_multi_device_invalid_reference_does_not_borrow_or_hide_healthy_device(self):
        parts=[self.part(configured=(500,500,None)),self.part(identity='WristCam-R_TEST',
                 configured=(1000,1000,500),steps=(1000,1000,1000),sensors=('accel','gyro'))]
        session=dict(name='part0001',path=self.root,_multi_device=True,cameras={},camera_entries=[],imu=[],extra={})
        for part in parts:
            session['camera_entries'].extend(part['cameras'].items())
            session['imu'].extend(part['imu'])
        result=analyze_part(session,{'adaptive_thresholds':True})
        self.assertNotIn('left_rgb',result.imu_sync)
        self.assertIn('wrist_right',result.imu_sync)
        self.assertEqual(1000,result.imu_sync['wrist_right'].threshold_us)
        self.assertIn('WristCam-R',result.imu_drop_by_device)
        self.assertNotIn('EGO-D3B',result.imu_drop_by_device)
        apply_imu_segment_context([session],[result],{'adaptive_thresholds':True})
        self.assertNotIn('left_rgb',result.imu_sync)

    def test_report_has_separate_error_with_measurement_and_source(self):
        result=analyze_part(self.part(configured=(1000,1000,500)),{'adaptive_thresholds':True})
        columns=ReportColumns([result])
        index=columns.headers().index('IMU频率核对')
        self.assertIn('ERROR',columns.row_cells(result)[index])
        self.assertIn('PASS',columns.row_cells(result)[columns.headers().index('IMU丢帧')])
        title,headers,rows=detail_rows(columns.row_details(result)[index])
        self.assertIn('整数Hz',title)
        self.assertIn('mag_sample_rate_hz',rows[0][9])
        self.assertIn('CSV物理行2',rows[0][10])
        content=generate_html([result],self.root/'report.html',self.root).read_text(encoding='utf-8')
        self.assertIn('IMU频率核对',content)
        self.assertIn('实测=500.000000Hz',content)
        self.assertIn('500 Hz / 2.000 ms',content)
        self.assertEqual(len(columns.headers()),len(columns.row_cells(result)))
        self.assertEqual(len(columns.headers()),len(columns.row_details(result)))

    def test_mcap_typed_channels_validate_each_original_sensor(self):
        result = self.mcap_result(typed=True)
        self.assertEqual(500, result.imu_frequency_hz)
        self.assertEqual(63, len(result.imu))
        self.assertEqual([21] * 3, [row['record_count'] for row in result.imu_frequency_audit])
        self.assertTrue(result.checks['imu_frequency'])
        self.assertEqual(2000, result.imu_sync['left_rgb'].threshold_us)
        self.assertEqual(3000, result.imu_drop.threshold_us)
        for row in result.imu_frequency_audit:
            self.assertIn('#channel=', row['sources'][0]['source'])
            self.assertIsNone(row['sources'][0]['first_csv_line'])

    def test_mcap_combined_channel_is_measured_once_and_labelled(self):
        result = self.mcap_result(typed=False)
        self.assertEqual(500, result.imu_frequency_hz)
        self.assertEqual(21, len(result.imu))
        self.assertNotEqual('ERROR', result.business_status)
        self.assertTrue(result.checks['imu_frequency'])
        self.assertTrue(all(row['combined'] for row in result.imu_frequency_audit))
        self.assertTrue(all(len(row['sources']) == 1 for row in result.imu_frequency_audit))
        self.assertTrue(all(row['measured_hz'] is not None
                            for row in result.imu_frequency_audit))
        self.assertTrue(all('合并IMU消息节拍' in row['reason']
                            for row in result.imu_frequency_audit))

    def mcap_result(self, *, typed):
        from mcap.writer import Writer
        from tests.integration.test_merge_contracts import _strict_camera_message, _strict_imu_message
        part = self.part()
        path = part['path'] / 'EGO-D3B_TEST_part0001.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream)
            writer.start()
            video_schema = writer.register_schema('foxglove.CompressedVideo', 'protobuf', b'')
            imu_schema = writer.register_schema('sensors.imu', 'protobuf', b'')
            camera = writer.register_channel('/camera/left', 'protobuf', video_schema)
            topics = ('/imu/accel', '/imu/gyro', '/imu/mag') if typed else ('/imu',)
            channels = [writer.register_channel(topic, 'protobuf', imu_schema) for topic in topics]
            for index in range(21):
                timestamp = self.base + index * 2000
                for channel in channels:
                    writer.add_message(channel, timestamp * 1000, _strict_imu_message(timestamp), timestamp * 1000)
                if index in (0, 5):
                    timestamp += 1000
                    writer.add_message(camera, timestamp * 1000,
                                       _strict_camera_message('/camera/left', timestamp), timestamp * 1000)
            writer.finish()
        return analyze_part(dict(name='part0001', path=part['path'], mcap=path),
                            {'adaptive_thresholds': True})


if __name__=='__main__':
    unittest.main()
