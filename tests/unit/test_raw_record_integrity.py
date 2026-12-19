"""Synthetic regression cases; these are not dataset measurements."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ego_checker.app.analyzer import analyze_part
from ego_checker.data.csv_readers import read_imu_timestamps
from ego_checker.analysis.timing import check_imu_drop_sources
from ego_checker.data.mcap import (ImuTimeline, TIMESTAMP_BASIS_FIELD1,
                                   extract_mcap_sensor_timestamps)


def _imu_timeline(values):
    timeline = ImuTimeline()
    timeline.extend(values)
    timeline.timestamp_bases.add(TIMESTAMP_BASIS_FIELD1)
    return timeline


class RawRecordIntegrityTests(unittest.TestCase):
    def test_mcap_export_failure_is_reported(self):
        from ego_checker.app.analyzer import _save_mcap_timeline
        from ego_checker.domain.models import PartResult
        result = PartResult(name='record', path=Path('.'))
        with patch('ego_checker.app.analyzer.save_mcap_stream_timestamp_csv',
                   side_effect=PermissionError('injected write failure')):
            _save_mcap_timeline(result, Path('record.mcap'), 'depth', [100, 200])
        self.assertIn('record.mcap/depth', result.error)
        self.assertIn('injected write failure', result.error)

    def test_mcap_analysis_exports_original_timestamps_beside_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'record.mcap'
            source.write_bytes(b'external decoder fixture')
            with patch('ego_checker.media.video.extract_mcap_sensor_timestamps',
                       return_value=({'left_rgb': [1000000, 1016667]},
                                     _imu_timeline([1000000, 1000000, 1001000]), [])), \
                 patch('ego_checker.app.analyzer._load_audio'), \
                 patch('ego_checker.app.analyzer._load_video_durations'):
                result = analyze_part({'name': 'record', 'path': root, 'mcap': source})
            self.assertEqual(result.imu, [1000000, 1000000, 1001000])
            self.assertEqual(source.read_bytes(), b'external decoder fixture')
            self.assertEqual((root/'record_imu_field1.csv').read_text('utf-8').splitlines(),
                             ['frame_index,timestamp_us','1,1000000','2,1000000','3,1001000'])
            self.assertFalse((root/'record_imu_sei.csv').exists())
            self.assertEqual((root/'record_camera_left_field1.csv').read_text('utf-8').splitlines(),
                             ['frame_index,timestamp_us','1,1000000','2,1016667'])
            self.assertFalse((root/'record_camera_left_sei.csv').exists())

    def test_csv_types_keep_physical_rows_and_arrival_order(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'imu.csv'
            path.write_text('timestamp_us,type\n1000,accel\n900,gyro\n2000,accel\n1900,gyro\n', encoding='utf-8')
            values, rows, error = read_imu_timestamps(path)
            self.assertEqual(error, '')
            self.assertEqual(values, [1000, 900, 2000, 1900])
            self.assertEqual(rows, [0, 1, 2, 3])
            self.assertEqual(values.source_sequences, [[1000, 2000], [900, 1900]])
            self.assertEqual(values.source_sequences[1].source_rows, [1, 3])

    def test_identical_sensor_sequences_are_both_counted(self):
        source = list(range(1000000, 1100000, 1000)) + [1101000]
        result = check_imu_drop_sources([source, source], frequency_hz=1000)
        self.assertEqual(result.total_frames, 202)
        self.assertEqual(result.total_lost_frames, 2)

    def test_drop_multiplier_is_applied(self):
        source = list(range(1000000, 1100000, 1000)) + [1101000]
        result = check_imu_drop_sources([source], multiplier=3.0, frequency_hz=1000)
        self.assertEqual(result.total_gaps, 0)

    def test_mcap_retry_reports_all_failed_attempts(self):
        with patch('ego_checker.data.mcap._extract_mcap_sensor_timestamps_once',
                   side_effect=OSError('injected read error')) as decoder:
            with self.assertRaisesRegex(OSError, '3'):
                extract_mcap_sensor_timestamps(Path('input.mcap'))
            self.assertEqual(decoder.call_count, 3)

    def test_mcap_retry_returns_only_complete_attempt(self):
        complete = ({'left_rgb': [10, 20]}, [10, 10, 20], [])
        with patch('ego_checker.data.mcap._extract_mcap_sensor_timestamps_once',
                   side_effect=[OSError('interrupted'), complete]) as decoder:
            self.assertEqual(extract_mcap_sensor_timestamps(Path('input.mcap')), complete)
            self.assertEqual(decoder.call_count, 2)

    def test_mcap_summary_count_mismatch_rejects_partial_stream(self):
        from ego_checker.data.mcap import _extract_mcap_sensor_timestamps_once

        schema = SimpleNamespace(name="Other")
        channel = SimpleNamespace(id=7, topic="/other", message_encoding="protobuf")
        message = SimpleNamespace(data=b"", log_time=1_000)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "partial.mcap"
            # Valid envelope; the injected reader below still drops one declared message.
            from mcap.writer import Writer
            with source.open('wb') as stream:
                writer = Writer(stream)
                writer.start()
                writer.finish()
            with patch("ego_checker.data.mcap._mcap_summary_contract",
                       return_value=(False, False, {7: 2}, 2)), \
                    patch("ego_checker.data.mcap.iter_mcap_messages_file_order",
                          return_value=iter([(schema, channel, message)])):
                with self.assertRaisesRegex(OSError, "声明2/读取1"):
                    _extract_mcap_sensor_timestamps_once(source)

    def test_sensor_gap_has_physical_csv_rows(self):
        from ego_checker.data.csv_readers import SensorSequence
        source = SensorSequence(list(range(1000000,1100000,1000))+[1101000],
                                source='imu.csv',sensor_type='gyro',
                                source_rows=range(1,203,2))
        result = check_imu_drop_sources([source], frequency_hz=1000)
        self.assertEqual(result.abnormal[0].row_index, 199)
        self.assertEqual(result.abnormal[0].b_row_index, 201)
        self.assertIn('imu.csv/gyro', result.abnormal[0].detail)

    def test_dropped_status_is_retained_but_negative_presentation_is_filtered(self):
        from ego_checker.data.csv_readers import read_csv_timestamps
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'camera_left.csv'
            path.write_text('timestamp_us,presentation_time_us,status\n'
                            '1792034855000000,0,ok\n'
                            '1792034855016667,16667,dropped\n'
                            '1792034855033334,33334,ok\n'
                            '1792034855050001,-1,dropped\n',encoding='utf-8')
            ts,rows,error=read_csv_timestamps(path,drop_negative_col='presentation_time_us')
            self.assertEqual(error,'')
            self.assertEqual(ts,[1792034855000000,1792034855016667,1792034855033334])
            self.assertEqual(rows,[0,1,2])

    def test_wrist_device_side_precedes_single_camera_channel_name(self):
        from ego_checker.data.discovery import _role_from_name
        self.assertEqual(_role_from_name('WristCam-R_SERIAL_camera_left_pts.csv'), 'wrist_right')

    def test_partial_camera_input_cannot_be_used_for_sync(self):
        from ego_checker.app.analyzer import _run_checks
        from ego_checker.domain.models import PartResult, CameraData
        result=PartResult(name='test',path=Path('.'),imu=[1000,2000])
        result.cameras['left_rgb']=CameraData(role='left_rgb',label='left',file=Path('camera.csv'),
                                             timestamps=[1000],rows=[0],error='injected read failure')
        _run_checks(result,{})
        self.assertTrue(result.error)
        self.assertFalse(result.imu_sync)
