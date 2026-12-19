"""整次录制音频包裹与录制起止偏差契约。"""
import csv
import json
from datetime import datetime
from pathlib import Path
import re
import sys
import tempfile
import unittest
import wave

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.audio import check_video_coverage
from ego_checker.app.analyzer import apply_recording_window_checks, release_part_data
from ego_checker.domain.audio import AudioEvidence
from ego_checker.domain.models import CameraData, PartResult, RecordingCoverCheck
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.media_checks import iter_media_check_section


def audio_evidence(device='', timestamps=(), status='PASS'):
    evidence = AudioEvidence('audio_pts.csv', device=device, status=status)
    evidence.timestamps = list(timestamps)
    evidence.integrity = status
    return evidence


def camera(role, label, first, last):
    return CameraData(role=role, label=label, file=Path(f'{role}.csv'),
                      timestamps=[first, last], rows=[0, 1], n_rows=2)


def _write_recording(root: Path, audio_start_offset_us=0,
                     audio_end_offset_us=0):
    """生成最小 CSV/WAV 录制，返回 (视频起点, 视频尾帧, 音频首尾)."""
    from ego_checker.app.analyzer import run_analysis
    base = 1_792_000_000_000_000
    video = [base + i * 33_333 for i in range(60)]
    audio_start = video[0] + audio_start_offset_us
    audio_end = video[-1] + audio_end_offset_us
    packet_size = 48  # 24 mono s16 帧 = 0.5ms，便于验证 1ms 余量边界

    def write_csv(name, rows, header):
        with (root / name).open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)

    write_csv('EGO_camera_left_part0001_pts.csv', [(t,) for t in video],
              ['timestamp_us'])
    write_csv('EGO_imu_part0001.csv',
              [(base + i * 1_000,) for i in range(500)], ['timestamp_us'])
    count = 100
    audio = [audio_start + (audio_end - audio_start) * i // (count - 1)
             for i in range(count)]
    write_csv('EGO_audio_part0001_pts.csv',
              [(t, packet_size) for t in audio], ['timestamp_us', 'size_bytes'])
    with wave.open(str(root / 'EGO_audio_part0001.wav'), 'wb') as stream:
        stream.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
        stream.writeframes(bytes(packet_size * count))
    results, error = run_analysis(root, {'input_mode': 'single'})
    return results, error, video[0], video[-1], audio[0], audio[-1]


