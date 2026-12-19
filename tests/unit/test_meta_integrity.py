"""meta 元数据完整性与准确性检测单元契约（M1-M9）。"""
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.data.meta_integrity import (
    META_BASELINES, check_container_meta, check_device_metas, check_meta,
    identify_product, is_flat_mcap_meta, recording_edge_checks,
    select_recording_meta)

VIDEO_FILE = {'color_left': 'video_left', 'color_right': 'video_right',
              'color_left_side': 'video_left_side', 'color_right_side': 'video_right_side',
              'color_camera': 'video_color', 'color': 'video_color'}
# 落盘文件名用 camera_* 关键字（工具 CSV 发现口径），meta 流键为 color_*。
VIDEO_NAME = {'color_left': 'camera_left', 'color_right': 'camera_right',
              'color_left_side': 'camera_left_side', 'color_right_side': 'camera_right_side',
              'color_camera': 'camera_color', 'color': 'camera_color'}


def build_device(root, product, name, serial='SN001', mutate=None):
    """构造齐全 meta + 实际文件；mutate(meta) 可注入缺陷。返回 meta 路径。"""
    dev = root / f'{name}_{serial}_20261113_120000'
    (dev / 'part0001').mkdir(parents=True, exist_ok=True)
    prefix = f'{name}_{serial}_20261113_120000'
    base = META_BASELINES[product]
    files = {'calibration_camera': f'{prefix}_calibration_camera.yaml',
             'calibration_imu': f'{prefix}_calibration_imu.yaml'}
    (dev / files['calibration_camera']).write_text('cameras: []\n', encoding='utf-8')
    (dev / files['calibration_imu']).write_text('imu0: {}\n', encoding='utf-8')
    streams = {}

    def seg(file, pts=None, count=10):
        s = {'index': 1, 'file': f'part0001/{file}', 'frame_count': count,
             'start_timestamp_us': 1000000, 'end_timestamp_us': 2000000}
        if pts:
            s['pts_file'] = f'part0001/{pts}'
        return [s]

    for stream in base['streams']:
        if stream == 'imu':
            f = f'{prefix}_imu_part0001.csv'
            (dev / 'part0001' / f).write_text('timestamp_us\n1000000\n', encoding='utf-8')
            files['imu'] = [f'part0001/{f}']
            streams['imu'] = {'enabled': True, 'accel_enabled': True, 'gyro_enabled': True,
                              'accel_sample_rate_hz': 200, 'gyro_sample_rate_hz': 200,
                              'file': f'part0001/{f}', 'segments': seg(f)}
        elif stream == 'gripper':
            f = f'{prefix}_gripper_part0001.csv'
            (dev / 'part0001' / f).write_text('timestamp_us,angle_degree\n1000000,8.4\n', encoding='utf-8')
            files['gripper'] = [f'part0001/{f}']
            streams['gripper'] = {'enabled': True, 'angle_sample_rate_hz': 50,
                                  'file': f'part0001/{f}', 'segments': seg(f)}
        elif stream == 'audio':
            wav = f'{prefix}_audio_part0001.wav'
            pts = f'{prefix}_audio_part0001_pts.csv'
            (dev / 'part0001' / wav).write_bytes(b'RIFF')
            (dev / 'part0001' / pts).write_text('timestamp_us\n1000000\n', encoding='utf-8')
            files['audio'] = [f'part0001/{wav}']
            files['audio_pts'] = [f'part0001/{pts}']
            streams['audio'] = {'enabled': True, 'file': f'part0001/{wav}', 'format': 'pcm-s16',
                                'sample_rate_hz': 48000, 'channels': 1, 'bits_per_sample': 16,
                                'pts_file': f'part0001/{pts}', 'segments': seg(wav, pts)}
        else:
            key = VIDEO_FILE[stream]
            cname = VIDEO_NAME[stream]
            mp4 = f'{prefix}_{cname}_part0001.mp4'
            pts = f'{prefix}_{cname}_part0001_pts.csv'
            (dev / 'part0001' / mp4).write_bytes(b'\x00')
            (dev / 'part0001' / pts).write_text('timestamp_us\n1000000\n', encoding='utf-8')
            files[key] = [f'part0001/{mp4}']
            files[key + '_pts'] = [f'part0001/{pts}']
            streams[stream] = {'enabled': True, 'file': f'part0001/{mp4}', 'format': 'H264',
                               'fps': 30, 'height': 1200, 'width': 1600,
                               'pts_file': f'part0001/{pts}', 'segments': seg(mp4, pts),
                               'cameraparam': {'ae_enabled': True, 'awb_enabled': True,
                                               'exposure_us': 1000, 'gain': 1.0}}
    stats = {'imu_accel_count': 100, 'imu_gyro_count': 100, 'imu_dropped_samples': 0,
             'imu_queue_high_watermark': 0}
    for video in base['video']:
        stats[f'video_{video}_frame_count'] = 10
        stats[f'video_{video}_dropped_frames'] = 0
    if base['audio']:
        stats['audio_frame_count'] = 10
    if base['gripper']:
        stats['gripper_sample_count'] = 10
        stats['gripper_dropped_samples'] = 0
    meta = {
        'device': {'name': name, 'serial_number': serial, 'firmware_version': '1.0',
                   'connection_type': 'USB'},
        'files': files,
        'recording': {'start_time': '2026-11-13T12:00:00', 'end_time': '2026-11-13T12:00:10',
                      'status': 'completed', 'uuid': 'u1', 'sn': {'self_serial_number': serial},
                      'video_segment_duration_sec': 60},
        'statistics': stats,
        'streams': streams,
        'timebase': {'clock_source': 'device', 'precision': 'microsecond', 'unit': 'us'},
    }
    if mutate:
        mutate(meta)
    path = dev / f'meta_{prefix}.json'
    path.write_text(json.dumps(meta), encoding='utf-8')
    return path


