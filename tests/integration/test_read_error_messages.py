"""Specific read errors must reach reports without guessing missing data."""
from pathlib import Path
import sys
import tempfile
import unittest
import wave

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
from mcap.writer import Writer
from ego_checker.app.analyzer import _load_video_durations
from ego_checker.app.audio import analyze_csv, duration_summary
from ego_checker.data.csv_readers import read_imu_timestamps
from ego_checker.data.mcap import extract_depth_timestamps, extract_mcap_sensor_timestamps
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.columns import _video_duration_summary
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message


class ReadErrorMessagesTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / 'build' / 'read_error_tests'
        folder.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def audio_csv(self, tail, wav=False):
        path = self.root / 'audio_pts.csv'
        path.write_text('timestamp_us\n1793778945401747\n1793778945421799\n' + tail,
                        encoding='utf-8')
        if wav:
            with wave.open(str(self.root / 'audio.wav'), 'wb') as stream:
                stream.setparams((1, 2, 48000, 0, 'NONE', ''))
                stream.writeframes(bytes(5760))
        return path

    def test_audio_short_unterminated_prefix_and_missing_wav_are_both_visible(self):
        evidence = analyze_csv(self.audio_csv('179377894'))
        text = duration_summary([evidence])
        for expected in ('音频末尾不完整时间戳', '疑似', '第4行', '179377894', '音频文件缺失', '时长未验证'):
            self.assertIn(expected, text)
        self.assertEqual(evidence.timestamps[-1], 179377894)

    def test_complete_timestamp_without_newline_is_accepted(self):
        evidence = analyze_csv(self.audio_csv('1793778945441748', wav=True))
        self.assertNotIn('不完整时间戳', duration_summary([evidence]))
        self.assertEqual((evidence.integrity, evidence.continuity), ('PASS', 'PASS'))
        self.assertEqual(evidence.minimum_duration_status, 'N/A')
        self.assertEqual(evidence.status, 'PASS')

    def test_clock_reset_is_not_claimed_as_truncation(self):
        for tail in ('5320959', '179377894\n', '179377894\n   '):
            with self.subTest(tail=tail):
                evidence = analyze_csv(self.audio_csv(tail))
                self.assertNotIn('不完整时间戳', duration_summary([evidence]))
                self.assertIn('音频文件缺失', duration_summary([evidence]))

    def test_existing_wav_duration_is_retained_despite_bad_csv_tail(self):
        evidence = analyze_csv(self.audio_csv('179377894', wav=True))
        self.assertEqual(evidence.sample_frames, 2880)
        self.assertIn('音频末尾不完整时间戳', duration_summary([evidence]))
        self.assertNotIn('时长未验证', duration_summary([evidence]))

    def test_imu_reports_real_line_and_expected_actual_columns(self):
        path = self.root / 'imu.csv'
        for tail, expected in (('2,0', '列数据不完整'), ('2,0,0,0,gyro,extra', '列数超出表头')):
            path.write_text('timestamp_us,x,y,z,type\n1,0,0,0,gyro\n' + tail, encoding='utf-8')
            ts, rows, error = read_imu_timestamps(path)
            self.assertEqual((ts, rows), ([], []))
            self.assertIn('第3行' + expected, error)
            self.assertIn('应有5列', error)

    def test_unfinished_mcap_reason_reaches_video_duration(self):
        path = self.root / 'depth.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            channel = writer.register_channel('/camera/depth', 'protobuf', schema)
            writer.add_message(channel, 0, raw_image_message(1793778945401747), 0)
            writer.finish()
        path.write_bytes(path.read_bytes()[:-40])
        ts, rows, error = extract_depth_timestamps(path)
        self.assertEqual((ts, rows), ([], []))
        self.assertIn('MCAP未完整收尾', error)
        with self.assertRaisesRegex(OSError, 'MCAP未完整收尾'):
            extract_mcap_sensor_timestamps(path)
        result = PartResult('part', self.root, cameras={
            'depth': CameraData('depth', '深度', path, error=error)})
        _load_video_durations(result)
        text = _video_duration_summary(result)
        self.assertIn('数据读取异常', text)
        self.assertIn('MCAP未完整收尾', text)
        self.assertNotIn('时间戳不足', text)

    def test_empty_camera_and_protocol_error_are_not_called_unfinished_mcap(self):
        for error, expected in (('', '时间戳不足'), ('字段7身份不符', '字段7身份不符')):
            result = PartResult('part', self.root, cameras={
                'depth': CameraData('depth', '深度', self.root / 'depth.mcap', error=error)})
            _load_video_durations(result)
            text = _video_duration_summary(result)
            self.assertIn(expected, text)
            self.assertNotIn('未完整收尾', text)


if __name__ == '__main__':
    unittest.main()