class AudioVideoCoverageTests(unittest.TestCase):
    def test_recording_window_keeps_camera_extrema_after_release(self):
        result = PartResult('part0001', Path('recording/part0001'))
        result.cameras['left_rgb'] = camera('left_rgb', '左目', 4000, 6000)
        result.cameras['left_rgb'].timestamps = [4000, 1000, 9000, 6000]
        result.audio_evidence = [audio_evidence(timestamps=(1000, 9000))]

        apply_recording_window_checks([result], [{'path': result.path}])
        expected = result.recording_cover_checks
        self.assertEqual('PASS', expected[0].status)
        release_part_data(result)
        apply_recording_window_checks([result], [{'path': result.path}])

        self.assertEqual(expected, result.recording_cover_checks)
        self.assertEqual(4000, result.cameras['left_rgb'].retained_first)
        self.assertEqual(6000, result.cameras['left_rgb'].retained_last)

    def test_margin_lower_bound_is_minus_1ms(self):
        cases = (
            ((0, 2000), 'PASS', 1000, 0),
            ((999, 2000), 'PASS', 1, 0),
            ((1000, 2000), 'PASS', 0, 0),
            ((1999, 2000), 'PASS', -999, 0),
            ((2000, 2000), 'PASS', -1000, 0),
            ((2001, 2001), 'FAIL', -1001, 1),
            ((1000, 3000), 'PASS', 0, 1000),
            ((1000, 1000), 'PASS', 0, -1000),
            ((999, 999), 'FAIL', 1, -1001),
            ((0, 5000), 'PASS', 1000, 3000),
        )
        for timestamps, expected, start, end in cases:
            with self.subTest(timestamps=timestamps):
                evidence = audio_evidence(timestamps=timestamps)
                check_video_coverage(evidence, 1000, 2000, video_label='左目')
                self.assertEqual(expected, evidence.video_cover_status)
                self.assertEqual(start, evidence.video_cover_start_margin_us)
                self.assertEqual(end, evidence.video_cover_end_margin_us)

    def test_audio_end_includes_last_packet_pcm_duration(self):
        evidence = audio_evidence(timestamps=(0, 1000))
        evidence.sizes = [1920, 1920]       # 960 mono s16 帧 = 20 ms
        evidence.rate = 48000
        evidence.channels = 1
        evidence.bits = 16
        check_video_coverage(evidence, 0, 20500)
        self.assertEqual('PASS', evidence.video_cover_status)
        self.assertEqual(21000, evidence.video_cover_end_us)
        self.assertEqual(500, evidence.video_cover_end_margin_us)

        bare = audio_evidence(timestamps=(0, 1000))
        check_video_coverage(bare, 0, 20500)
        self.assertEqual('FAIL', bare.video_cover_status)
        self.assertEqual(-19500, bare.video_cover_end_margin_us)

    def test_retained_edges_used_after_timestamps_released(self):
        evidence = audio_evidence()
        evidence.retained_first_timestamp = 1000
        evidence.retained_last_timestamp = 2000
        check_video_coverage(evidence, 1000, 2000)
        self.assertEqual('PASS', evidence.video_cover_status)

    def test_unavailable_audio_or_video_is_unverified(self):
        evidence = audio_evidence()
        check_video_coverage(evidence, 1000, 2000)
        self.assertEqual('UNVERIFIED', evidence.video_cover_status)
        evidence = audio_evidence(timestamps=(1000, 2000))
        check_video_coverage(evidence, None, None)
        self.assertEqual('UNVERIFIED', evidence.video_cover_status)

    def test_whole_recording_cover_uses_first_and_last_part_only(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'build') as temp:
            root = Path(temp)
            for name in ('part0001', 'part0002', 'part0003'):
                (root / name).mkdir()
            first = CameraData(role='left_rgb', label='左目', file=Path('a.csv'),
                               timestamps=[1000, 2000], rows=[0, 1], n_rows=2)
            middle = CameraData(role='left_rgb', label='左目', file=Path('b.csv'),
                                timestamps=[10, 9000], rows=[0, 1], n_rows=2)
            last = CameraData(role='left_rgb', label='左目', file=Path('c.csv'),
                              timestamps=[3000, 4000], rows=[0, 1], n_rows=2)
            results = [
                PartResult(name='part0001', path=root / 'part0001', cameras={
                    'left_rgb': first}, audio_evidence=[
                    audio_evidence('', (900, 2000))]),
                # 中间分片的时间戳明显超出首尾分片，不能参与包裹端点。
                PartResult(name='part0002', path=root / 'part0002', cameras={
                    'left_rgb': middle}, audio_evidence=[
                    audio_evidence('', (0, 7000))]),
                PartResult(name='part0003', path=root / 'part0003', cameras={
                    'left_rgb': last}, audio_evidence=[
                    audio_evidence('', (3100, 4000))]),
            ]
            parts = [
                {'path': root / 'part0001', 'session_info': {},
                 'recording_identity': {'meta': str(root / 'meta_x.json')}},
                {'path': root / 'part0002', 'session_info': {},
                 'recording_identity': {'meta': str(root / 'meta_x.json')}},
                {'path': root / 'part0003', 'session_info': {},
                 'recording_identity': {'meta': str(root / 'meta_x.json')}},
            ]
            apply_recording_window_checks(results, parts)
            checks = results[0].recording_cover_checks
            self.assertEqual(1, len(checks))
            self.assertFalse(results[1].recording_cover_checks)
            self.assertFalse(results[2].recording_cover_checks)
            check = checks[0]
            self.assertEqual('PASS', check.status)
            self.assertIn('起点余量 +100 µs', check.actual)
            self.assertIn('终点余量 +0 µs', check.actual)
            self.assertIn('音频范围 900..4000 µs', check.actual)
            self.assertIn('视频范围 1000..4000 µs', check.actual)

    def test_media_section_audio_object_is_whole_recording(self):
        result = PartResult(name='part0001', path=Path('.'))
        result.recording_cover_checks = [RecordingCoverCheck(
            device='', label='2026-11-26 10:25:06',
            audio_sources='EC130_audio_part0001_pts.csv',
            video_label='左目',
            expected='起点余量、终点余量均 ≥-1000 µs',
            actual='起点余量 +130425 µs；终点余量 +173856 µs',
            status='PASS',
            reason='视频范围[1,2]µs，音频范围[1,2]µs，要求两个余量均≥-1000µs',
            source='meta_EC130.json')]
        html = ''.join(iter_media_check_section([result]))
        row = re.search(r'<tr><td>音频包裹</td>.*?</tr>', html, re.S).group(0)
        self.assertIn('<td>整次录制</td>', row)
        self.assertNotIn('<td>EC130_audio_part0001_pts.csv</td>', row)
        self.assertIn('音频段：EC130_audio_part0001_pts.csv', row)

    def test_multi_device_cover_isolated_per_device(self):
        root = Path(tempfile.mkdtemp(dir=ROOT / 'build'))
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        result = PartResult(name='part0001', path=root, multi_device=True)
        result.cameras = {
            'left_rgb': camera('left_rgb', '左目', 1000, 2000),
            'wrist_left': camera('wrist_left', '左腕带', 5000, 9000),
        }
        result.camera_device_by_role = {
            'left_rgb': 'EGO', 'wrist_left': 'WristCam-L'}
        ego = audio_evidence('EGO', (999, 2000))
        wrist = audio_evidence('WristCam-L', (4000, 7999))
        result.audio_evidence = [ego, wrist]
        apply_recording_window_checks([result], [{'path': root, 'session_info': {}}])
        checks = {check.device: check for check in result.recording_cover_checks}
        self.assertEqual({'EGO', 'WristCam-L'}, set(checks))
        self.assertEqual('PASS', checks['EGO'].status)
        self.assertEqual('FAIL', checks['WristCam-L'].status)
        self.assertIn('起点余量 +1 µs', checks['EGO'].actual)
        self.assertIn('起点余量 +1000 µs', checks['WristCam-L'].actual)
        self.assertIn('终点余量 -1001 µs', checks['WristCam-L'].actual)

    def test_cover_failure_is_recording_level_not_detail_column(self):
        root = Path(tempfile.mkdtemp(dir=ROOT / 'build'))
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        result = PartResult(name='part0001', path=root)
        result.checks = {'frame_count': True}
        result.cameras = {'left_rgb': camera('left_rgb', '左目', 1000, 2000)}
        result.audio_evidence = [audio_evidence('', (999, 999))]
        apply_recording_window_checks([result], [{'path': root, 'session_info': {}}])
        self.assertEqual('PASS', result.business_status)
        self.assertEqual('FAIL', result.recording_cover_checks[0].status)
        columns = ReportColumns([result])
        self.assertNotIn('音频包裹视频', columns.headers())
        self.assertEqual(len(columns.headers()), len(columns.row_cells(result)))
        self.assertEqual(len(columns.headers()), len(columns.row_details(result)))
        html = ''.join(iter_media_check_section([result]))
        self.assertIn('音频包裹', html)
        self.assertIn('FAIL', html)

    def test_pipeline_reports_cover_after_streamed_release(self):
        scratch = ROOT / 'build' / 'audio_video_cover_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        # 末包 48B 单声道 s16 = 24 帧 = 0.5ms，终点判定计入该包时长。
        for start_offset, end_offset, expected in (
                (-500, -500, 'PASS'), (500, -500, 'PASS'),
                (1_000, 0, 'PASS'), (1_001, 0, 'FAIL'),
                (0, -1_500, 'PASS'), (0, -1_501, 'FAIL')):
            with self.subTest(expected=expected, start=start_offset, end=end_offset):
                with tempfile.TemporaryDirectory(dir=scratch) as temp:
                    root = Path(temp)
                    results, error, _v0, _v1, audio_first, audio_last = \
                        _write_recording(root, start_offset, end_offset)
                    self.assertFalse(error)
                    self.assertEqual(1, len(results))
                    evidence = results[0].audio_evidence[0]
                    # 流式分析已释放逐包列表，首尾时间戳与末端仍保留。
                    self.assertEqual([], evidence.timestamps)
                    self.assertEqual(audio_first,
                                     evidence.retained_first_timestamp)
                    self.assertEqual(audio_last,
                                     evidence.retained_last_timestamp)
                    self.assertEqual(audio_last + 500,
                                     evidence.retained_audio_end_us)
                    checks = results[0].recording_cover_checks
                    self.assertEqual(1, len(checks))
                    self.assertEqual(expected, checks[0].status)
                    columns = ReportColumns(results)
                    self.assertNotIn('音频包裹视频', columns.headers())
                    html = ''.join(iter_media_check_section(results))
                    self.assertIn(expected, html)
                    self.assertIn('音频包裹', html)

    def test_recording_edges_compare_meta_with_csv_first_and_last(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'build') as temp:
            root = Path(temp)
            start_us = 1_792_000_000_000_000
            end_us = start_us + 1_000_000
            part = root / 'part0001'
            part.mkdir()
            (part / 'EC130_camera_left_part0001_pts.csv').write_text(
                'timestamp_us\n'
                f'{start_us + 20_000}\n'
                f'{end_us - 30_000}\n', encoding='utf-8')
            start_text = datetime.fromtimestamp(start_us / 1e6).strftime(
                '%Y-%m-%dT%H:%M:%S.%f')
            end_text = datetime.fromtimestamp(end_us / 1e6).strftime(
                '%Y-%m-%dT%H:%M:%S.%f')
            (root / 'meta_EC130_20261126_120000.json').write_text(json.dumps({
                'device': {'name': 'EC130', 'serial_number': 'SN1'},
                'recording': {'start_time': start_text, 'end_time': end_text,
                              'status': 'completed'},
                'streams': {
                    'color_left': {
                        'enabled': True, 'format': 'H265', 'fps': 30,
                        'width': 1920, 'height': 1200,
                        'segments': [{
                            'index': 1,
                            'file': 'part0001/EC130_camera_left_part0001.mp4',
                            'start_timestamp_us': '0', 'end_timestamp_us': '0',
                        }],
                    },
                },
            }), encoding='utf-8')
            from ego_checker.app.analyzer import run_analysis
            results, error = run_analysis(root, {'input_mode': 'single'})
            self.assertFalse(error)
            rows = results[0].recording_edge_checks
            by_check = {row.check: row for row in rows}
            self.assertEqual('PASS', by_check['start'].status)
            self.assertIn('差+20000µs', by_check['start'].actual)
            self.assertEqual('PASS', by_check['end'].status)
            self.assertIn('差-30000µs', by_check['end'].actual)


if __name__ == '__main__':
    unittest.main()