def recorder_stat_keys(meta):
    """把 fixture 的 canonical 统计键改成录制端短名，并模拟 EGO audio_enabled."""
    stats = meta['statistics']
    for stream in list(meta['streams']):
        old = f'video_{stream}'
        if f'{old}_frame_count' not in stats:
            continue
        short = 'color' if stream == 'color_camera' else stream.removeprefix('color_')
        new = f'video_{short}'
        for suffix in ('frame_count', 'dropped_frames'):
            source = f'{old}_{suffix}'
            if source in stats:
                stats[f'{new}_{suffix}'] = stats.pop(source)
    audio = meta['streams'].get('audio')
    if isinstance(audio, dict) and 'enabled' in audio:
        audio['audio_enabled'] = audio.pop('enabled')


def build_flat_device(root, name='EGO-4B', serial='SN001',
                      parts=('part0001', 'part0002'), mutate=None):
    """构造平铺 MCAP meta：files.recording + 容器流，无 video/pts/segments."""
    dev = root / f'{name}_{serial}_20261113_120000'
    prefix = f'{name}_{serial}_20261113_120000'
    dev.mkdir(parents=True, exist_ok=True)
    cal_cam = f'{prefix}_calibration_camera.yaml'
    cal_imu = f'{prefix}_calibration_imu.yaml'
    (dev / cal_cam).write_text('cameras: []\n', encoding='utf-8')
    (dev / cal_imu).write_text('imu0: {}\n', encoding='utf-8')
    recording_files = []
    for part in parts:
        (dev / part).mkdir(exist_ok=True)
        rel = f'{part}/{prefix}_{part}.mcap'
        (dev / rel).write_bytes(b'MCAP')
        recording_files.append(rel)
    streams = {}
    for key in ('color_left', 'color_right', 'color_left_side',
                'color_right_side'):
        streams[key] = {'enabled': True, 'file': f'{prefix}.mcap',
                        'format': 'H264', 'fps': 30, 'height': 1200,
                        'width': 1920}
    streams['audio'] = {'enabled': True, 'file': f'{prefix}.mcap',
                        'format': 'PCM', 'sample_rate_hz': 48000,
                        'channels': 1, 'bits_per_sample': 16}
    streams['imu'] = {'enabled': True, 'accel_enabled': True,
                      'accel_sample_rate_hz': 1000, 'gyro_enabled': True,
                      'gyro_sample_rate_hz': 1000, 'file': f'{prefix}.mcap'}
    stats = {'imu_accel_count': 100, 'imu_gyro_count': 100,
             'imu_dropped_samples': 0, 'imu_queue_high_watermark': 0,
             'audio_frame_count': 10}
    for short in ('video_left', 'video_right', 'video_left_side',
                  'video_right_side'):
        stats[f'{short}_frame_count'] = 10
        stats[f'{short}_dropped_frames'] = 0
    meta = {
        'device': {'name': name, 'serial_number': serial,
                   'firmware_version': '1.0', 'connection_type': 'USB'},
        'files': {'calibration_camera': cal_cam,
                  'calibration_imu': cal_imu,
                  'recording': recording_files},
        'recording': {'start_time': '2026-11-13T12:00:00',
                      'end_time': '2026-11-13T12:00:10',
                      'status': 'completed', 'uuid': 'flat-u1',
                      'sn': {'self_serial_number': serial},
                      'video_segment_duration_sec': 60},
        'statistics': stats,
        'streams': streams,
        'timebase': {'clock_source': 'device', 'precision': 'microsecond',
                     'unit': 'us'},
    }
    if mutate:
        mutate(meta)
    path = dev / f'meta_{prefix}.json'
    path.write_text(json.dumps(meta), encoding='utf-8')
    return path


