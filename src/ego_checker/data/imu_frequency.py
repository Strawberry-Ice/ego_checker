"""Resolve the IMU nominal rate from recording JSON or measured timestamps."""
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import statistics
from typing import Optional


IMU_RATE_SNAP_TOLERANCE_HZ = 15
IMU_NOMINAL_RATES_HZ = (50, 100, 200, 250, 400, 500, 800, 1000, 1600, 2000)


@dataclass(frozen=True)
class ImuFrequency:
    rate_hz: Optional[float] = None
    source: str = ""
    error: str = ""
    magnetic_reference: bool = False
    sensor_rates_hz: dict = field(default_factory=dict)
    configuration_errors: tuple = ()


def _positive_number(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _metadata_rate(path: Path, *, has_mag=False) -> ImuFrequency:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return ImuFrequency(error=f"IMU元数据读取失败: {path}: {exc}")
    return _metadata_rate_data(data, has_mag=has_mag, source=str(path))


def _metadata_rate_data(data, *, has_mag=False, source="MCAP元数据") -> ImuFrequency:
    """Resolve the body-IMU profile from parsed metadata."""
    path = source
    streams = data.get("streams", {}) if isinstance(data, dict) else {}
    profile = streams.get("imu", {}) if isinstance(streams, dict) else {}
    if not isinstance(profile, dict):
        return ImuFrequency()
    if (has_mag or profile.get('mag_enabled') is True
            or ('mag_sample_rate_hz' in profile and profile.get('mag_enabled') is not False)):
        rates = {sensor: _positive_number(profile.get(f'{sensor}_sample_rate_hz'))
                 for sensor in ('accel', 'gyro', 'mag')}
        reference = rates['mag']
        source = f'{path}: streams.imu.mag_sample_rate_hz'
        errors = []
        for sensor, rate in rates.items():
            if profile.get(f'{sensor}_enabled') is False:
                errors.append(f'{sensor}被JSON禁用，三传感器一致性无法验证')
            if rate is None:
                errors.append(f'streams.imu.{sensor}_sample_rate_hz缺失或无效')
            elif reference is not None and rate != reference:
                errors.append(f'{sensor} JSON={rate:g}Hz，与mag基准={reference:g}Hz不一致')
        if (reference is None or profile.get('mag_enabled') is False
                or not math.isfinite(1_000_000.0 / reference)):
            return ImuFrequency(source=source, error=f'磁力计基准频率无效: {source}',
                                magnetic_reference=True, sensor_rates_hz=rates,
                                configuration_errors=tuple(errors))
        return ImuFrequency(reference, source, magnetic_reference=True,
                            sensor_rates_hz=rates, configuration_errors=tuple(errors))
    values = []
    for sensor in ("accel", "gyro"):
        enabled = profile.get(f"{sensor}_enabled")
        value = profile.get(f"{sensor}_sample_rate_hz")
        rate = _positive_number(value)
        if enabled is True and rate is None:
            return ImuFrequency(error=(
                f"IMU元数据频率无效: {path}: streams.imu.{sensor}_sample_rate_hz={value!r}"))
        if enabled is not False and rate is not None:
            values.append((sensor, rate))
    generic = _positive_number(profile.get("sample_rate_hz"))
    if not values and generic is not None:
        values.append(("imu", generic))
    distinct = {rate for _sensor, rate in values}
    if len(distinct) > 1:
        detail = "、".join(f"{sensor}={rate:g}Hz" for sensor, rate in values)
        return ImuFrequency(error=f"IMU元数据频率冲突: {path}: {detail}")
    if distinct:
        return ImuFrequency(next(iter(distinct)),
                            f"{path}: streams.imu.*_sample_rate_hz")
    return ImuFrequency()


def _ancestor_directories(source: Path):
    directory = source if source.is_dir() else source.parent
    for _index in range(4):
        yield directory
        if directory.parent == directory:
            break
        directory = directory.parent


def _select_metadata(files, source: Path):
    matched = []
    for path in files:
        identity = path.stem[len("meta_"):]
        identity_match = source.name.startswith(identity + "_")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            if identity_match:
                matched.append(path)
            continue
        streams = data.get('streams', {}) if isinstance(data, dict) else {}
        profile = streams.get('imu', {}) if isinstance(streams, dict) else {}
        declared = []
        if isinstance(profile, dict):
            if profile.get("file"):
                declared.append(Path(str(profile["file"])).name)
            for segment in (profile.get("segments") or []):
                if isinstance(segment, dict) and segment.get("file"):
                    declared.append(Path(str(segment["file"])).name)
        if source.name in declared or identity_match:
            matched.append(path)
    return matched


def _metadata_groups(directory: Path):
    """Prefer recording-root metadata, then the recorder's calib metadata."""
    groups = []
    for metadata_dir in (directory, directory / "calib"):
        try:
            files = sorted(metadata_dir.glob("meta_*.json"))
        except OSError:
            files = []
        if files:
            groups.append(files)
    return groups


def _snap_nominal_rate(rate_hz: int) -> int:
    nearest = min(IMU_NOMINAL_RATES_HZ, key=lambda rate: abs(rate - rate_hz))
    return nearest if abs(nearest - rate_hz) <= IMU_RATE_SNAP_TOLERANCE_HZ else rate_hz


def _timestamp_rate(timestamps) -> ImuFrequency:
    sequences = getattr(timestamps, "source_sequences", None) or [timestamps]
    inferred = []
    for sequence in sequences:
        values = list(sequence)
        if len(values) < 2:
            continue
        scale = 1000.0 if statistics.median(values) > 10**16 else 1.0
        intervals = [
            (right - left) / scale
            for left, right in zip(values, values[1:])
            if right > left
        ]
        if not intervals:
            continue
        interval_us = float(statistics.median(intervals))
        measured_rate_hz = int(math.floor(1_000_000.0 / interval_us + 0.5))
        if measured_rate_hz <= 0:
            continue
        rate_hz = _snap_nominal_rate(measured_rate_hz)
        sensor = getattr(sequence, "sensor_type", "") or "IMU"
        inferred.append((sensor, rate_hz, measured_rate_hz, interval_us))
    rates = {rate for _sensor, rate, _measured_rate, _interval in inferred}
    if len(rates) > 1:
        detail = "、".join(
            f"{sensor}={rate}Hz(实测{measured_rate}Hz，中位间隔{interval:g}µs)"
            for sensor, rate, measured_rate, interval in inferred)
        return ImuFrequency(error=f"IMU时间戳推算频率冲突: {detail}")
    if not rates:
        return ImuFrequency(error="没有可用于推算IMU频率的连续时间戳")
    rate = next(iter(rates))
    details = "、".join(
        f"{sensor}中位间隔={interval:g}µs，实测={measured_rate}Hz"
        for sensor, _rate, measured_rate, interval in inferred)
    return ImuFrequency(
        rate,
        f"无匹配录制JSON；按时间戳间隔计算并在±{IMU_RATE_SNAP_TOLERANCE_HZ}Hz内"
        f"吸附标称频率（{details}；最终={rate}Hz）",
    )


def resolve_imu_frequency(source: Path, timestamps=None) -> ImuFrequency:
    """Use matching recording JSON first; only if absent, infer timestamps."""
    source = Path(source)
    sequences = getattr(timestamps, 'source_sequences', None) or []
    has_mag = any(getattr(sequence, 'sensor_type', '').strip('/').split('/')[-1].lower() == 'mag'
                  for sequence in sequences)
    if source.suffix.lower() == ".mcap":
        try:
            from ego_checker.data.mcap_metadata import read_mcap_metadata
            data, provenance = read_mcap_metadata(source)
        except (OSError, ValueError, TypeError):
            data, provenance = {}, ""
        if data:
            resolved = _metadata_rate_data(
                data, has_mag=has_mag, source=provenance or str(source))
            if resolved.rate_hz is not None or resolved.error:
                return resolved
    for directory in _ancestor_directories(source):
        for metadata in _metadata_groups(directory):
            selected = _select_metadata(metadata, source)
            if len(selected) > 1:
                return ImuFrequency(error=(
                    f"IMU设备元数据不唯一: {selected[0].parent}: "
                    + "、".join(str(path) for path in selected)))
            if not selected:
                continue
            resolved = _metadata_rate(selected[0], has_mag=has_mag)
            if resolved.rate_hz is not None or resolved.error:
                return resolved
            return ImuFrequency(error=f"当前录制JSON未声明有效IMU频率: {selected[0]}")
    if has_mag:
        return ImuFrequency(error=f'未找到三传感器所属录制的磁力计JSON基准: {source}',
                            magnetic_reference=True)
    inferred = _timestamp_rate(timestamps if timestamps is not None else [])
    if inferred.error:
        return ImuFrequency(error=f"未找到当前录制的匹配JSON；{inferred.error}: {source}")
    return inferred
