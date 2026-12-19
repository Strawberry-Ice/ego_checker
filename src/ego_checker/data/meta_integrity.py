"""meta_*.json 元数据完整性与准确性检测（只读、逐项报错、完好继续）。

基线与字段契约见 docs/designs/data/元数据完整性测试方案.md。
完整性=必备区块/字段/分片齐全；准确性=取值有效、跨字段/跨文件一致。
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ego_checker.domain.constants import (MIN_VALID_TS,
                                          RECORDING_VIDEO_EDGE_TOLERANCE_US)


@dataclass
class MetaIssue:
    category: str
    path: str
    product: str
    expected: str
    actual: str
    status: str  # PASS / ERROR / WARN
    source: str


@dataclass
class MetaReport:
    items: List[MetaIssue] = field(default_factory=list)

    def add(self, category, path, product, expected, actual, status, source):
        self.items.append(MetaIssue(category, path, product, expected, actual, status, source))

    @property
    def errors(self):
        return [i for i in self.items if i.status == 'ERROR']

    @property
    def warnings(self):
        return [i for i in self.items if i.status == 'WARN']


REQUIRED_TOP = ('device', 'files', 'recording', 'statistics', 'streams', 'timebase')
DEVICE_REQUIRED = ('name', 'serial_number', 'firmware_version', 'connection_type')
DEVICE_PC_ONLY = ('egoviewer_version', 'sdk', 'sdk_version')
SEGMENT_REQUIRED = ('index', 'file', 'frame_count', 'start_timestamp_us', 'end_timestamp_us')
VIDEO_REQUIRED = ('enabled', 'file', 'format', 'fps', 'height', 'width', 'pts_file', 'segments')
AUDIO_REQUIRED = ('enabled', 'file', 'format', 'sample_rate_hz', 'channels', 'bits_per_sample', 'pts_file', 'segments')
IMU_REQUIRED = ('enabled', 'accel_enabled', 'accel_sample_rate_hz', 'gyro_enabled', 'gyro_sample_rate_hz', 'file', 'segments')
GRIPPER_REQUIRED = ('enabled', 'angle_sample_rate_hz', 'file', 'segments')

# 产品基线：必备流 / 视频流 / files 必备键 / 是否音频 / 是否夹爪。
META_BASELINES: Dict[str, Dict] = {
    'EGO': dict(streams=['audio', 'color_left', 'color_right', 'imu'],
                video=['color_left', 'color_right'],
                files=['video_left', 'video_left_pts', 'video_right', 'video_right_pts', 'imu', 'audio', 'audio_pts'],
                audio=True, gripper=False),
    'Wrist': dict(streams=['imu'], video=['color'], files=['imu'], audio=False, gripper=False),
    'EGO-4B': dict(streams=['audio', 'color_left', 'color_right', 'color_left_side', 'color_right_side', 'imu'],
                 video=['color_left', 'color_right', 'color_left_side', 'color_right_side'],
                 files=['video_left', 'video_left_pts', 'video_right', 'video_right_pts', 'imu', 'audio', 'audio_pts'],
                 audio=True, gripper=False),
    'EGO-D3B': dict(streams=['audio', 'color_left', 'color_right', 'color_up', 'depth_rgb', 'depth', 'imu'],
                  video=['color_left', 'color_right', 'color_up', 'depth_rgb'],
                  files=['imu', 'audio', 'audio_pts'], audio=True, gripper=False),
    'UMI': dict(streams=['audio', 'color_camera', 'color_left', 'color_right', 'imu', 'gripper'],
                video=['color_camera', 'color_left', 'color_right'],
                files=['video_color', 'video_color_pts', 'video_left', 'video_left_pts',
                       'video_right', 'video_right_pts', 'imu', 'audio', 'audio_pts', 'gripper'],
                audio=True, gripper=True),
}

# statistics 视频计数键：录制端存在两套命名。canonical 为 video_<流名>，
# 实际落盘为 video_left/right/color 等短名；两者任一存在即视为齐全。
VIDEO_STAT_PREFIXES: Dict[str, Tuple[str, ...]] = {
    'color_left': ('video_color_left', 'video_left'),
    'color_right': ('video_color_right', 'video_right'),
    'color_camera': ('video_color_camera', 'video_color'),
    'color_left_side': ('video_color_left_side', 'video_left_side'),
    'color_right_side': ('video_color_right_side', 'video_right_side'),
    'color_up': ('video_color_up', 'video_up'),
    'depth_rgb': ('video_depth_rgb',),
    'depth': ('video_depth',),
    'color': ('video_color',),
}

# 容器级 meta 的流键 -> MCAP 相机角色。Wrist 的 color 单目流按设备名
# 映射到 left_rgb/right_rgb，不在此表硬编码。
STREAM_TO_MCAP_ROLE: Dict[str, str] = {
    'color_left': 'left_rgb',
    'color_right': 'right_rgb',
    'color_left_side': 'side_left',
    'color_right_side': 'side_right',
    'color_camera': 'color_rgb',
    'color_up': 'up_rgb',
    'depth_rgb': 'depth_rgb',
    'depth': 'depth',
}

CONTAINER_VIDEO_REQUIRED = ('enabled', 'file', 'format', 'fps', 'height', 'width')
CONTAINER_AUDIO_REQUIRED = ('enabled', 'file', 'format', 'sample_rate_hz',
                            'channels', 'bits_per_sample')
CONTAINER_IMU_REQUIRED = ('enabled', 'accel_enabled', 'accel_sample_rate_hz',
                          'gyro_enabled', 'gyro_sample_rate_hz', 'file')
CONTAINER_GRIPPER_REQUIRED = ('enabled', 'angle_sample_rate_hz', 'file')


def _video_stat_key(stats: Dict, stream: str, suffix: str,
                    device_name: str = '', single_video: bool = False) -> Optional[str]:
    """视频统计键：优先 canonical/记录端短名；单视频产品接受设备名前缀.

    Wrist 平铺落盘使用 ``WristCam-L_frame_count`` 这类设备名前缀；只有产品
    仅一路视频时才用该别名，避免多目设备把同一键错配到不同流。
    """
    prefixes = VIDEO_STAT_PREFIXES.get(stream, (f'video_{stream}',))
    for prefix in prefixes:
        key = f'{prefix}_{suffix}'
        if key in stats:
            return key
    if single_video and device_name:
        key = f'{device_name}_{suffix}'
        if key in stats:
            return key
    return None


def is_flat_mcap_meta(data: Dict) -> bool:
    """平铺 MCAP 元数据：files.recording 声明本次录制的 MCAP 分片列表."""
    if not isinstance(data, dict):
        return False
    files = data.get('files')
    if not isinstance(files, dict):
        return False
    recording = files.get('recording')
    return isinstance(recording, list) and any(
        isinstance(item, str) and item.lower().endswith('.mcap')
        for item in recording)


def _stream_enabled(stream_name: str, profile: Dict):
    value = profile.get('enabled')
    if value is None and stream_name == 'audio':
        value = profile.get('audio_enabled')
    return value


def identify_product(name) -> Optional[str]:
    n = re.sub(r'[^A-Za-z0-9]', '', str(name or '')).upper()
    if n.startswith('EGO4B'):
        return 'EGO-4B'
    if n.startswith('EGOD3B'):
        return 'EGO-D3B'
    if n.startswith('EGO'):
        return 'EGO'
    if n.startswith('WRIST'):
        return 'Wrist'
    if n.startswith('UMI'):
        return 'UMI'
    return None


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _positive(value):
    return _is_num(value) and value > 0


def _integer_us(value) -> Optional[int]:
    """分片时间戳按十进制整数微秒解析；布尔、小数和非数字返回 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    text = str(value or '').strip()
    if not re.fullmatch(r'[+-]?\d+', text):
        return None
    return int(text)