def video_edges(start_offset_us=0, end_offset_us=0):
    """把 EGO 视频分片首尾时间戳改为与 recording 同一 epoch 时钟."""
    start_us = int(round(datetime(2026, 11, 13, 12, 0, 0).timestamp() * 1_000_000))
    end_us = int(round(datetime(2026, 11, 13, 12, 0, 10).timestamp() * 1_000_000))

    def mutate(meta):
        for stream in META_BASELINES['EGO']['video']:
            segment = meta['streams'][stream]['segments'][0]
            segment['start_timestamp_us'] = str(start_us + start_offset_us)
            segment['end_timestamp_us'] = str(end_us + end_offset_us)
    return mutate


def multi_slice_edges():
    """构造整次录制三分片：中间切片故意偏移，首/末切片对齐 recording."""
    recording_start = int(round(
        datetime(2026, 11, 13, 12, 0, 0).timestamp() * 1_000_000))
    recording_end = int(round(
        datetime(2026, 11, 13, 12, 0, 10).timestamp() * 1_000_000))
    edges = [
        (recording_start + 2_000, recording_start + 5_000_000),
        (recording_start - 2_000_000, recording_start - 1_000_000),
        (recording_start + 9_000_000, recording_end - 1_000),
    ]

    def mutate(meta):
        for stream in META_BASELINES['EGO']['video']:
            original = meta['streams'][stream]['segments'][0]
            segments = []
            for index, (start, end) in enumerate(edges, start=1):
                segment = dict(original, index=index,
                               start_timestamp_us=str(start),
                               end_timestamp_us=str(end))
                segments.append(segment)
            meta['streams'][stream]['segments'] = segments
    return mutate


def edge_rows(meta_path):
    """读取落盘 meta，取“音视频包裹与相机文件校验”模块使用的录制起止测量行."""
    data = json.loads(Path(meta_path).read_text(encoding='utf-8'))
    return recording_edge_checks(data.get('recording') or {},
                                 data.get('streams') or {},
                                 META_BASELINES['EGO'])


class MetaIntegrityTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'meta_integrity_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_identify_product(self):
        self.assertEqual('EGO', identify_product('EGO-2S-DST'))
        self.assertEqual('EGO-4B', identify_product('EGO-4B'))
        self.assertEqual('EGO-D3B', identify_product('EGO-D3B'))
        self.assertEqual('Wrist', identify_product('WristCam-L'))
        self.assertEqual('UMI', identify_product('UMI-F-3-L'))
        self.assertIsNone(identify_product('Other'))

    def test_complete_meta_passes_all_products(self):
        for product, name in [('EGO', 'EGO'), ('Wrist', 'WristCam-L'),
                              ('EGO-4B', 'EGO-4B'), ('UMI', 'UMI-F-3-L')]:
            with self.subTest(product=product):
                path = build_device(self.root, product, name)
                report = check_meta(path)
                self.assertEqual([], report.errors, [ (i.path,i.actual) for i in report.errors ])

    def test_recorder_stat_key_aliases_pass(self):
        for product, name in [('EGO', 'EGO'), ('UMI', 'UMI-F-3-L')]:
            with self.subTest(product=product):
                path = build_device(self.root, product, name,
                                    mutate=recorder_stat_keys)
                self.assertEqual([], check_meta(path).errors)

    def test_recorder_alias_removed_still_errors(self):
        def mutate(meta):
            recorder_stat_keys(meta)
            meta['statistics'].pop('video_left_frame_count')
        path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
        self.assertTrue(any(
            i.path == 'statistics.video_color_left_frame_count'
            for i in check_meta(path).errors))

    def test_ego_audio_enabled_alias_false_skips_audio(self):
        def mutate(meta):
            recorder_stat_keys(meta)
            audio = meta['streams']['audio']
            audio['audio_enabled'] = False
            for key in ('file', 'format', 'sample_rate_hz', 'channels',
                        'bits_per_sample', 'pts_file', 'segments'):
                audio.pop(key, None)
        path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
        self.assertFalse(any(
            i.path.startswith('streams.audio') for i in check_meta(path).errors))

    def test_disabled_audio_skips_required_file_keys(self):
        for alias in (False, True):
            with self.subTest(alias=alias):
                def mutate(meta):
                    if alias:
                        recorder_stat_keys(meta)
                    audio = meta['streams']['audio']
                    audio['audio_enabled' if alias else 'enabled'] = False
                    for key in ('file', 'format', 'sample_rate_hz', 'channels',
                                'bits_per_sample', 'pts_file', 'segments'):
                        audio.pop(key, None)
                    meta['files'].pop('audio', None)
                    meta['files'].pop('audio_pts', None)
                path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
                errors = check_meta(path).errors
                self.assertFalse(any(
                    i.path in ('files.audio', 'files.audio_pts') for i in errors),
                    [(i.path, i.actual) for i in errors])

    def test_enabled_audio_missing_file_key_still_errors(self):
        def mutate(meta):
            meta['files'].pop('audio', None)
        path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
        self.assertTrue(any(
            i.path == 'files.audio' for i in check_meta(path).errors))

    def test_recorder_alias_dropped_gt_count(self):
        def mutate(meta):
            recorder_stat_keys(meta)
            meta['statistics']['video_left_dropped_frames'] = 99
        path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
        self.assertTrue(any(
            i.path == 'statistics.video_left_dropped_frames'
            for i in check_meta(path).errors))

    def test_missing_top_block(self):
        path = build_device(self.root, 'EGO', 'EGO', mutate=lambda m: m.pop('statistics'))
        self.assertTrue(any(i.path == 'statistics' for i in check_meta(path).errors))

    def test_missing_device_serial(self):
        path = build_device(self.root, 'EGO', 'EGO', mutate=lambda m: m['device'].pop('serial_number'))
        self.assertTrue(any(i.path == 'device.serial_number' for i in check_meta(path).errors))

    def test_sd_card_no_pc_fields_not_error(self):
        path = build_device(self.root, 'EGO', 'EGO')
        self.assertFalse(any(i.path.startswith('device.sdk') for i in check_meta(path).errors))

    def test_pc_missing_sdk_is_error(self):
        path = build_device(self.root, 'EGO', 'EGO',
                            mutate=lambda m: m['device'].update(egoviewer_version='2.0'))
        self.assertTrue(any(i.path == 'device.sdk_version' for i in check_meta(path).errors))

    def test_wrist_audio_disabled_not_error(self):
        path = build_device(self.root, 'Wrist', 'WristCam-L',
                            mutate=lambda m: m['streams'].update(audio={'enabled': False}))
        self.assertFalse(any('audio' in i.path for i in check_meta(path).errors))

    def test_umi_missing_gripper_error(self):
        path = build_device(self.root, 'UMI', 'UMI-F-3-L',
                            mutate=lambda m: m['streams'].pop('gripper'))
        self.assertTrue(any(i.path == 'streams.gripper' for i in check_meta(path).errors))

    def test_4b_missing_side_error(self):
        path = build_device(self.root, 'EGO-4B', 'EGO-4B',
                            mutate=lambda m: m['streams'].pop('color_left_side'))
        self.assertTrue(any(i.path == 'streams.color_left_side' for i in check_meta(path).errors))

    def test_segment_index_discontinuous(self):
        def mut(m):
            m['streams']['imu']['segments'][0]['index'] = 5
        path = build_device(self.root, 'EGO', 'EGO', mutate=mut)
        self.assertTrue(any('segments.index' in i.path for i in check_meta(path).errors))

    def test_segment_time_reversed(self):
        def mut(m):
            m['streams']['imu']['segments'][0]['end_timestamp_us'] = 1
        path = build_device(self.root, 'EGO', 'EGO', mutate=mut)
        self.assertTrue(any('segments.time' in i.path for i in check_meta(path).errors))

    def test_files_missing_file_error(self):
        def mut(m):
            m['files']['imu'] = ['part0001/not_exist.csv']
        path = build_device(self.root, 'EGO', 'EGO', mutate=mut)
        self.assertTrue(any(i.path == 'files.imu' for i in check_meta(path).errors))

    def test_statistics_dropped_gt_count(self):
        def mut(m):
            m['statistics']['video_color_left_dropped_frames'] = 99
        path = build_device(self.root, 'EGO', 'EGO', mutate=mut)
        self.assertTrue(any('dropped' in i.path for i in check_meta(path).errors))

    def test_recording_end_before_start(self):
        def mut(m):
            m['recording']['end_time'] = '2026-11-13T11:00:00'
        path = build_device(self.root, 'EGO', 'EGO', mutate=mut)
        self.assertTrue(any(i.path == 'recording.end_time' for i in check_meta(path).errors))

    def test_recording_video_edges_within_500ms_pass(self):
        path = build_device(self.root, 'EGO', 'EGO', mutate=video_edges(
            start_offset_us=499_999, end_offset_us=-499_999))
        rows = edge_rows(path)
        self.assertTrue(rows)
        self.assertFalse([row for row in rows if row['status'] == 'ERROR'])

    def test_recording_start_edge_boundary_is_500ms(self):
        within = build_device(self.root, 'EGO', 'EGO',
                              mutate=video_edges(start_offset_us=499_999))
        beyond = build_device(self.root, 'EGO', 'EGO2',
                              mutate=video_edges(start_offset_us=500_000))
        within_start = [row for row in edge_rows(within)
                        if row['path'] == 'recording.start_time->streams.color_left']
        beyond_start = [row for row in edge_rows(beyond)
                        if row['path'] == 'recording.start_time->streams.color_left']
        self.assertEqual(['PASS'], [row['status'] for row in within_start])
        self.assertEqual(['ERROR'], [row['status'] for row in beyond_start])

    def test_recording_end_edge_boundary_is_500ms(self):
        within = build_device(self.root, 'EGO', 'EGO',
                              mutate=video_edges(end_offset_us=-499_999))
        beyond = build_device(self.root, 'EGO', 'EGO2',
                              mutate=video_edges(end_offset_us=-500_000))
        within_end = [row for row in edge_rows(within)
                      if row['path'] == 'recording.end_time->streams.color_left']
        beyond_end = [row for row in edge_rows(beyond)
                      if row['path'] == 'recording.end_time->streams.color_left']
        self.assertEqual(['PASS'], [row['status'] for row in within_end])
        self.assertEqual(['ERROR'], [row['status'] for row in beyond_end])

    def test_recording_edges_use_whole_recording_not_middle_slice(self):
        path = build_device(self.root, 'EGO', 'EGO', mutate=multi_slice_edges())
        self.assertFalse([row for row in edge_rows(path)
                          if row['status'] == 'ERROR'])

    def test_missing_first_slice_edge_is_not_replaced_by_later_slice(self):
        def mutate(meta):
            multi_slice_edges()(meta)
            for stream in META_BASELINES['EGO']['video']:
                meta['streams'][stream]['segments'][0].pop('start_timestamp_us')
        path = build_device(self.root, 'EGO', 'EGO', mutate=mutate)
        report = check_meta(path)
        self.assertTrue(any(
            i.path == 'streams.color_left.segments.start_timestamp_us'
            and i.status == 'ERROR' for i in report.errors))
        self.assertFalse(any(row['path'].startswith('recording.start_time->')
                             for row in edge_rows(path)))

    def test_invalid_recording_time_is_error(self):
        path = build_device(self.root, 'EGO', 'EGO',
                            mutate=lambda m: m['recording'].update(
                                start_time='2026/11/13 12:00:00'))
        self.assertTrue(any(
            i.path == 'recording.start_time' and i.status == 'ERROR'
            and i.expected == '可解析ISO8601时间'
            for i in check_meta(path).errors))

    def test_recording_edges_not_in_meta_section(self):
        path = build_device(self.root, 'EGO', 'EGO',
                            mutate=video_edges(start_offset_us=2_000_000))
        report = check_meta(path)
        self.assertFalse(any(
            i.path.startswith('recording.start_time->')
            or i.path.startswith('recording.end_time->')
            for i in report.items))
        self.assertTrue(any(row['status'] == 'ERROR' for row in edge_rows(path)))

    def test_relative_video_timestamps_are_warn_not_compared(self):
        # 现有 fixture 的 1,000,000/2,000,000 不是绝对纪元时钟，只能告警。
        path = build_device(self.root, 'EGO', 'EGO')
        rows = edge_rows(path)
        self.assertTrue(any(row['path'] == 'streams.color_left.segments'
                            and row['status'] == 'WARN' for row in rows))
        self.assertFalse(any(row['path'].startswith('recording.start_time->')
                             for row in rows))
        self.assertFalse(any(i.path.startswith('recording.start_time->')
                             for i in check_meta(path).items))

    def test_status_interrupted_is_warn(self):
        path = build_device(self.root, 'EGO', 'EGO',
                            mutate=lambda m: m['recording'].update(status='interrupted'))
        report = check_meta(path)
        self.assertTrue(any(i.path == 'recording.status' and i.status == 'WARN' for i in report.items))
        self.assertFalse(any(i.path == 'recording.status' and i.status == 'ERROR' for i in report.items))

    def test_invalid_fps_error(self):
        path = build_device(self.root, 'EGO', 'EGO',
                            mutate=lambda m: m['streams']['color_left'].update(fps=0))
        self.assertTrue(any(i.path == 'streams.color_left.fps' for i in check_meta(path).errors))

    def test_corrupt_meta_error(self):
        path = build_device(self.root, 'EGO', 'EGO')
        path.write_text('{broken', encoding='utf-8')
        self.assertTrue(check_meta(path).errors)

    def test_wrist_device_name_stat_alias_passes(self):
        def mutate(meta):
            stats = meta['statistics']
            stats['WristCam-L_frame_count'] = stats.pop('video_color_frame_count')
            stats['WristCam-L_dropped_frames'] = stats.pop(
                'video_color_dropped_frames')
        path = build_device(self.root, 'Wrist', 'WristCam-L', mutate=mutate)
        self.assertEqual([], check_meta(path).errors)

    def test_wrist_device_name_stat_alias_removed_errors(self):
        def mutate(meta):
            stats = meta['statistics']
            stats['WristCam-L_dropped_frames'] = stats.pop(
                'video_color_dropped_frames')
            stats.pop('video_color_frame_count')
        path = build_device(self.root, 'Wrist', 'WristCam-L', mutate=mutate)
        self.assertTrue(any(
            item.path == 'statistics.video_color_frame_count'
            for item in check_meta(path).errors))

    def test_flat_mcap_meta_uses_container_contract(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(is_flat_mcap_meta(data))
        issues = check_device_metas(path.parent)
        self.assertEqual([], [item for item in issues
                              if item.status == 'ERROR'])
        report = check_container_meta(data, str(path), base_dir=path.parent)
        self.assertEqual([], report.errors)

    def test_flat_mcap_meta_missing_part_errors(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        (path.parent / data['files']['recording'][0]).unlink()
        report = check_container_meta(data, str(path), base_dir=path.parent)
        self.assertTrue(any(
            item.path == 'files.recording' and item.status == 'ERROR'
            for item in report.items))

    def test_flat_mcap_meta_counts_match(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        counts = {'left_rgb': 10, 'right_rgb': 10, 'side_left': 10,
                  'side_right': 10, 'imu': 100, 'audio': 10}
        report = check_container_meta(
            data, str(path), base_dir=path.parent, counts_by_stream=counts)
        self.assertEqual([], report.errors)
        self.assertTrue(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'PASS' for item in report.items))

    def test_flat_mcap_meta_counts_mismatch_errors(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        counts = {'left_rgb': 9, 'right_rgb': 10, 'side_left': 10,
                  'side_right': 10, 'imu': 100, 'audio': 10}
        report = check_container_meta(
            data, str(path), base_dir=path.parent, counts_by_stream=counts)
        self.assertTrue(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'ERROR' for item in report.items))

    def test_flat_mcap_meta_counts_incomplete_is_warn(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        counts = {'left_rgb': 10, 'right_rgb': 10, 'side_left': 10,
                  'side_right': 10, 'imu': 100, 'audio': 10}
        report = check_container_meta(
            data, str(path), base_dir=path.parent, counts_by_stream=counts,
            counts_complete=False, missing_parts=['part0002/missing.mcap'])
        self.assertTrue(any(
            item.path == 'statistics.counts' and item.status == 'WARN'
            for item in report.items))
        self.assertFalse(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'ERROR' for item in report.items))

    def test_selected_recording_meta_filters_other_sessions(self):
        path = build_flat_device(self.root)
        data = json.loads(path.read_text(encoding='utf-8'))
        second = json.loads(json.dumps(data))
        second['recording']['uuid'] = 'flat-u2'
        second['recording']['start_time'] = '2026-11-13T12:00:01'
        second_path = path.parent / 'meta_EGO-4B_SN001_20261113_120001.json'
        second_path.write_text(json.dumps(second), encoding='utf-8')
        first_bad = json.loads(json.dumps(data))
        first_bad['device'].pop('serial_number')
        path.write_text(json.dumps(first_bad), encoding='utf-8')

        first_issues = check_device_metas(path.parent,
                                          recording_uuid='flat-u1')
        second_issues = check_device_metas(path.parent,
                                           recording_uuid='flat-u2')
        self.assertTrue(any(item.path == 'device.serial_number'
                            for item in first_issues))
        self.assertFalse(any(item.path == 'device.serial_number'
                             for item in second_issues))
        selected, _data = select_recording_meta(
            path.parent, recording_uuid='flat-u2')
        self.assertEqual(second_path, selected)

    def test_timezone_shift_both_edges_is_warn(self):
        path = build_device(
            self.root, 'EGO', 'EGO',
            mutate=video_edges(start_offset_us=3_600_000_000,
                               end_offset_us=3_600_000_000))
        rows = edge_rows(path)
        start = [row for row in rows
                 if row['path'] == 'recording.start_time->streams.color_left']
        end = [row for row in rows
               if row['path'] == 'recording.end_time->streams.color_left']
        self.assertEqual(['WARN'], [row['status'] for row in start])
        self.assertEqual(['WARN'], [row['status'] for row in end])
        self.assertIn('时区', start[0]['actual'])

    def test_timezone_half_hour_shift_is_warn(self):
        path = build_device(
            self.root, 'EGO', 'EGO',
            mutate=video_edges(start_offset_us=1_800_000_000,
                               end_offset_us=1_800_000_000))
        rows = edge_rows(path)
        statuses = [row['status'] for row in rows
                    if row['path'].startswith('recording.')]
        self.assertTrue(statuses)
        self.assertEqual({'WARN'}, set(statuses))

    def test_timezone_start_only_shift_is_error(self):
        path = build_device(
            self.root, 'EGO', 'EGO',
            mutate=video_edges(start_offset_us=3_600_000_000,
                               end_offset_us=0))
        rows = edge_rows(path)
        self.assertTrue(any(
            row['path'] == 'recording.start_time->streams.color_left'
            and row['status'] == 'ERROR' for row in rows))

    def test_timezone_shift_with_duration_mismatch_is_error(self):
        path = build_device(
            self.root, 'EGO', 'EGO',
            mutate=video_edges(start_offset_us=3_600_000_000,
                               end_offset_us=3_601_000_000))
        rows = edge_rows(path)
        self.assertTrue(any(row['status'] == 'ERROR' for row in rows))


if __name__ == '__main__':
    unittest.main()