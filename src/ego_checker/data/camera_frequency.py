"""Camera boundary periods come exclusively from recording configuration."""
import json
import math
from pathlib import Path
import re

from ego_checker.data.imu_frequency import (
    ImuFrequency, _ancestor_directories, _metadata_groups, _positive_number)


STREAMS = {
    'left_rgb': ('color_left', 'left_rgb'),
    'right_rgb': ('color_right', 'right_rgb'),
    'side_left': ('color_left_side', 'color_side_left', 'side_left'),
    'side_right': ('color_right_side', 'color_side_right', 'side_right'),
    'wrist_left': ('color',), 'wrist_right': ('color',),
    'color_rgb': ('color', 'color_camera'),
    'depth': ('depth',), 'depth_rgb': ('color', 'depth_rgb'),
    'up_rgb': ('color_up', 'up_rgb'),
}


def _media_stem(name):
    return re.sub(r'_(pts|sei|frames|field1)$', '', Path(name).stem, flags=re.I)


def resolve_camera_frequency(source, role, cache=None):
    source = Path(source)
    cache = {} if cache is None else cache
    role = role.split('__', 1)[0]
    if source.suffix.lower() == ".mcap":
        try:
            from ego_checker.data.mcap_metadata import read_mcap_metadata
            data, provenance = read_mcap_metadata(source)
        except (OSError, ValueError, TypeError) as exc:
            return ImuFrequency(error=f"MCAP相机元数据读取失败: {source}: {exc}")
        streams = data.get("streams", {}) if isinstance(data, dict) else {}
        matches = []
        for name in STREAMS.get(role, (role,)):
            profile = streams.get(name) if isinstance(streams, dict) else None
            if not isinstance(profile, dict) or profile.get("enabled") is False:
                continue
            rate = _positive_number(profile.get("fps"))
            if rate is not None:
                matches.append((rate, f"{provenance}: streams.{name}.fps"))
        if len(matches) == 1:
            return ImuFrequency(*matches[0])
        if len(matches) > 1:
            return ImuFrequency(error="MCAP相机配置来源不唯一: " + " / ".join(x[1] for x in matches))
    for directory in _ancestor_directories(source):
        group_key = ('groups', directory)
        if group_key not in cache:
            cache[group_key] = _metadata_groups(directory)
        for files in cache[group_key]:
            matches = []
            for path in files:
                identity_match = source.name.startswith(path.stem[len('meta_'):] + '_')
                key = ('json', path)
                if key not in cache:
                    try:
                        cache[key] = json.loads(path.read_text(encoding='utf-8-sig'))
                    except (OSError, ValueError) as exc:
                        cache[key] = str(exc)
                data = cache[key]
                if not isinstance(data, dict):
                    if identity_match:
                        return ImuFrequency(error=f'相机元数据无效: {path}: {data}')
                    continue
                streams = data.get('streams', {})
                if not isinstance(streams, dict):
                    continue
                for name, profile in streams.items():
                    if not isinstance(profile, dict) or name == 'imu':
                        continue
                    declared = [profile.get('file', '')] + [
                        segment.get('file', '') for segment in profile.get('segments', [])
                        if isinstance(segment, dict)]
                    file_match = any(value and _media_stem(value) == _media_stem(source.name)
                                     for value in declared)
                    role_match = name in STREAMS.get(role, (role,))
                    # A container can be declared by several camera profiles;
                    # the MCAP filename alone cannot select one of its streams.
                    if ((file_match and (source.suffix.lower() != '.mcap' or role_match))
                            or (identity_match and role_match)):
                        rate = _positive_number(profile.get('fps'))
                        if rate is None or not math.isfinite(1_000_000.0 / rate):
                            return ImuFrequency(error=f'相机配置帧率无效: {path}: streams.{name}.fps')
                        matches.append((rate, f'{path}: streams.{name}.fps'))
            if matches:
                if len(matches) != 1:
                    return ImuFrequency(error='相机配置来源不唯一: ' + ' / '.join(s for _, s in matches))
                return ImuFrequency(*matches[0])
    return ImuFrequency(error=f'未找到本相机的配置帧率: {source} ({role})')