_ISO_TIME = re.compile(
    r'^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})'
    r'(?:\.(\d{1,6}))?(Z|[+-]\d{2}:?\d{2})?$')


def _parse_iso_us(value) -> Optional[int]:
    """recording 时间转为 epoch 微秒；无时区后缀按分析机本地时区解释."""
    match = _ISO_TIME.fullmatch(str(value or '').strip())
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    micro = int((fraction or '').ljust(6, '0') or 0)
    if zone:
        if zone == 'Z':
            offset = timedelta(0)
        else:
            digits = zone[1:].replace(':', '')
            hours, minutes = int(digits[:2]), int(digits[2:])
            if hours > 23 or minutes > 59:
                return None
            offset = (1 if zone[0] == '+' else -1) * timedelta(
                hours=hours, minutes=minutes)
        tzinfo = timezone(offset)
    else:
        tzinfo = None
    try:
        moment = datetime(int(year), int(month), int(day), int(hour),
                          int(minute), int(second), micro, tzinfo=tzinfo)
        return int(round(moment.timestamp() * 1_000_000))
    except (OSError, OverflowError, ValueError):
        return None


def _recording_video_edges(profile: Dict) -> Optional[Tuple[int, int]]:
    """返回整次录制的视频首尾：首个分片起点与末个分片终点（epoch 微秒）.

    只取整次录制的首帧/尾帧，不用中间切片的起止时间参与比较；首片/末片
    时间戳缺失或非法时返回 None，由 M5 逐项报错，不用其它切片顶替。
    """
    segments = profile.get('segments')
    if not isinstance(segments, list) or not segments:
        return None
    first = next((segment for segment in segments
                  if isinstance(segment, dict)), None)
    last = next((segment for segment in reversed(segments)
                 if isinstance(segment, dict)), None)
    if first is None or last is None:
        return None
    start = _integer_us(first.get('start_timestamp_us'))
    end = _integer_us(last.get('end_timestamp_us'))
    if start is None or end is None:
        return None
    return start, end


def _timezone_offset_us(start_diff: Optional[int], end_diff: Optional[int],
                        rec_start: Optional[int], rec_end: Optional[int],
                        first: int, last: int) -> Optional[Tuple[int, int]]:
    """识别恒定整刻钟偏移：首尾同偏移、跨度一致且偏移是 15min 整数倍.

    返回 (offset_us, minutes)；不是时区形态时返回 None。该判定只用于把
    “设备/分析机时区不一致”从 ERROR 降为 WARN，不用来修正时间戳或放宽
    单端偏移、跨度不一致的真实缺段。
    """
    if start_diff is None or end_diff is None:
        return None
    if abs(start_diff - end_diff) > 2_000_000:
        return None
    if abs((last - first) - (rec_end - rec_start)) >= RECORDING_VIDEO_EDGE_TOLERANCE_US:
        return None
    offset = (start_diff + end_diff) // 2
    minutes = round(offset / 60_000_000)
    if minutes == 0 or minutes % 15 != 0:
        return None
    if abs(offset - minutes * 60_000_000) > 1_000_000:
        return None
    return offset, minutes


