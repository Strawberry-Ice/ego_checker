"""相机视频文件参数与独立校验模块契约。"""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.data.video_validation import (
    RecordingEdgeCheck, VideoFileCheck, validate_device_media)
from ego_checker.data.meta_integrity import META_BASELINES
from ego_checker.domain.models import PartResult, RecordingCoverCheck
from ego_checker.media.video import mp4_video_info
from ego_checker.reporting.media_checks import iter_media_check_section
from tests.unit.test_meta_integrity import build_device, video_edges


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I4s', len(payload) + 8, kind) + payload


def _visual_entry(fourcc: bytes, width: int, height: int) -> bytes:
    body = b'\x00' * 6
    body += struct.pack('>H', 1)
    body += struct.pack('>HH', 0, 0)
    body += b'\x00' * 12
    body += struct.pack('>HH', width, height)
    body += struct.pack('>II', 0x00480000, 0x00480000)
    body += struct.pack('>I', 0)
    body += struct.pack('>H', 1)
    body += b'\x00' * 32
    body += struct.pack('>H', 24)
    body += struct.pack('>H', 0xFFFF)
    return struct.pack('>I4s', len(body) + 8, fourcc) + body


def mp4_bytes(fourcc=b'avc1', width=1600, height=1200,
              timescale=30000, sample_delta=1000, samples=10,
              stsz_sizes=None, stsz_constant=None) -> bytes:
    entry = _visual_entry(fourcc, width, height)
    stsd = _box(b'stsd', struct.pack('>II', 0, 1) + entry)
    stts = _box(b'stts', struct.pack('>II', 0, 1)
                + struct.pack('>II', samples, sample_delta))
    track_boxes = stsd + stts
    if stsz_sizes is not None:
        track_boxes += _box(b'stsz', struct.pack('>III', 0, 0, len(stsz_sizes))
                            + b''.join(struct.pack('>I', size)
                                       for size in stsz_sizes))
    elif stsz_constant is not None:
        track_boxes += _box(b'stsz', struct.pack('>III', 0, stsz_constant,
                                                 samples))
    stbl = _box(b'stbl', track_boxes)
    minf = _box(b'minf', stbl)
    mdhd = _box(b'mdhd', struct.pack('>IIIII', 0, 0, 0, timescale, 0)
                + b'\x00\x00\x00\x00')
    hdlr = _box(b'hdlr', struct.pack('>II', 0, 0) + b'vide'
                + b'\x00' * 12 + b'Video\x00')
    mdia = _box(b'mdia', mdhd + hdlr + minf)
    trak = _box(b'trak', mdia)
    moov = _box(b'moov', trak)
    ftyp = _box(b'ftyp', b'isom' + struct.pack('>I', 0) + b'isom')
    return ftyp + moov


def _replace_videos(meta_path: Path, payload: bytes) -> None:
    for mp4 in meta_path.parent.glob('part0001/*.mp4'):
        mp4.write_bytes(payload)


def _rewrite_meta(meta_path: Path, mutate) -> None:
    data = json.loads(meta_path.read_text(encoding='utf-8'))
    mutate(data)
    meta_path.write_text(json.dumps(data), encoding='utf-8')


def set_video_bitrate(field, value):
    """给所有视频流写入同一条 meta 码率声明。"""
    def mutate(data):
        for profile in data['streams'].values():
            if isinstance(profile, dict) and profile.get('format'):
                profile[field] = value
    return mutate


