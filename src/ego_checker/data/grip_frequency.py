"""Read the owning recording's grip rate; infer from timestamps only as a labelled fallback."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import statistics
from typing import Optional

from ego_checker.data.imu_frequency import (
    IMU_NOMINAL_RATES_HZ, IMU_RATE_SNAP_TOLERANCE_HZ,
    _ancestor_directories, _metadata_groups, _positive_number, _snap_nominal_rate)


GRIP_RATE_FIELD = 'streams.grip.angle_sample_rate_hz'
# 录制端存在两种夹爪配置键名：streams.grip 与 streams.gripper（EGOViewer 2.0.23）。
# 任一键出现即可用；两键同时声明且频率不一致时按冲突报错，不静默取舍。
# JSON 配置缺失/无效时回退按时间戳推算并吸附标称频率，来源明确标注“推算”。


@dataclass(frozen=True)
class GripFrequency:
    rate_hz: Optional[float] = None
    source: str = ''
    error: str = ''


def _grip_profile(streams, key):
    profile = streams.get(key, {}) if isinstance(streams, dict) else {}
    return profile if isinstance(profile, dict) else {}


def _grip_rate(profile):
    raw = profile.get('angle_sample_rate_hz')
    try:
        rate = _positive_number(raw)
    except OverflowError:
        rate = None
    if rate is None or not math.isfinite(1_000_000.0 / rate):
        return None, raw
    return rate, raw


def _infer_grip_rate(timestamps) -> GripFrequency:
    """无 JSON 配置时按时间戳中位间隔推算夹爪频率，并在容差内吸附标称频率。

    与 IMU 推算口径一致；结果来源始终标注“推算”，不与 JSON 配置混淆。
    """
    sequences = getattr(timestamps, 'source_sequences', None) or [timestamps]
    inferred = []
    for sequence in sequences:
        values = list(sequence or [])
        if len(values) < 2:
            continue
        scale = 1000.0 if statistics.median(values) > 10**16 else 1.0
        intervals = [(right - left) / scale
                     for left, right in zip(values, values[1:]) if right > left]
        if not intervals:
            continue
        interval_us = float(statistics.median(intervals))
        measured = int(math.floor(1_000_000.0 / interval_us + 0.5))
        if measured <= 0:
            continue
        inferred.append((_snap_nominal_rate(measured), measured, interval_us))
    rates = {rate for rate, _measured, _interval in inferred}
    if len(rates) > 1:
        detail = '、'.join(f'{rate}Hz(实测{measured}Hz)' for rate, measured, _i in inferred)
        return GripFrequency(error=f'夹爪时间戳推算频率冲突: {detail}')
    if not rates:
        return GripFrequency(error='没有可用于推算夹爪频率的连续时间戳')
    rate = next(iter(rates))
    details = '、'.join(f'中位间隔={interval:g}µs，实测={measured}Hz'
                        for _rate, measured, interval in inferred)
    return GripFrequency(rate, (
        f'夹爪频率按时间戳推算（{details}；±{IMU_RATE_SNAP_TOLERANCE_HZ}Hz内吸附标称频率，'
        f'最终={rate}Hz；非JSON配置）'))


def _matches_source(path, data, source):
    identity = path.stem[len('meta_'):]
    if source.stem == identity or source.name.startswith(identity + '_'):
        return True
    if not isinstance(data, dict):
        return False
    streams = data.get('streams', {})
    declared = []
    for key in ('grip', 'gripper'):
        profile = streams.get(key) if isinstance(streams, dict) else None
        if isinstance(profile, dict):
            declared.append(profile.get('file'))
            segments = profile.get('segments', [])
            if isinstance(segments, list):
                declared.extend(segment.get('file') for segment in segments if isinstance(segment, dict))
    files = data.get('files', {})
    if isinstance(files, dict):
        declared.append(files.get('grip'))
        declared.append(files.get('gripper'))
    roots = [path.parent]
    if path.parent.name == 'calib':
        roots.append(path.parent.parent)
    actual = source.resolve()
    return any((root / name).resolve() == actual for root in roots
               for name in declared if isinstance(name, str) and name)


def resolve_grip_frequency(source: Path, timestamps=None) -> GripFrequency:
    """优先读所属录制 JSON 配置；配置缺失/无效时回退时间戳推算并标注“推算”。

    明确禁用、双键频率冲突、归属不唯一仍按错误处理，不回退推算。
    """
    source = Path(source)
    config_error = ''
    for directory in _ancestor_directories(source):
        for files in _metadata_groups(directory):
            selected = []
            for path in files:
                try:
                    data = json.loads(path.read_text(encoding='utf-8-sig'))
                    error = ''
                except (OSError, ValueError) as exc:
                    data, error = None, str(exc)
                if _matches_source(path, data, source):
                    selected.append((path, data, error))
            if len(selected) > 1:
                return GripFrequency(error='夹爪设备元数据不唯一：' + '；'.join(
                    str(path) for path, _data, _error in selected))
            if not selected:
                continue
            path, data, error = selected[0]
            origin = f'{path}: {GRIP_RATE_FIELD}'
            if error:
                config_error = f'夹爪JSON读取失败：{path}: {error}'
                break
            streams = data.get('streams', {}) if isinstance(data, dict) else {}
            grip, gripper = _grip_profile(streams, 'grip'), _grip_profile(streams, 'gripper')
            grip_rate, _grip_raw = _grip_rate(grip)
            gripper_rate, _gripper_raw = _grip_rate(gripper)
            if grip_rate is not None and gripper_rate is not None and grip_rate != gripper_rate:
                return GripFrequency(source=origin, error=(
                    f'夹爪JSON频率冲突：{path}: streams.grip.angle_sample_rate_hz={grip_rate:g}'
                    f' 与 streams.gripper.angle_sample_rate_hz={gripper_rate:g} 不一致'))
            # 任一键出现即可用；两键并存且频率一致时按主契约 streams.grip 归因。
            if gripper and not grip:
                profile, origin = gripper, f'{path}: streams.gripper.angle_sample_rate_hz'
            else:
                profile = grip
            if not isinstance(streams.get('grip'), dict) and not gripper:
                config_error = f'夹爪JSON配置无效：{origin}'
                break
            if profile.get('enabled') is False:
                return GripFrequency(source=origin, error=f'JSON禁用夹爪但存在夹爪数据：{path}')
            rate, raw = _grip_rate(profile)
            if rate is None:
                config_error = f'夹爪JSON频率无效：{origin}={raw!r}'
                break
            return GripFrequency(rate, origin)
        if config_error:
            break
    # 无可用 JSON 配置：回退实测推算（吸附标称频率），来源标注“推算”。
    inferred = _infer_grip_rate(timestamps if timestamps is not None else [])
    if inferred.rate_hz is not None:
        note = config_error or f'未找到夹爪所属录制的匹配JSON：{source}'
        return GripFrequency(inferred.rate_hz, f'{inferred.source}；{note}')
    if config_error:
        return GripFrequency(error=f'{config_error}；{inferred.error}')
    return GripFrequency(error=f'未找到夹爪所属录制的匹配JSON：{source}；{inferred.error}')