def recording_edge_checks(recording: Dict, streams: Dict,
                          baseline: Optional[Dict]) -> List[Dict]:
    """录制起止与整次录制视频首尾的逐项测量结果，供独立报告模块使用。

    每行包含 path/stream/check/expected/actual/status/reason；PASS 行也返回，
    便于独立模块展示完整证据。元数据完整性 section 不收录这些交叉核对项。
    """
    rows: List[Dict] = []
    start_text = str(recording.get('start_time') or '').strip()
    end_text = str(recording.get('end_time') or '').strip()
    rec_start = _parse_iso_us(start_text) if start_text else None
    rec_end = _parse_iso_us(end_text) if end_text else None
    for key, text, parsed in (('start_time', start_text, rec_start),
                              ('end_time', end_text, rec_end)):
        if text and parsed is None:
            rows.append(dict(path=f'recording.{key}', stream='', check=key,
                             expected='可解析ISO8601时间', actual=text,
                             status='ERROR', reason='录制时间不可解析'))
    if not baseline or (rec_start is None and rec_end is None):
        return rows
    tolerance = RECORDING_VIDEO_EDGE_TOLERANCE_US
    for stream_name in baseline['video']:
        profile = streams.get(stream_name)
        if not isinstance(profile, dict) or profile.get('enabled') is False:
            continue
        edges = _recording_video_edges(profile)
        if edges is None:
            continue
        first, last = edges
        if first < MIN_VALID_TS or last < MIN_VALID_TS:
            # 相对时钟或损坏值不能与录制时间比较；分片自身缺失/非法另行报错。
            rows.append(dict(
                path=f'streams.{stream_name}.segments', stream=stream_name,
                check='clock', expected='绝对纪元微秒时间戳',
                actual=f'{first}..{last}', status='WARN',
                reason='视频时间戳不是绝对纪元微秒，未与录制时间比较'))
            continue
        start_diff = first - rec_start if rec_start is not None else None
        end_diff = last - rec_end if rec_end is not None else None
        timezone = _timezone_offset_us(start_diff, end_diff, rec_start, rec_end,
                                       first, last)
        timezone_note = ''
        if timezone is not None:
            _offset, minutes = timezone
            hours = minutes / 60
            timezone_note = (f'；疑似设备/分析机时区差{hours:+g}h，'
                             f'未作为数据缺失判定')
        if rec_start is not None:
            diff = start_diff
            if abs(diff) < tolerance:
                status = 'PASS'
            elif timezone is not None:
                status = 'WARN'
            else:
                status = 'ERROR'
            rows.append(dict(
                path=f'recording.start_time->streams.{stream_name}',
                stream=stream_name, check='start',
                expected=f'|整次录制首帧-录制开始|<{tolerance}µs',
                actual=(f'整次录制首帧{first}µs，录制开始{rec_start}µs，'
                        f'差{diff:+d}µs{timezone_note}'),
                status=status,
                reason=('' if status == 'PASS' else
                        '疑似设备与分析机时区不一致，未比较'
                        if status == 'WARN' else '差值达到容差')))
        if rec_end is not None:
            diff = end_diff
            if abs(diff) < tolerance:
                status = 'PASS'
            elif timezone is not None:
                status = 'WARN'
            else:
                status = 'ERROR'
            rows.append(dict(
                path=f'recording.end_time->streams.{stream_name}',
                stream=stream_name, check='end',
                expected=f'|整次录制尾帧-录制结束|<{tolerance}µs',
                actual=(f'整次录制尾帧{last}µs，录制结束{rec_end}µs，'
                        f'差{diff:+d}µs{timezone_note}'),
                status=status,
                reason=('' if status == 'PASS' else
                        '疑似设备与分析机时区不一致，未比较'
                        if status == 'WARN' else '差值达到容差')))
    return rows




def _check_segments(report, product, stream_name, profile, source, base_dir, need_pts):
    segments = profile.get('segments')
    if not isinstance(segments, list) or not segments:
        report.add('segments', f'streams.{stream_name}.segments', product, '非空分片列表', repr(segments), 'ERROR', source)
        return
    prev_index = 0  # 分片序号从 1 起连续
    for seg in segments:
        if not isinstance(seg, dict):
            report.add('segments', f'streams.{stream_name}.segments', product, '分片对象', repr(seg), 'ERROR', source)
            continue
        for key in SEGMENT_REQUIRED:
            if key not in seg:
                report.add('segments', f'streams.{stream_name}.segments.{key}', product, '必备', '缺失', 'ERROR', source)
        if need_pts and 'pts_file' not in seg:
            report.add('segments', f'streams.{stream_name}.segments.pts_file', product, '必备', '缺失', 'ERROR', source)
        index = seg.get('index')
        if _is_num(index) and index != prev_index + 1:
            report.add('segments', f'streams.{stream_name}.segments.index', product, '从1连续', f'{prev_index}->{index}', 'ERROR', source)
        if _is_num(index):
            prev_index = index
        start_raw, end_raw = seg.get('start_timestamp_us'), seg.get('end_timestamp_us')
        start, end = _integer_us(start_raw), _integer_us(end_raw)
        for key, raw, parsed in (('start_timestamp_us', start_raw, start),
                                 ('end_timestamp_us', end_raw, end)):
            if key in seg and parsed is None:
                report.add('segments', f'streams.{stream_name}.segments.{key}', product,
                           '整数微秒', repr(raw), 'ERROR', source)
        if start is not None and end is not None and end < start:
            report.add('segments', f'streams.{stream_name}.segments.time', product, 'end>=start', f'{start}>{end}', 'ERROR', source)
        count = seg.get('frame_count')
        if _is_num(count) and count < 0:
            report.add('segments', f'streams.{stream_name}.segments.frame_count', product, '>=0', str(count), 'ERROR', source)
        for key in ('file', 'pts_file') if need_pts else ('file',):
            rel = seg.get(key)
            if isinstance(rel, str) and rel and base_dir is not None and not (base_dir / rel).exists():
                report.add('segments', f'streams.{stream_name}.segments.{key}', product, '文件存在', rel, 'ERROR', source)