class Mp4VideoInfoTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'video_validation_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_reads_codec_resolution_without_frame_rate_check(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(mp4_bytes(b'avc1', 1600, 1200))
        info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        self.assertEqual('avc1', info.codec)
        self.assertEqual((1600, 1200), (info.width, info.height))

    def test_parser_stops_scanning_after_moov(self):
        path = self.root / 'camera.mp4'
        trailing = b''.join(_box(b'free', b'x' * 8) for _ in range(100))
        path.write_bytes(mp4_bytes() + trailing)
        scanned = []
        from ego_checker.media import video
        original = video._mp4_boxes

        def counted(stream, start, end):
            for item in original(stream, start, end):
                if start == 0:
                    scanned.append(item[0])
                yield item

        with patch('ego_checker.media.video._mp4_boxes', side_effect=counted):
            info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        self.assertEqual([b'ftyp', b'moov'], scanned)

    def test_reads_video_track_bitrate_from_sample_table(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(mp4_bytes(stsz_sizes=[100_000] * 10))
        info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        # 10 个样本 × 100000 B × 8 bit / (10 × 1000 / 30000 s) = 24 Mbps
        self.assertAlmostEqual(24_000_000.0, info.bitrate, places=3)

    def test_reads_constant_sample_size_bitrate(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(mp4_bytes(stsz_constant=50_000))
        info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        self.assertAlmostEqual(12_000_000.0, info.bitrate, places=3)

    def test_without_sample_table_bitrate_stays_unavailable(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(mp4_bytes())
        info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        self.assertIsNone(info.bitrate)

    def test_sample_count_mismatch_disables_bitrate(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(mp4_bytes(samples=10, stsz_sizes=[100_000] * 9))
        info = mp4_video_info(path)
        self.assertTrue(info.valid, info.error)
        self.assertIsNone(info.bitrate)

    def test_invalid_container_is_reported(self):
        path = self.root / 'camera.mp4'
        path.write_bytes(b'\x00')
        info = mp4_video_info(path)
        self.assertFalse(info.valid)
        self.assertIn('为空或过短', info.error)


class DeviceVideoValidationTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'video_validation_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_matching_meta_and_video_passes(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        video, edges = validate_device_media(meta.parent)
        self.assertEqual(2, len(video))
        self.assertTrue(all(check.status == 'PASS' for check in video),
                        [(c.stream, c.status, c.detail) for c in video])
        self.assertTrue(all(check.check == 'clock' and check.status == 'WARN'
                            for check in edges))

    def test_recording_edges_include_pass_rows(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        _rewrite_meta(meta, video_edges())
        video, edges = validate_device_media(meta.parent)
        self.assertTrue(any(check.status == 'PASS' and check.check == 'start'
                            for check in edges))
        self.assertTrue(any(check.status == 'PASS' and check.check == 'end'
                            for check in edges))

    def test_only_metas_filters_unrelated_recording(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        video, edges = validate_device_media(meta.parent, only_metas=[meta])
        self.assertTrue(video)
        self.assertTrue(edges)
        other = self.root / 'other.json'
        other.write_text('{}', encoding='utf-8')
        video, edges = validate_device_media(meta.parent, only_metas=[other])
        self.assertEqual([], video)
        self.assertEqual([], edges)

    def test_resolution_mismatch_is_error(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        _rewrite_meta(meta, lambda data: [
            profile.update(width=1280)
            for profile in data['streams'].values()
            if isinstance(profile, dict) and 'width' in profile])
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'ERROR' for check in video))
        self.assertTrue(all('分辨率 1280x1200→1600x1200' in check.detail
                            for check in video))

    def test_file_progress_reports_first_twentieth_and_final(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        payload = mp4_bytes()
        _replace_videos(meta, payload)

        def mutate(data):
            for stream in META_BASELINES['EGO']['video']:
                profile = data['streams'][stream]
                first = profile['segments'][0]
                segments = []
                for index in range(1, 12):
                    name = f'progress_{stream}_{index}.mp4'
                    (meta.parent / 'part0001' / name).write_bytes(payload)
                    segments.append(dict(first, index=index,
                                         file=f'part0001/{name}'))
                profile['segments'] = segments
        _rewrite_meta(meta, mutate)
        calls = []
        validate_device_media(
            meta.parent, on_file=lambda done, rel: calls.append((done, rel)))
        self.assertEqual([1, 20, 22], [done for done, _ in calls])
        self.assertTrue(Path(calls[0][1]).name.endswith('_1.mp4'))
        self.assertEqual('', calls[-1][1])

    def test_codec_mismatch_is_error(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(b'hvc1'))
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'ERROR' for check in video))
        self.assertTrue(all('编码格式 H264→hvc1' in check.detail
                            for check in video))

    def test_codec_alias_variants_pass(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(b'avc1'))
        _rewrite_meta(meta, lambda data: [
            profile.update(format='H.264/AVC')
            for profile in data['streams'].values()
            if isinstance(profile, dict) and profile.get('format')])
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'PASS' for check in video),
                        [(c.stream, c.status, c.detail) for c in video])

    def test_fps_difference_does_not_affect_video_file_status(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(sample_delta=1333))
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'PASS' for check in video))
        self.assertTrue(all('帧率' not in check.detail for check in video))

    def test_bitrate_matches_meta_declaration(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))
        _rewrite_meta(meta, set_video_bitrate('bitrate_bps', 24_000_000))
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'PASS' for check in video),
                        [(c.stream, c.status, c.detail) for c in video])
        self.assertTrue(all(check.bitrate_expected == 24_000_000
                            and check.bitrate_source == '容器stsz'
                            and check.bitrate_actual == 24_000_000
                            for check in video))

    def test_bitrate_units_are_normalized(self):
        for field, value in (('bitrate_kbps', 24000),
                             ('bitrate_mbps', 24),
                             ('bitrate', '24 Mbps')):
            with self.subTest(field=field):
                meta = build_device(self.root, 'EGO', 'EGO')
                _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))
                _rewrite_meta(meta, set_video_bitrate(field, value))
                video, _ = validate_device_media(meta.parent)
                self.assertTrue(all(check.status == 'PASS' for check in video),
                                [(c.stream, c.status, c.detail) for c in video])

    def test_bitrate_mismatch_is_error(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))
        _rewrite_meta(meta, set_video_bitrate('bitrate_bps', 12_000_000))
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'ERROR' for check in video))
        self.assertTrue(all('码率 12.00 Mbps→24.00 Mbps' in check.detail
                            for check in video))

    def test_bitrate_tolerance_is_ten_percent(self):
        # 实际 24 Mbps；声明值的 10% 为容差，等于容差通过，超过则报错。
        for declared, status in ((26_666_666, 'PASS'), (26_700_000, 'ERROR')):
            with self.subTest(declared=declared):
                meta = build_device(self.root, 'EGO', 'EGO')
                _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))
                _rewrite_meta(meta, set_video_bitrate('bitrate_bps', declared))
                video, _ = validate_device_media(meta.parent)
                self.assertTrue(all(check.status == status for check in video),
                                [(c.stream, c.status, c.detail) for c in video])

    def test_bitrate_declaration_inside_cameraparam(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes(stsz_sizes=[100_000] * 10))

        def mutate(data):
            for profile in data['streams'].values():
                cameraparam = profile.get('cameraparam') if isinstance(profile, dict) else None
                if isinstance(cameraparam, dict):
                    cameraparam['bitrate_kbps'] = 24000
        _rewrite_meta(meta, mutate)
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'PASS' for check in video),
                        [(c.stream, c.status, c.detail) for c in video])

    def test_declared_bitrate_without_sample_table_warns(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        _replace_videos(meta, mp4_bytes())
        _rewrite_meta(meta, set_video_bitrate('bitrate_bps', 24_000_000))
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'WARN' for check in video))
        self.assertTrue(all('容器未提供可解析码率' in check.detail
                            for check in video))

    def test_missing_video_file_is_error(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        next(meta.parent.glob('part0001/*.mp4')).unlink()
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(any(check.file_status == '缺失'
                            and check.status == 'ERROR' for check in video))

    def test_invalid_main_uses_decrypted_mp4_sibling(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        for mp4 in meta.parent.glob('part0001/*.mp4'):
            mp4.write_bytes(b'\x00' * 16)
            mp4.with_name(mp4.name + '.dec').write_bytes(mp4_bytes())
        video, _ = validate_device_media(meta.parent)
        self.assertTrue(all(check.status == 'PASS' for check in video),
                        [(c.stream, c.status, c.detail) for c in video])
        self.assertTrue(all('使用解密同伴' in check.detail for check in video))

    def test_mcap_dec_sibling_is_accepted(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        mcap = meta.parent / 'part0001' / 'camera_part0001.mcap'

        def mutate(data):
            for profile in data['streams'].values():
                if isinstance(profile, dict) and profile.get('format'):
                    profile['file'] = f'part0001/{mcap.name}'
                    for segment in profile.get('segments', []):
                        segment['file'] = f'part0001/{mcap.name}'
        _rewrite_meta(meta, mutate)
        mcap.write_bytes(b'not a mcap')
        mcap.with_name(mcap.name + '.dec').write_bytes(
            b'\x89MCAP0\r\n' + b'\x00' * 16)
        video, _ = validate_device_media(meta.parent)
        mcap_rows = [check for check in video if check.stream == 'MCAP内嵌']
        self.assertEqual(1, len(mcap_rows))
        self.assertEqual('PASS', mcap_rows[0].status)

    def test_mcap_container_is_checked_once(self):
        meta = build_device(self.root, 'EGO', 'EGO')
        mcap = meta.parent / 'part0001' / 'EGO_SN001_20261113_120000_camera_part0001.mcap'

        def mutate(data):
            for profile in data['streams'].values():
                if isinstance(profile, dict) and profile.get('format'):
                    profile['file'] = f'part0001/{mcap.name}'
                    for segment in profile.get('segments', []):
                        segment['file'] = f'part0001/{mcap.name}'
        _rewrite_meta(meta, mutate)
        mcap.write_bytes(b'\x89MCAP0\r\n' + b'\x00' * 16)
        video, _ = validate_device_media(meta.parent)
        mcap_rows = [check for check in video if check.stream == 'MCAP内嵌']
        self.assertEqual(1, len(mcap_rows))
        self.assertEqual('PASS', mcap_rows[0].status)


class MediaCheckReportTests(unittest.TestCase):
    def test_section_renders_audio_edges_and_video(self):
        cover = RecordingCoverCheck(
            device='EGO', label='2026-11-13 12:00:00',
            audio_sources='audio_pts.csv', video_label='左目',
            expected='起点余量、终点余量均 ≥-1000 µs',
            actual='起点余量 +9 µs；终点余量 +0 µs；'
                   '音频范围 1000..2000 µs；视频范围 991..2000 µs',
            status='PASS', reason='', source='meta_EGO.json')
        edge = RecordingEdgeCheck(
            device='EGO', stream='color_left', check='start',
            path='recording.start_time->streams.color_left',
            expected='|整次录制首帧-录制开始|<500000µs',
            actual='整次录制首帧1000µs，录制开始1000µs，差+0µs',
            status='PASS', reason='', source='meta_EGO.json')
        video = VideoFileCheck(
            device='EGO', stream='color_left',
            file='part0001/camera_left.mp4', status='PASS',
            codec_expected='H264', codec_actual='avc1',
            width_expected=1600, width_actual=1600,
            height_expected=1200, height_actual=1200,
            bitrate_expected=24_000_000.0, bitrate_actual=23_800_000.0,
            bitrate_source='容器stsz',
            file_status='有效', detail='', source='meta_EGO.json')
        result = PartResult(name='part0001', path=Path('.'))
        result.recording_cover_checks = [cover]
        result.recording_edge_checks = [edge]
        result.video_file_checks = [video]
        html = ''.join(iter_media_check_section([result]))
        self.assertIn('音视频包裹与相机文件校验', html)
        self.assertEqual(1, html.count('<table>'))
        self.assertNotIn('<h3>', html)
        self.assertIn('音频包裹', html)
        self.assertIn('+9 µs', html)
        self.assertIn('录制起点', html)
        self.assertIn('差+0µs', html)
        self.assertIn('相机视频文件汇总', html)
        self.assertIn('文件数 1', html)
        self.assertIn('PASS 1', html)
        self.assertIn('分辨率 1600x1200', html)
        self.assertIn('编码 H264', html)
        self.assertIn('编码 avc1', html)
        self.assertIn('码率 24.00 Mbps', html)
        self.assertIn('码率 23.80 Mbps（容器stsz）', html)
        self.assertIn('无异常文件', html)

    def test_video_summary_shows_only_abnormal_files_in_details(self):
        good = VideoFileCheck(
            device='EGO', stream='color_left', file='part0001/good.mp4',
            status='PASS', codec_expected='H265', codec_actual='hvc1',
            width_expected=1920, width_actual=1920,
            height_expected=1200, height_actual=1200,
            file_status='有效', source='meta_EGO.json')
        bad = VideoFileCheck(
            device='EGO', stream='color_left', file='part0002/bad<1>.mp4',
            status='ERROR', codec_expected='H265', codec_actual='avc1',
            width_expected=1920, width_actual=1280,
            height_expected=1200, height_actual=1200,
            file_status='有效', detail='编码不匹配 <检查>', source='meta_EGO.json')
        first = PartResult(name='part0001', path=Path('.'))
        second = PartResult(name='part0002', path=Path('.'))
        first.video_file_checks = [good, bad]
        second.video_file_checks = [good, bad]
        html = ''.join(iter_media_check_section([first, second]))
        self.assertEqual(1, html.count('相机视频文件汇总'))
        self.assertIn('文件数 2', html)
        self.assertIn('ERROR 1', html)
        self.assertIn('PASS 1', html)
        self.assertIn("<details class='cd'><summary>异常详情 1 个文件</summary>", html)
        self.assertIn('part0002/bad&lt;1&gt;.mp4', html)
        self.assertIn('分辨率 1280x1200', html)
        self.assertIn('编码不匹配 &lt;检查&gt;', html)
        self.assertNotIn('part0001/good.mp4', html)

    def test_no_checks_renders_nothing(self):
        result = PartResult(name='part0001', path=Path('.'))
        result.audio_enabled = False
        self.assertEqual('', ''.join(iter_media_check_section([result])))


if __name__ == '__main__':
    unittest.main()