def _check_top_device(report, data, product, source, on_pc=None):
    """M1 顶层区块 + M2 device；返回 device 区块。"""
    for key in REQUIRED_TOP:
        if not isinstance(data.get(key), dict):
            report.add('top', key, product, '对象区块', '缺失/非对象', 'ERROR', source)
    device = data.get('device') if isinstance(data.get('device'), dict) else {}
    if on_pc is None:
        # 自动判别落盘位置：含上位机/sdk 字段视为 PC 落盘，否则 SD 卡（不查 PC 专属字段）。
        on_pc = any(str(device.get(k) or '').strip() for k in DEVICE_PC_ONLY)
    for key in DEVICE_REQUIRED:
        if not str(device.get(key) or '').strip():
            report.add('device', f'device.{key}', product, '非空', '缺失', 'ERROR', source)
    if on_pc:
        for key in DEVICE_PC_ONLY:
            if not str(device.get(key) or '').strip():
                report.add('device', f'device.{key}', product, 'PC落盘必备', '缺失', 'ERROR', source)
    return device


def _check_recording_block(report, data, product, source):
    """M3 recording；返回 recording 区块。"""
    rec = data.get('recording') if isinstance(data.get('recording'), dict) else {}
    for key in ('start_time', 'end_time', 'status', 'uuid'):
        if not str(rec.get(key) or '').strip():
            report.add('recording', f'recording.{key}', product, '非空', '缺失', 'ERROR', source)
    start, end = str(rec.get('start_time') or ''), str(rec.get('end_time') or '')
    rec_start = _parse_iso_us(start) if start else None
    rec_end = _parse_iso_us(end) if end else None
    for key, text, parsed in (('start_time', start, rec_start),
                              ('end_time', end, rec_end)):
        if text and parsed is None:
            report.add('recording', f'recording.{key}', product,
                       '可解析ISO8601时间', text, 'ERROR', source)
    if rec_start is not None and rec_end is not None and rec_end < rec_start:
        report.add('recording', 'recording.end_time', product, 'end>=start',
                   f'{start} > {end}', 'ERROR', source)
    status = str(rec.get('status') or '')
    if status and status != 'completed':
        report.add('recording', 'recording.status', product, 'completed', status, 'WARN', source)
    if not isinstance(rec.get('sn'), dict):
        report.add('recording', 'recording.sn', product, '主从序列号对象', '缺失', 'ERROR', source)
    return rec


def _check_timebase_block(report, data, product, source):
    """M9 timebase；返回 timebase 区块。"""
    tb = data.get('timebase') if isinstance(data.get('timebase'), dict) else {}
    for key in ('clock_source', 'precision', 'unit'):
        if not str(tb.get(key) or '').strip():
            report.add('timebase', f'timebase.{key}', product, '非空', '缺失', 'ERROR', source)
    return tb


def check_meta(meta_path: Path, product: Optional[str] = None,
               base_dir: Optional[Path] = None, on_pc: Optional[bool] = None,
               data: Optional[Dict] = None) -> MetaReport:
    """检测单个 meta 的完整性与准确性。base_dir 用于解析相对文件路径。"""
    meta_path = Path(meta_path)
    source = str(meta_path)
    report = MetaReport()
    if base_dir is None:
        base_dir = meta_path.parent
    if data is None:
        try:
            data = json.loads(meta_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            report.add('top', 'meta', product or '?', '可解析JSON', str(exc), 'ERROR', source)
            return report
    if not isinstance(data, dict):
        report.add('top', 'meta', product or '?', '对象', type(data).__name__, 'ERROR', source)
        return report
    if product is None:
        product = identify_product((data.get('device') or {}).get('name') if isinstance(data.get('device'), dict) else None)
    product = product or 'UNKNOWN'

    device = _check_top_device(report, data, product, source, on_pc)
    _check_recording_block(report, data, product, source)
    _check_timebase_block(report, data, product, source)

    streams = data.get('streams') if isinstance(data.get('streams'), dict) else {}
    files = data.get('files') if isinstance(data.get('files'), dict) else {}
    stats = data.get('statistics') if isinstance(data.get('statistics'), dict) else {}
    baseline = META_BASELINES.get(product)
    device_name = str(device.get('name') or '').strip()
    single_video = bool(baseline and len(baseline['video']) == 1)

    # M4 分流必备字段 + 准确性
    if baseline:
        for stream_name in baseline['streams']:
            profile = streams.get(stream_name)
            if not isinstance(profile, dict):
                report.add('streams', f'streams.{stream_name}', product, '必备流', '缺失', 'ERROR', source)
                continue
            enabled = _stream_enabled(stream_name, profile)
            if enabled is False:
                continue  # 明确禁用不判缺失
            if stream_name == 'imu':
                required = IMU_REQUIRED
            elif stream_name == 'gripper':
                required = GRIPPER_REQUIRED
            elif stream_name == 'audio':
                required = AUDIO_REQUIRED
            else:
                required = VIDEO_REQUIRED
            for key in required:
                if key == 'enabled':
                    if enabled is None:
                        report.add('streams', f'streams.{stream_name}.{key}',
                                   product, '必备', '缺失', 'ERROR', source)
                    continue
                if key not in profile:
                    report.add('streams', f'streams.{stream_name}.{key}', product, '必备', '缺失', 'ERROR', source)
            if stream_name in baseline['video']:
                for key in ('fps', 'height', 'width'):
                    if not _positive(profile.get(key)):
                        report.add('streams', f'streams.{stream_name}.{key}', product, '>0', repr(profile.get(key)), 'ERROR', source)
            if stream_name == 'imu':
                for key in ('accel_sample_rate_hz', 'gyro_sample_rate_hz'):
                    if not _positive(profile.get(key)):
                        report.add('streams', f'streams.{stream_name}.{key}', product, '>0', repr(profile.get(key)), 'ERROR', source)
            if stream_name == 'gripper' and not _positive(profile.get('angle_sample_rate_hz')):
                report.add('streams', 'streams.gripper.angle_sample_rate_hz', product, '>0', repr(profile.get('angle_sample_rate_hz')), 'ERROR', source)
            if stream_name == 'audio' and not _positive(profile.get('sample_rate_hz')):
                report.add('streams', 'streams.audio.sample_rate_hz', product, '>0', repr(profile.get('sample_rate_hz')), 'ERROR', source)
            need_pts = stream_name != 'imu' and stream_name != 'gripper'
            _check_segments(report, product, stream_name, profile, source, base_dir, need_pts)

    # M6 files 必备键 + 路径存在；明确禁用的音频流不要求对应文件键（与 M4/M8 同口径）。
    if baseline:
        audio_profile = streams.get('audio')
        audio_disabled = (isinstance(audio_profile, dict)
                          and _stream_enabled('audio', audio_profile) is False)
        for key in baseline['files']:
            if audio_disabled and key in ('audio', 'audio_pts'):
                continue
            if key not in files:
                report.add('files', f'files.{key}', product, '必备键', '缺失', 'ERROR', source)
    for key in ('calibration_camera', 'calibration_imu'):
        if key not in files:
            report.add('files', f'files.{key}', product, '必备键', '缺失', 'ERROR', source)
    for key, value in files.items():
        paths = value if isinstance(value, list) else [value]
        for rel in paths:
            if isinstance(rel, str) and rel and not (base_dir / rel).exists():
                report.add('files', f'files.{key}', product, '文件存在', rel, 'ERROR', source)

    # M7 statistics 计数有效性
    for key, value in stats.items():
        if key.endswith(('_count', '_dropped_frames', '_dropped_samples', '_watermark')) and _is_num(value) and value < 0:
            report.add('statistics', f'statistics.{key}', product, '>=0', str(value), 'ERROR', source)
    if baseline:
        for video in baseline['video']:
            ck = _video_stat_key(stats, video, 'frame_count',
                                 device_name, single_video)
            if ck is None:
                canonical = VIDEO_STAT_PREFIXES.get(
                    video, (f'video_{video}',))[0]
                report.add('statistics', f'statistics.{canonical}_frame_count',
                           product, '必备计数', '缺失', 'ERROR', source)
        for key in ('imu_accel_count', 'imu_gyro_count'):
            if key not in stats:
                report.add('statistics', f'statistics.{key}', product, '必备计数', '缺失', 'ERROR', source)
        if baseline['gripper'] and 'gripper_sample_count' not in stats:
            report.add('statistics', 'statistics.gripper_sample_count', product, '必备计数', '缺失', 'ERROR', source)
    for video in (baseline['video'] if baseline else []):
        ck = _video_stat_key(stats, video, 'frame_count',
                             device_name, single_video)
        dk = _video_stat_key(stats, video, 'dropped_frames',
                             device_name, single_video)
        if ck and dk and _is_num(stats.get(ck)) and _is_num(stats.get(dk)) \
                and stats[dk] > stats[ck]:
            report.add('statistics', f'statistics.{dk}', product, 'dropped<=count', f'{stats[dk]}>{stats[ck]}', 'ERROR', source)

    if not report.items:
        report.add('summary', 'meta', product, '完整性/准确性', '检测通过', 'PASS', source)

    # M8 跨字段一致性：启用流 ↔ files 键
    if baseline:
        stream_to_file = {'color_left': 'video_left', 'color_right': 'video_right',
                          'color_camera': 'video_color', 'audio': 'audio', 'imu': 'imu', 'gripper': 'gripper'}
        for stream_name in baseline['streams']:
            profile = streams.get(stream_name)
            if (isinstance(profile, dict)
                    and _stream_enabled(stream_name, profile) is not False):
                fkey = stream_to_file.get(stream_name)
                if fkey and fkey not in files:
                    report.add('cross', f'streams.{stream_name}->files.{fkey}', product, '启用流有对应files键', '缺失', 'ERROR', source)
    return report


def _container_stream_key(stream_name: str, device_name: str,
                          counts: Dict) -> Optional[str]:
    """流键 -> 整次录制 MCAP 计数键；无法唯一映射时返回 None."""
    if stream_name == 'color':
        name = device_name.upper()
        if name.endswith('-R') or 'WRISTCAM-R' in name:
            return 'right_rgb'
        if name.endswith('-L') or 'WRISTCAM-L' in name:
            return 'left_rgb'
        present = [role for role in ('left_rgb', 'right_rgb') if role in counts]
        return present[0] if len(present) == 1 else None
    return STREAM_TO_MCAP_ROLE.get(stream_name)


def _count_compare(report, category, path, product, expected, actual, source,
                   pass_text='与整次录制MCAP消息数一致'):
    """登记一条声明计数与 MCAP 实测计数的比较结果."""
    if actual is None:
        report.add(category, path, product, str(expected), 'MCAP中无消息',
                   'ERROR', source)
    elif isinstance(expected, int) and expected != actual:
        report.add(category, path, product, str(expected), str(actual),
                   'ERROR', source)
    else:
        report.add(category, path, product, pass_text, str(actual),
                   'PASS', source)


def check_container_meta(data: Dict, source: str,
                         base_dir: Optional[Path] = None,
                         counts_by_stream: Optional[Dict] = None,
                         counts_complete: bool = True,
                         missing_parts: Optional[List[str]] = None) -> MetaReport:
    """容器级 meta（平铺 MCAP）：校验容器结构，并按整次录制计数核对.

    counts_by_stream 为整次录制的 MCAP 消息计数（角色/imu/audio）；
    调用方必须确认所有声明分片都已分析且读取无错误，再传 counts_complete=True。
    """
    report = MetaReport()
    if not isinstance(data, dict):
        report.add('top', 'meta', '?', '对象', type(data).__name__,
                   'ERROR', source)
        return report
    if base_dir is not None:
        base_dir = Path(base_dir)
    product = identify_product((data.get('device') or {}).get('name')
                               if isinstance(data.get('device'), dict) else None)
    product = product or 'UNKNOWN'
    device = _check_top_device(report, data, product, source)
    _check_recording_block(report, data, product, source)
    _check_timebase_block(report, data, product, source)

    streams = data.get('streams') if isinstance(data.get('streams'), dict) else {}
    files = data.get('files') if isinstance(data.get('files'), dict) else {}
    stats = data.get('statistics') if isinstance(data.get('statistics'), dict) else {}
    baseline = META_BASELINES.get(product)
    device_name = str(device.get('name') or '').strip()
    single_video = bool(baseline and len(baseline['video']) == 1)

    # files.recording 是平铺 MCAP 的分片清单；标定仍为必备文件。
    recording_files = files.get('recording')
    if not isinstance(recording_files, list) or not recording_files:
        report.add('files', 'files.recording', product, '非空MCAP分片列表',
                   repr(recording_files), 'ERROR', source)
    else:
        for rel in recording_files:
            if not isinstance(rel, str) or not rel:
                report.add('files', 'files.recording', product,
                           'MCAP相对路径', repr(rel), 'ERROR', source)
            elif base_dir is not None and not (base_dir / rel).exists():
                report.add('files', 'files.recording', product,
                           '文件存在', rel, 'ERROR', source)
    for key in ('calibration_camera', 'calibration_imu'):
        if key not in files:
            report.add('files', f'files.{key}', product, '必备键', '缺失',
                       'ERROR', source)
    for key, value in files.items():
        if key == 'recording':
            continue
        paths = value if isinstance(value, list) else [value]
        for rel in paths:
            if (isinstance(rel, str) and rel and base_dir is not None
                    and not (base_dir / rel).exists()):
                report.add('files', f'files.{key}', product, '文件存在', rel,
                           'ERROR', source)

    if baseline:
        for stream_name in baseline['streams']:
            profile = streams.get(stream_name)
            if not isinstance(profile, dict):
                report.add('streams', f'streams.{stream_name}', product,
                           '必备流', '缺失', 'ERROR', source)
                continue
            enabled = _stream_enabled(stream_name, profile)
            if enabled is False:
                continue
            if enabled is None:
                report.add('streams', f'streams.{stream_name}.enabled', product,
                           '必备', '缺失', 'ERROR', source)
            if stream_name == 'audio':
                required = CONTAINER_AUDIO_REQUIRED
            elif stream_name == 'imu':
                required = CONTAINER_IMU_REQUIRED
            elif stream_name == 'gripper':
                required = CONTAINER_GRIPPER_REQUIRED
            else:
                required = CONTAINER_VIDEO_REQUIRED
            for key in required:
                if key == 'enabled':
                    continue
                if key not in profile:
                    report.add('streams', f'streams.{stream_name}.{key}',
                               product, '必备', '缺失', 'ERROR', source)
            if stream_name in baseline['video']:
                for key in ('fps', 'height', 'width'):
                    if not _positive(profile.get(key)):
                        report.add('streams', f'streams.{stream_name}.{key}',
                                   product, '>0', repr(profile.get(key)),
                                   'ERROR', source)
            if stream_name == 'imu':
                for key in ('accel_sample_rate_hz', 'gyro_sample_rate_hz'):
                    if not _positive(profile.get(key)):
                        report.add('streams', f'streams.{stream_name}.{key}',
                                   product, '>0', repr(profile.get(key)),
                                   'ERROR', source)
            if (stream_name == 'audio'
                    and not _positive(profile.get('sample_rate_hz'))):
                report.add('streams', 'streams.audio.sample_rate_hz', product,
                           '>0', repr(profile.get('sample_rate_hz')),
                           'ERROR', source)
            if (stream_name == 'gripper'
                    and not _positive(profile.get('angle_sample_rate_hz'))):
                report.add('streams', 'streams.gripper.angle_sample_rate_hz',
                           product, '>0',
                           repr(profile.get('angle_sample_rate_hz')),
                           'ERROR', source)
            # 容器级不要求 segments/pts_file；显式声明时仍校验其结构与文件。
            segments = profile.get('segments')
            if isinstance(segments, list) and segments:
                _check_segments(report, product, stream_name, profile, source,
                                base_dir, need_pts=False)
            elif segments not in (None, []):
                report.add('segments', f'streams.{stream_name}.segments',
                           product, '分片列表或省略', repr(segments),
                           'ERROR', source)

    for key, value in stats.items():
        if (key.endswith(('_count', '_dropped_frames', '_dropped_samples',
                          '_watermark'))
                and _is_num(value) and value < 0):
            report.add('statistics', f'statistics.{key}', product, '>=0',
                       str(value), 'ERROR', source)
    if baseline:
        for video in baseline['video']:
            ck = _video_stat_key(stats, video, 'frame_count',
                                 device_name, single_video)
            if ck is None:
                canonical = VIDEO_STAT_PREFIXES.get(
                    video, (f'video_{video}',))[0]
                report.add('statistics', f'statistics.{canonical}_frame_count',
                           product, '必备计数', '缺失', 'ERROR', source)
            dk = _video_stat_key(stats, video, 'dropped_frames',
                                 device_name, single_video)
            if (ck and dk and _is_num(stats.get(ck))
                    and _is_num(stats.get(dk))
                    and stats[dk] > stats[ck]):
                report.add('statistics', f'statistics.{dk}', product,
                           'dropped<=count', f'{stats[dk]}>{stats[ck]}',
                           'ERROR', source)
        for key in ('imu_accel_count', 'imu_gyro_count'):
            if key not in stats:
                report.add('statistics', f'statistics.{key}', product,
                           '必备计数', '缺失', 'ERROR', source)
        audio_profile = streams.get('audio')
        audio_enabled = (isinstance(audio_profile, dict)
                         and _stream_enabled('audio', audio_profile) is not False)
        if baseline['audio'] and audio_enabled and 'audio_frame_count' not in stats:
            report.add('statistics', 'statistics.audio_frame_count', product,
                       '必备计数', '缺失', 'ERROR', source)
        if baseline['gripper'] and 'gripper_sample_count' not in stats:
            report.add('statistics', 'statistics.gripper_sample_count', product,
                       '必备计数', '缺失', 'ERROR', source)

    if counts_by_stream is not None:
        if not counts_complete:
            detail = '部分分片未完整读取或未纳入分析，未比较'
            if missing_parts:
                detail += '：' + '、'.join(str(item) for item in missing_parts[:5])
            report.add('statistics', 'statistics.counts', product,
                       '整次录制MCAP消息合计', detail, 'WARN', source)
        elif baseline:
            counts = counts_by_stream
            for video in baseline['video']:
                key = _video_stat_key(stats, video, 'frame_count',
                                      device_name, single_video)
                if key is None:
                    continue
                expected = stats.get(key)
                role = _container_stream_key(video, device_name, counts)
                if role is None:
                    report.add('statistics', f'statistics.{key}', product,
                               '可映射的MCAP相机流', '未识别', 'WARN', source)
                    continue
                _count_compare(report, 'statistics', f'statistics.{key}',
                               product, expected, counts.get(role), source)
            for key, measured in (('imu_accel_count', counts.get(
                                      'imu_accel', counts.get('imu'))),
                                  ('imu_gyro_count', counts.get(
                                      'imu_gyro', counts.get('imu')))):
                _count_compare(report, 'statistics', f'statistics.{key}',
                               product, stats.get(key), measured, source)
            audio_profile = streams.get('audio')
            audio_enabled = (isinstance(audio_profile, dict)
                             and _stream_enabled('audio', audio_profile)
                             is not False)
            if baseline['audio'] and audio_enabled:
                _count_compare(report, 'statistics',
                               'statistics.audio_frame_count', product,
                               stats.get('audio_frame_count'),
                               counts.get('audio'), source)
            glove = data.get('glove') if isinstance(data.get('glove'), dict) else {}
            if isinstance(glove, dict) and glove.get('enabled') is True:
                if not counts.get('glove'):
                    report.add('glove', 'glove.topics', product,
                               '启用时MCAP有手套消息', '无消息', 'ERROR',
                               source)
                else:
                    report.add('glove', 'glove.topics', product,
                               '启用时MCAP有手套消息',
                               str(counts.get('glove')), 'PASS', source)

    if not report.items:
        report.add('summary', 'meta', product, '容器元数据有效', '检测通过',
                   'PASS', source)
    return report


def check_mcap_metadata(data: Dict, source: str, channel_counts=None) -> List[MetaIssue]:
    """Validate container-style metadata without applying file-based baselines."""
    report = MetaReport()
    product = identify_product((data.get('device') or {}).get('name')
                               if isinstance(data.get('device'), dict) else None) or 'UNKNOWN'
    for block in ('device', 'files', 'recording', 'statistics', 'streams', 'timebase'):
        if not isinstance(data.get(block), dict):
            report.add('top', block, product, '对象区块', '缺失/非对象', 'ERROR', source)
    device = data.get('device', {})
    for key in ('name', 'serial_number', 'firmware_version'):
        if not str(device.get(key) or '').strip():
            report.add('device', f'device.{key}', product, '非空', '缺失', 'ERROR', source)
    recording = data.get('recording', {})
    for key in ('uuid', 'start_time', 'end_time'):
        if not str(recording.get(key) or '').strip():
            report.add('recording', f'recording.{key}', product, '非空', '缺失', 'ERROR', source)
    timebase = data.get('timebase', {})
    for key in ('clock_source', 'precision', 'unit'):
        if not str(timebase.get(key) or '').strip():
            report.add('timebase', f'timebase.{key}', product, '非空', '缺失', 'ERROR', source)
    part = data.get('part', {})
    if part and part.get('status') not in ('completed', 'recording'):
        report.add('part', 'part.status', product, 'completed/recording',
                   repr(part.get('status')), 'ERROR', source)
    streams = data.get('streams', {})
    statistics_block = data.get('statistics', {})
    if not isinstance(statistics_block, dict):
        statistics_block = {}
    channel_counts = channel_counts or {}
    topic_by_stream = {
        'color_left': '/camera/left', 'color_right': '/camera/right',
        'color_up': '/camera/up', 'depth_rgb': '/camera/depth_rgb',
        'depth': '/camera/depth', 'imu': '/imu', 'audio': '/audio',
    }
    for name, topic in topic_by_stream.items():
        profile = streams.get(name) if isinstance(streams, dict) else None
        if not isinstance(profile, dict) or profile.get('enabled') is not True:
            continue
        if topic not in channel_counts:
            report.add('streams', f'streams.{name}', product, '启用流存在于MCAP',
                       f'{topic}缺失', 'ERROR', source)
            continue
        expected = profile.get('frame_count')
        if name == 'imu':
            expected = profile.get('frame_count')
            if expected is None:
                expected = statistics_block.get('imu_accel_count')
        actual = channel_counts[topic]
        if isinstance(expected, int) and expected != actual:
            report.add('statistics', f'streams.{name}.frame_count', product,
                       str(expected), str(actual), 'ERROR', source)
        else:
            report.add('statistics', f'streams.{name}.frame_count', product,
                       '与MCAP消息数一致', str(actual), 'PASS', source)
    glove = data.get('glove', {})
    if isinstance(glove, dict) and glove.get('enabled') is True:
        for side in ('L', 'R'):
            topic = f'/glove/{side}/imu'
            if topic not in channel_counts:
                report.add('glove', f'glove.topics.{side}', product,
                           '启用时topic存在', '缺失', 'ERROR', source)
    if not report.items:
        report.add('summary', 'meta', product, '容器元数据有效', '检测通过', 'PASS', source)
    return report.items


_META_STAMP = re.compile(r'_(20\d{6})_(\d{6})(?:_|\.|$)')


def _meta_stamp(path) -> str:
    """meta 文件名中的录制时间戳 YYYYMMDD_HHMMSS."""
    match = _META_STAMP.search(Path(path).name)
    return f'{match.group(1)}_{match.group(2)}' if match else ''


def _recording_start_matches(meta_start, target_start,
                             tolerance_us: int = 10_000_000) -> bool:
    """meta 录制开始与目标录制开始是否同一批（<10s）."""
    left = _parse_iso_us(meta_start)
    if isinstance(target_start, datetime):
        right = int(round(target_start.timestamp() * 1_000_000))
    else:
        right = _parse_iso_us(target_start) if isinstance(target_start, str) else None
    if left is None or right is None:
        return False
    return abs(left - right) < tolerance_us


def _meta_matches_recording(data: Dict, path,
                            recording_uuid: Optional[str] = None,
                            recording_start=None,
                            recording_stamp: Optional[str] = None) -> bool:
    """按会话 uuid/开始时间/文件名时间戳判断 meta 是否属于本次录制."""
    if not recording_uuid and not recording_start and not recording_stamp:
        return True
    rec = data.get('recording') if isinstance(data.get('recording'), dict) else {}
    meta_uuid = str(rec.get('uuid') or '').strip()
    if recording_uuid and meta_uuid:
        return meta_uuid == recording_uuid
    if recording_start and _recording_start_matches(rec.get('start_time'),
                                                    recording_start):
        return True
    return bool(recording_stamp and _meta_stamp(path) == recording_stamp)


def _iter_selected_metas(directory: Path, recording_uuid: Optional[str] = None,
                         recording_start=None,
                         recording_stamp: Optional[str] = None):
    """逐条产出属于本次录制的 (meta_path, data)；data=None 表示解析失败."""
    from ego_checker.data.discovery import _device_meta_files
    filtering = bool(recording_uuid or recording_start or recording_stamp)
    for meta in _device_meta_files(Path(directory)):
        try:
            data = json.loads(meta.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            if not filtering or (recording_stamp
                                 and _meta_stamp(meta) == recording_stamp):
                yield meta, None
            continue
        if not isinstance(data, dict):
            if not filtering or (recording_stamp
                                 and _meta_stamp(meta) == recording_stamp):
                yield meta, data
            continue
        if _meta_matches_recording(data, meta, recording_uuid,
                                   recording_start, recording_stamp):
            yield meta, data


def select_recording_meta(directory: Path, recording_uuid: Optional[str] = None,
                          recording_start=None,
                          recording_stamp: Optional[str] = None):
    """返回本次录制对应的第一份可解析 meta；没有时返回 (None, None)."""
    for meta, data in _iter_selected_metas(directory, recording_uuid,
                                           recording_start, recording_stamp):
        if isinstance(data, dict):
            return meta, data
    return None, None


def check_device_metas(directory: Path, on_pc: bool = False,
                       recording_uuid: Optional[str] = None,
                       recording_start=None,
                       recording_stamp: Optional[str] = None) -> List[MetaIssue]:
    """检测设备目录下属于本次录制的 meta，返回合并 issues。

    平铺 MCAP meta（files.recording）走容器级结构检查，不套用文件级
    视频/音频/pts 必备键；计数核对在整次录制汇总后单独执行。
    """
    directory = Path(directory)
    issues: List[MetaIssue] = []
    for meta, data in _iter_selected_metas(directory, recording_uuid,
                                           recording_start, recording_stamp):
        if isinstance(data, dict) and is_flat_mcap_meta(data):
            report = check_container_meta(data, str(meta), base_dir=directory)
        else:
            report = check_meta(meta, base_dir=directory, on_pc=on_pc,
                                data=data)
        issues.extend(report.items)
    return issues