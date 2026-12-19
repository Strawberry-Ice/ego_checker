"""用户指定多设备入口：按录制证据分批，设备组合不参与会话准入。"""
import collections
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re

from ego_checker.domain.identity import _part_token_of

# 同一批多设备录制的开始时间容差：< 10s 视为同一次会话。
SESSION_START_TOLERANCE_SEC = 10.0


# 文件名中的录制时间戳前缀：设备名_序列号_YYYYMMDD_HHMMSS_...
_SESSION_STAMP = re.compile(r'_(20\d{6})_(\d{6})(?:_|$)')


def _file_session_stamp(source):
    """从采集文件名提取录制时间戳（YYYYMMDD_HHMMSS）；无则为空串.

    平铺落盘时同一设备目录共存多次录制，文件名的会话时间戳是区分归属的
    稳定依据；meta 的 files 字段只登记当前分段，不足以覆盖全部历史 part。
    """
    match = _SESSION_STAMP.search(Path(source).name)
    return f'{match.group(1)}_{match.group(2)}' if match else ''


def _declared_files(directory, data):
    """解析 meta 的 files 字段，返回该录制声明的实际文件路径集合.

    只认 `partNNNN/文件名` 形式；缺失文件不补造。
    """
    directory = Path(directory)
    out = set()
    pending = [data.get('files')]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            text = item.strip().replace('\\', '/')
            if not text or not re.match(r'[\w.\-]+/', text):
                continue
            candidate = (directory / text)
            try:
                if candidate.is_file():
                    out.add(candidate.resolve())
            except OSError:
                continue
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return out


def _parse_stamp(text):
    """解析文件名会话时间戳 YYYYMMDD_HHMMSS。"""
    value = str(text or '').strip()
    try:
        return datetime.strptime(value, '%Y%m%d_%H%M%S')
    except ValueError:
        return None


def _parse_start(text):
    """解析 recording.start_time；无效或纪元零点返回 None。"""
    value = str(text or '').strip()
    if not value:
        return None
    for fmt in ('%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S'):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if parsed.year <= 1970:
            return None
        return parsed
    return None


def _same_session_start(left, right):
    """两个开始时间是否属于同一批录制：均有效且相差 < 10s。"""
    if left is None or right is None:
        return left is None and right is None
    return abs((left - right).total_seconds()) < SESSION_START_TOLERANCE_SEC


def _sources(part):
    yield from ([Path(part['mcap'])] if part.get('mcap') else [])
    for paths in part['cameras'].values():
        yield from map(Path, paths)
    yield from map(Path, part['imu'])
    for paths in part.get('extra', {}).values():
        yield from map(Path, paths)


class SessionIndex:
    """每次发现独立缓存，只索引本次输入；保留元数据路径及全部冲突。"""
    def __init__(self, root, checkpoint=None):
        self.root = Path(root).absolute()
        self.checkpoint = checkpoint or (lambda: None)
        self.metadata = {}
        self.identities = {}
        self.owners = {}

    def meta(self, directory, only=None):
        """读取设备目录元数据；only 给出时只返回指定声明文件对应的记录.

        「多次录制平铺」拆分后每个 part 只属于一个录制，不能把同目录其它
        录制的 meta 合并进同一身份，否则会产生伪冲突。
        """
        if directory not in self.metadata:
            from ego_checker.data.discovery import _device_meta_files
            records, errors = [], []
            for path in _device_meta_files(directory):
                self.checkpoint()
                try:
                    data = json.loads(path.read_text(encoding='utf-8-sig'))
                    if not isinstance(data, dict):
                        raise ValueError('元数据必须为对象')
                    records.append((path, data))
                except (OSError, ValueError) as exc:
                    errors.append(f'{path}：元数据读取失败：{exc}')
            self.metadata[directory] = records, errors
        records, errors = self.metadata[directory]
        if only is None:
            return records, errors
        keep = {Path(p).resolve() for p in only}
        selected = [(path, data) for path, data in records if Path(path).resolve() in keep]
        missing = [f'{path}：拆分后的录制缺少对应元数据' for path in only
                   if Path(path).resolve() not in {Path(rec).resolve() for rec, _ in records}]
        if not selected:
            return records, errors
        return selected, errors + missing

    def owner(self, part):
        directory = Path(part['path']).absolute()
        if not directory.is_relative_to(self.root):
            raise ValueError(f'设备目录不在输入范围内：{directory}；输入根目录：{self.root}')
        if directory in self.owners:
            return self.owners[directory]
        fallback = directory
        # part目录属于设备；包装目录可以存在任意层级。
        while re.fullmatch(r'(part|rec|clip)_?\d+', fallback.name, re.I) and fallback != self.root:
            fallback = fallback.parent
        current = directory
        while True:
            self.checkpoint()
            records, errors = self.meta(current)
            if errors or any('device' in data for _, data in records):
                self.owners[directory] = current
                return current
            if current == self.root or current == current.parent:
                break
            current = current.parent
        self.owners[directory] = fallback
        return fallback

    def identity(self, directory, parts):
        # 「多次录制平铺」拆分出的 part 带 recording_identity.meta，
        # 只取该录制自己的 meta，缓存键也按录制区分。
        declared = sorted({Path(p['recording_identity']['meta']).resolve()
                           for p in parts
                           if isinstance(p.get('recording_identity'), dict)
                           and p['recording_identity'].get('meta')})
        cache_key = (directory, tuple(declared)) if declared else (directory, None)
        if cache_key in self.identities:
            return self.identities[cache_key]
        records, errors = self.meta(directory, only=declared or None)
        result = dict(directory=directory, parts=parts, errors=list(errors), warnings=[],
                      evidence=[], serial='', name='', uuid='', group='', start='', sn={},
                      _started=None)
        values = collections.defaultdict(set)
        for path, data in records:
            dev, rec, session = (data.get(key, {}) for key in ('device', 'recording', 'session'))
            if not all(isinstance(item, dict) for item in (dev, rec, session)):
                result['errors'].append(f'{path}：device/recording/session字段类型错误')
                continue
            sn = rec.get('sn', {})
            if not isinstance(sn, dict):
                result['errors'].append(f'{path}：recording.sn字段类型错误')
                sn = {}
            result['evidence'].append(
                f'{path}：device={json.dumps(dev, ensure_ascii=False)}；'
                f'recording={json.dumps(rec, ensure_ascii=False)}；'
                f'session={json.dumps(session, ensure_ascii=False)}')
            for key, value in (
                ('name', dev.get('name')), ('serial', dev.get('serial_number')),
                ('serial', sn.get('self_serial_number')), ('uuid', rec.get('uuid')),
                ('group', rec.get('recording_group_id')), ('group', session.get('recording_group_id')),
                ('start', rec.get('start_time')),
            ):
                if value is not None and str(value).strip():
                    values[key].add(str(value).strip())
            if sn:
                if result['sn'] and result['sn'] != sn:
                    result['errors'].append(f'{path}：主从引用元数据冲突')
                result['sn'] = sn
            # 记录设备自身的录制标识，用于区分“设备级 uuid”与跨设备会话 uuid。
            for sid_key in ('session_id', 'recording_id'):
                sid = session.get(sid_key)
                if sid is not None and str(sid).strip():
                    result.setdefault('_session_ids', set()).add(str(sid).strip())
        # Android目录名只用于设备身份；不依赖组合白名单或开始时间猜会话。
        android = re.fullmatch(r'([A-Za-z0-9]+)-(H264|MCAP)-\d{8}_\d{6}_\d{3}', directory.name, re.I)
        mcaps = [p['mcap'] for p in parts if p.get('mcap')]
        if android:
            values['serial'].add(android[1])
            # BM编号是已有采集端身份契约；明确meta名称优先，差异保留警告。
            wrist = 'WristCam-R' if android[1].upper().startswith('BM1') else (
                'WristCam-L' if android[1].upper().startswith('BM2') else '')
            if wrist and (not values['name'] or values['name'] == {'EGO'}):
                values['name'] = {wrist}
            roles = {role for part in parts for role in part['cameras']}
            if android[1].upper().startswith('AZL') and {'left_rgb', 'right_rgb', 'side_left', 'side_right'} <= roles:
                values['name'] = {'EGO-4B'}
        if mcaps:
            from mcap.reader import make_reader
            from ego_checker.data.discovery import _mcap_recording_group_id
            for source in mcaps:
                self.checkpoint()
                try:
                    with Path(source).open('rb') as stream:
                        reader = make_reader(stream)
                        summary = reader.get_summary()
                        # 无摘要不能为发现会话再完整扫描媒体；明确保留未验证边界。
                        gid = _mcap_recording_group_id(reader) if summary is not None else ''
                        if summary is None:
                            result['warnings'].append(f'{source}：MCAP无摘要，会话Metadata未验证，使用外置元数据或用户目录边界')
                        if android and not values['name'] and summary is not None:
                            from ego_checker.data.mcap import _mcap_topic_role, _is_grip_topic
                            roles = {_mcap_topic_role(ch.topic) for ch in summary.channels.values()}
                            if any(_is_grip_topic(ch.topic, summary.schemas[ch.schema_id].name
                                                 if ch.schema_id in summary.schemas else '')
                                   for ch in summary.channels.values()):
                                values['name'].add('UMI')
                            elif {'left_rgb', 'right_rgb', 'side_left', 'side_right'} <= roles:
                                values['name'].add('EGO-4B')
                            elif {'left_rgb', 'right_rgb'} <= roles:
                                values['name'].add('EGO')
                    if gid:
                        values['group'].add(gid)
                        result['evidence'].append(f'{source}：MCAP Metadata recording_group_id={gid}')
                except Exception as exc:
                    # 单个容器损坏/校验异常只告警，不升级为设备级错误：其余完好
                    # 文件仍参与会话身份确定，该文件自身在分析阶段单独判错。
                    result['warnings'].append(
                        f'{source}：MCAP会话元数据读取失败，仅该文件受影响，其余文件正常配对与分析：{exc}')
        for key, entries in values.items():
            if len(entries) > 1:
                result['errors'].append(f'{directory}：{key}元数据冲突：{sorted(entries)}')
            elif entries:
                result[key] = next(iter(entries))
        # 录制中断留下的 meta 可能 start_time=1970 或为空；此时用文件名会话时间戳
        # 作为配对参考，并保留原始值不修正。两处不一致只告警，不改写。
        stamps = {p['recording_identity'].get('stamp_started')
                  for p in parts
                  if isinstance(p.get('recording_identity'), dict)
                  and p['recording_identity'].get('stamp_started')}
        if len(stamps) == 1:
            result['_stamp_started'] = next(iter(stamps))
        parsed = _parse_start(result.get('start'))
        if parsed is None and result.get('_stamp_started'):
            result['warnings'].append(
                f'{directory}：recording.start_time 无效或缺失，'
                f'按文件名时间戳 {result["_stamp_started"]:%Y-%m-%dT%H:%M:%S} 参与会话配对')
        elif parsed and result.get('_stamp_started') and not _same_session_start(
                parsed, result['_stamp_started']):
            result['warnings'].append(
                f'{directory}：recording.start_time 与文件名时间戳相差 '
                f'{abs((parsed - result["_stamp_started"]).total_seconds()):.1f}s，按元数据为准')
        package = re.fullmatch(r'(.+)_([A-Za-z0-9]+)_\d{8}_\d{6}(?:_\d{3})?', directory.name)
        if not result['serial'] and package:
            result['serial'] = package[2]
        if not result['serial']:
            result['serial'] = directory.name
            result['warnings'].append(f'{directory}：缺少序列号，以设备目录作为本次设备标识')
        if not result['name']:
            # 保留未知设备名，通用相机与传感器仍按设备隔离。
            result['name'] = directory.name.split('_')[0]
        prefix = directory.name.split('_')[0]
        if prefix.startswith('WristCam-') and prefix != result['name']:
            result['warnings'].append(f'{directory}：目录角色{prefix}与元数据{result["name"]}不一致，使用元数据')
        self.identities[cache_key] = result
        return result


def _session_reference_start(devices):
    """会话参考开始时间：优先主设备，其次任一有效时间；格式 YYYY-MM-DDTHH:MM:SS.

    主设备是不被其它设备以 master_sn 引用的那一台；时间无效时退到文件名时间戳。
    """
    references = {(d.get('sn') or {}).get('master_sn') for d in devices}
    ordered = sorted(devices, key=lambda d: (
        1 if d.get('serial') in references and d.get('serial') else 0,
        str(d.get('serial') or '')))
    for device in ordered:
        moment = _parse_start(device.get('start')) or device.get('_stamp_started')
        if moment and moment.year > 1970:
            return moment.strftime('%Y-%m-%dT%H:%M:%S')
    return ''


def _group_error(devices):
    errors = [error for device in devices for error in device['errors']]
    serials = [device['serial'] for device in devices]
    if len(set(serials)) != len(serials):
        errors.append('同一会话设备标识重复，可能包含多批录制，不能按目录强行合并')
    for key in ('group', 'uuid'):
        if key == 'uuid':
            # 设备级 uuid 只标识单台设备，不构成跨设备会话冲突。
            present = {device['uuid'] for device in devices
                       if device['uuid'] and not _device_scoped_id(device, device['uuid'])}
        else:
            present = {device[key] for device in devices if device[key]}
        if len(present) > 1:
            errors.append(f'同一会话{key}冲突')
    for device in devices:
        links = device['sn']
        master = links.get('master_sn')
        refs = [v for k, v in links.items() if k.startswith('slave_') and k.endswith('_sn') and v]
        # 主设备把 master_sn 写为自身属于元数据表述瑕疵，不改变设备本身是主设备这一事实：
        # 降级为警告，仍保留原始值供报告展示。
        if master and master != device['serial'] and master not in serials:
            errors.append(f'{device["directory"]}：主设备引用不在本会话内：{master}')
        if any(ref not in serials or ref == device['serial'] for ref in refs):
            errors.append(f'{device["directory"]}：从设备引用不完整或冲突：{refs}')
    return errors


def _related_by_master(devices):
    """同批设备之间是否存在明确主从关系.

    满足任一即可：某台设备的 master_sn 指向本组内另一台设备的序列号；
    或全部设备声明同一个主设备序列号。
    """
    serials = {device.get('serial') for device in devices if device.get('serial')}
    if len(serials) < 2:
        return False
    masters = set()
    for device in devices:
        master = (device.get('sn') or {}).get('master_sn')
        if not master:
            continue
        masters.add(master)
        if master != device.get('serial') and master in serials:
            return True
    return len(masters) == 1


def _cluster_sessions(devices):
    """按开始时间相距 < 10s 聚簇；超出阈值则各自成会话.

    主从关系不作为合并的必要条件：缺失时不阻断配对，仅由元数据校验单独报告。
    """
    ordered = sorted(devices,
                     key=lambda d: (d.get('_started') is None, d.get('_started') or 0,
                                    str(d.get('serial') or '')))
    clusters = []
    for device in ordered:
        placed = False
        for cluster in clusters:
            if _same_session_start(cluster[0].get('_started'), device.get('_started')):
                cluster.append(device)
                placed = True
                break
        if not placed:
            clusters.append([device])
    return clusters


def _device_scoped_id(device, value):
    """设备级标识（等于自身目录名或 session_id/recording_id）不是跨设备会话键.

    部分录制栈把每台设备自己的录制标识写进 recording.uuid，它只标识单台设备
    的这次录制，不能据此把同批设备拆成不同会话。
    """
    if not value:
        return False
    if value == device['directory'].name:
        return True
    return value in (device.get('_session_ids') or set())


def _group_warnings(devices):
    """不影响会话成立的元数据表述问题，单独作为告警保留."""
    warnings = []
    for device in devices:
        master = (device.get('sn') or {}).get('master_sn')
        if master and master == device.get('serial'):
            warnings.append(
                f'{device["directory"]}：元数据将主设备自身写为 master_sn={master}；'
                '按主设备处理，原始值未修改')
    return warnings


def _declared_recording_owners(recordings):
    """声明文件 → 录制列表；同一文件被多份 meta 声明时保留全部，不静默择一."""
    owners = collections.defaultdict(list)
    for recording in recordings:
        for path in recording['declared']:
            if recording not in owners[path]:
                owners[path].append(recording)
    return owners


def _recording_device_prefix(recording):
    """文件名中的设备前缀（设备名_序列号_）；缺少设备身份时为空."""
    name = recording.get('name') or ''
    serial = recording.get('serial') or ''
    return f'{name}_{serial}_' if name and serial else ''


def _recording_of_source(source, recordings, declared_owners):
    """单个来源文件的所属录制；无法唯一判定时返回 None.

    同一平铺目录可以并存多台设备，两台设备同秒开始会得到相同的录制时间戳，
    所以归属不能只看时间戳：先认 meta files 声明，再按文件名设备前缀加时间戳，
    最后仅在时间戳只对应一台设备时采用。任一环节不唯一都保留原分组。
    """
    resolved = _resolved_or_none(source)
    declared = declared_owners.get(resolved) if resolved is not None else None
    if declared and len(declared) == 1:
        return declared[0]
    stamp = _file_session_stamp(source)
    name = Path(source).name
    device_matches = [rec for rec in recordings
                      if _recording_device_prefix(rec)
                      and name.startswith(_recording_device_prefix(rec))]
    if device_matches:
        matched = [rec for rec in device_matches if stamp and rec['stamp'] == stamp]
        return matched[0] if len(matched) == 1 else None
    same_stamp = [rec for rec in recordings if stamp and rec['stamp'] == stamp]
    return same_stamp[0] if len(same_stamp) == 1 else None


def split_flat_recordings(root, parts, index=None, *, checkpoint=None):
    """「多次录制平铺」：同一设备目录并存多次录制时按录制归属拆分.

    归属依据：meta 的 files 声明优先，其次文件名中的设备前缀与录制时间戳
    （设备名_序列号_YYYYMMDD_HHMMSS_*）。同一平铺目录可并存多台设备，仅按时间戳
    归属会在两台设备同秒开始时互相覆盖，因此设备身份必须参与判定。meta 的 files
    字段只登记录制当时的分段，不能覆盖全部历史 part；仍无法唯一判定的文件保留原
    分组，不静默丢弃。
    """
    index = index or SessionIndex(root, checkpoint)
    by_directory = collections.defaultdict(list)
    for part in parts:
        by_directory[index.owner(part)].append(part)

    output = []
    for directory, local_parts in by_directory.items():
        records, _errors = index.meta(directory)
        recordings = []
        for path, data in records:
            recording = data.get('recording') if isinstance(data.get('recording'), dict) else {}
            started = str(recording.get('start_time') or '').strip()
            stamp = ''
            match = re.search(r'_(20\d{6})_(\d{6})', Path(path).stem)
            if match:
                stamp = f'{match.group(1)}_{match.group(2)}'
            if not stamp:
                continue
            device = data.get('device') if isinstance(data.get('device'), dict) else {}
            recordings.append(dict(
                path=path, uuid=str(recording.get('uuid') or '').strip(),
                start=started, started=_parse_start(started),
                stamp_started=_parse_stamp(stamp),
                name=str(device.get('name') or '').strip(),
                serial=str(device.get('serial_number') or '').strip(),
                stamp=stamp,
                declared=_declared_files(directory, data)))
        if len(recordings) <= 1:
            output.extend(local_parts)
            continue
        by_path = {recording['path']: recording for recording in recordings}
        declared_owners = _declared_recording_owners(recordings)
        owner_cache = {}

        def owner_of(source):
            key = str(source)
            if key not in owner_cache:
                owner_cache[key] = _recording_of_source(source, recordings, declared_owners)
            return owner_cache[key]

        for part in local_parts:
            index.checkpoint()
            buckets = collections.defaultdict(lambda: dict(cameras={}, imu=[], extra={}))
            unknown = False
            sources = [(('cameras', role), f) for role, files in (part.get('cameras') or {}).items()
                       for f in files]
            sources += [(('imu', None), f) for f in part.get('imu') or []]
            sources += [(('extra', key), f) for key, files in (part.get('extra') or {}).items()
                        for f in files]
            mcap = part.get('mcap')
            if mcap is not None:
                sources.append((('mcap', None), mcap))
            for (kind, key), source in sources:
                recording = owner_of(source)
                if recording is None:
                    unknown = True
                    continue
                bucket = buckets[recording['path']]
                if kind == 'cameras':
                    bucket['cameras'].setdefault(key, []).append(source)
                elif kind == 'imu':
                    bucket['imu'].append(source)
                elif kind == 'mcap':
                    bucket['mcap'] = source
                else:
                    bucket['extra'].setdefault(key, []).append(source)
            if unknown:
                # 存在无法判定归属的文件：保留原 part，避免把混合来源当成单个录制。
                output.append(part)
                continue
            for meta_path in sorted(buckets, key=str):
                content = buckets[meta_path]
                if not content['cameras'] and not content['imu'] and not content['extra'] \
                        and content.get('mcap') is None:
                    continue
                recording = by_path[meta_path]
                clone = dict(part)
                clone['cameras'] = content['cameras']
                clone['imu'] = content['imu']
                clone['extra'] = content['extra']
                if 'mcap' in part:
                    clone['mcap'] = content.get('mcap')
                if part.get('mcaps'):
                    # 多设备 MCAP 会话按录制归属裁剪，避免带上其它录制的文件。
                    kept = [m for m in part['mcaps'] if owner_of(m) is recording]
                    clone['mcaps'] = kept
                if part.get('camera_entries'):
                    clone['camera_entries'] = [
                        (role, [f for f in files if owner_of(f) is recording])
                        for role, files in part['camera_entries']
                        if any(owner_of(f) is recording for f in files)]
                clone['recording_identity'] = dict(
                    uuid=recording['uuid'], start=recording['start'],
                    started=recording['started'], meta=recording['path'],
                    device=recording['name'], serial=recording['serial'],
                    stamp=recording['stamp'],
                    stamp_started=recording['stamp_started'])
                output.append(clone)
    return output


def annotate_single_flat_sessions(root, parts, *, checkpoint=None):
    """单设备平铺：为拆分出的录制附会话身份，供按会话出报告与边界配对。

    只依据 meta 的 recording.start_time（无效时退到文件名时间戳），不改动
    原始时间戳；无法唯一确定录制的分段不附身份，保留原分组。
    """
    index = SessionIndex(root, checkpoint)
    for part in parts:
        if part.get('session_info'):
            continue
        identity = part.get('recording_identity')
        if isinstance(identity, dict) and identity.get('meta'):
            meta_path = Path(identity['meta'])
            started = identity.get('started') or identity.get('stamp_started')
        else:
            directory = index.owner(part)
            records, _errors = index.meta(directory)
            if len(records) != 1:
                continue
            meta_path, data = records[0]
            recording = data.get('recording') if isinstance(data.get('recording'), dict) else {}
            started = _parse_start(recording.get('start_time'))
        if started is None:
            continue
        part['session_info'] = dict(
            id=f'{index.root}|recording|{meta_path}',
            basis='单设备平铺：按文件名录制时间戳归属',
            evidence=[str(meta_path)],
            warnings=[],
            session_start=started.strftime('%Y-%m-%dT%H:%M:%S'))
    # 平铺拆分出的同号分段不能共用 Part 输出名，否则截图/SEI 会覆盖另一会话。
    counts = collections.Counter(p['name'] for p in parts)
    for part in parts:
        if counts[part['name']] <= 1:
            continue
        identity = part.get('recording_identity') or {}
        started = _parse_start((part.get('session_info') or {}).get('session_start'))
        if started is None:
            started = identity.get('started') or identity.get('stamp_started')
        suffix = (started.strftime('%Y%m%d_%H%M%S') if started is not None
                  else hashlib.sha256(
                      '|'.join(map(str, _sources_resolved(part))).encode()).hexdigest()[:12])
        part['name'] = f'{part["path"].name}_{suffix}_{part["name"]}'
    final = collections.Counter(p['name'] for p in parts)
    for part in parts:
        if final[part['name']] > 1:
            key = (str((part.get('session_info') or {}).get('id', '')) + '|'
                   + '|'.join(map(str, _sources(part))))
            part['name'] += '_' + hashlib.sha256(key.encode()).hexdigest()[:12]
    return parts


def _sources_resolved(part):
    resolved = []
    for source in _sources(part):
        try:
            resolved.append(Path(source).resolve())
        except OSError:
            continue
    return resolved


def _resolved_or_none(source):
    try:
        return Path(source).resolve()
    except OSError:
        return None


def group_explicit_sessions(root, parts, *, checkpoint=None, pairing_level='meta'):
    """多设备会话分组。

    pairing_level='meta'（默认）：按 UUID/录制组ID/开始时间/主从引用校验配对；
    pairing_level='parent'：直接按设备父目录组合，不校验 UUID、开始时间与主从引用，
    这些差异仅作告警保留，不阻断配对。
    """
    parent_only = pairing_level == 'parent'
    index = SessionIndex(root, checkpoint)
    owned = collections.defaultdict(list)
    for part in parts:
        index.checkpoint()
        owned[index.owner(part)].append(part)
    parents = collections.defaultdict(list)
    for directory, local_parts in owned.items():
        parent = root if directory == root else directory.parent
        # 「多次录制平铺」拆分后，同一设备目录会产出多个录制；每个录制单独成身份，
        # 分别参与本父目录下的多设备配对，不能合并成一台设备。
        recordings = collections.defaultdict(list)
        unassigned = []
        for part in local_parts:
            identity = part.get('recording_identity')
            if isinstance(identity, dict) and identity.get('meta'):
                recordings[str(identity['meta'])].append(part)
            else:
                unassigned.append(part)
        if not recordings:
            parents[parent].append(index.identity(directory, local_parts))
            continue
        if unassigned:
            parents[parent].append(index.identity(directory, unassigned))
        for _meta, items in sorted(recordings.items()):
            parents[parent].append(index.identity(directory, items))

    groups = []
    for parent, devices in sorted(parents.items()):
        records, meta_errors = index.meta(parent)
        for device in devices:
            device['errors'].extend(meta_errors)
        if parent_only:
            # 父目录配对：同一父目录下全部设备直接组合为一个会话，
            # 不做会话清单/开始时间聚簇/UUID 分桶，校验差异在输出阶段仅作告警。
            groups.append((parent, 'parent', str(parent), devices, False))
            continue
        mapped = [data['devices'] for _, data in records if isinstance(data.get('devices'), list)]
        if mapped:
            claimed = []
            mapping_errors = list(meta_errors)
            for entry in mapped[0]:
                relative = entry.get('recording_directory') if isinstance(entry, dict) else None
                if not relative:
                    mapping_errors.append('会话清单缺少 recording_directory')
                    continue
                path = (parent / str(relative)).resolve()
                if parent.resolve() not in path.parents:
                    mapping_errors.append('会话清单设备路径超出会话目录')
                elif path not in [d['directory'].resolve() for d in devices]:
                    mapping_errors.append(f'会话清单缺少设备数据：{path}')
                claimed.append(path)
            if len(set(claimed)) != len(claimed):
                mapping_errors.append('会话清单重复声明设备目录')
            if len(mapped) > 1 and any(items != mapped[0] for items in mapped[1:]):
                mapping_errors.append('多个会话清单映射冲突')
            selected = [d for d in devices if d['directory'].resolve() in claimed]
            unlisted = [d for d in devices if d['directory'].resolve() not in claimed]
            if not selected:
                selected, unlisted = devices, []
                mapping_errors.append('会话清单没有匹配任何设备')
            for device in selected:
                device['errors'].extend(mapping_errors)
            groups.append((parent, 'manifest', str(parent), selected, False))
            devices = unlisted
        # 同父目录 + 开始时间 < 10s 聚簇优先：先按时间聚簇，仅当簇内存在真正
        # 共享且互不相同的会话标识（group/跨设备 uuid）时才按标识拆分。设备级
        # uuid（等于自身目录名或 session_id/recording_id）不是跨设备会话键，
        # 不阻断同批设备按父目录与时间合并；开始时间超出阈值仍各自成会话。
        for device in devices:
            # 配对时间：优先 recording.start_time；无效时退到文件名会话时间戳。
            device['_started'] = _parse_start(device.get('start')) or device.get('_stamp_started')
        has_ids = any(d['group'] or (d['uuid'] and not _device_scoped_id(d, d['uuid']))
                      for d in devices)
        buckets = collections.OrderedDict()

        def add_bucket(key, members, order):
            # 单设备或键重复时追加时间/序号后缀，避免覆盖 earlier 簇。
            if len(members) == 1 or key in buckets:
                started = members[0].get('_started')
                stamp = started.isoformat() if started else 'unknown'
                key = (key[0], f'{key[1]}|{stamp}|{order}')
            buckets[key] = members

        for order, cluster in enumerate(_cluster_sessions(devices)):
            # 簇内按会话标识归桶：group 优先，其次跨设备 uuid；设备级 uuid 与
            # 无标识设备归入父目录桶。仅当整簇归入同一桶才合并；标识冲突或
            # 有/无会话标识混合时各自成组，不猜配。
            sub = collections.OrderedDict()
            for device in cluster:
                if device.get('group'):
                    key = ('group', device['group'])
                elif device.get('uuid') and not _device_scoped_id(device, device['uuid']):
                    key = ('uuid', device['uuid'])
                else:
                    key = ('directory', str(parent))
                sub.setdefault(key, []).append(device)
            for key, members in sub.items():
                add_bucket(key, members, order)
        for (kind, value), members in buckets.items():
            groups.append((parent, kind, value, members, has_ids and kind == 'directory'))

    output = []
    for parent, kind, value, devices, partial_id in groups:
        index.checkpoint()
        from ego_checker.data.discovery import _device_session_order
        devices = sorted(devices, key=lambda d: (_device_session_order(d['name']), d['name'], d['serial']))
        if kind == 'parent':
            # 父目录配对：UUID/开始时间/主从引用等校验差异不阻断配对，仅降级为告警。
            errors = []
            warnings = [w for device in devices for w in device['warnings']]
            warnings.extend(_group_warnings(devices))
            warnings.extend(_group_error(devices))
            warnings.append('父目录配对：按设备父目录直接组合，未校验 UUID/开始时间/主从引用；'
                            '以上差异仅作告警，不阻断配对')
        else:
            errors = _group_error(devices)
            warnings = [w for device in devices for w in device['warnings']]
            warnings.extend(_group_warnings(devices))
            if partial_id:
                errors.append('部分设备缺少会话标识，不能与同级已标识会话或其它未标识设备猜配')
            if kind == 'directory':
                warnings.append('缺少共同会话ID，按用户指定的设备父目录组合；录制身份未完全验证')
            starts = [d['start'] for d in devices]
            if len(set(s for s in starts if s)) > 1:
                warnings.append('开始时间冲突：保留各设备原始时间，不修正时间戳')
            if any(not s for s in starts):
                warnings.append('部分设备缺少 recording.start_time，开始时间一致性未验证')
        session_id = f'{parent}|{kind}|{value}'
        info = dict(id=session_id, basis=f'用户选择多设备；{kind}={value}',
                    evidence=[e for d in devices for e in d['evidence']], warnings=warnings,
                    session_start=_session_reference_start(devices))
        names = collections.Counter(d['name'] for d in devices)
        by_part = collections.defaultdict(list)
        for device in devices:
            device['key'] = (f'{device["name"]}[{device["serial"]}]'
                             if names[device['name']] > 1 else device['name'])
            for part in device['parts']:
                token = _part_token_of(part) or 'part1'
                # 数字编号相同即同一Part，不受前导零位数影响。
                m = re.fullmatch(r'(part|rec|clip)(\d+)', token, re.I)
                number = (m[1].lower(), int(m[2])) if m else (token, 0)
                by_part[number].append((device, part, token))
        for number, members in sorted(by_part.items()):
            token = members[0][2]
            # 同号分段若来自同一设备的多个录制，按录制拆成独立分组；
            # 跨设备配对仍由 uuid 分桶保证，不受此拆分影响。
            # 同号分段若来自同一设备的多个录制，按录制拆成独立分组；
            # 跨设备配对仍由 uuid 分桶保证，不受此拆分影响。
            # 仅当确实存在录制标识时才拆分，普通目录按原有口径合并。
            per_recording = collections.OrderedDict()
            for item in members:
                device, part, _ = item
                stamp = (part.get('recording_identity') or {}).get('stamp') or ''
                per_recording.setdefault((device['serial'], stamp), []).append(item)
            split_by_recording = (
                any(stamp for _serial, stamp in per_recording)
                and len(per_recording) > len({device['serial'] for device, _, _ in members}))
            groups_to_emit = list(per_recording.values()) if split_by_recording else [members]
            for entries in groups_to_emit:
                if len(devices) == 1:
                    single_errors = errors + ([f'{token}：同设备同分段存在多个来源组'] if len(entries) > 1 else [])
                    for device, original, _ in entries:
                        part = dict(original, session_info=dict(info, warnings=warnings + [
                            '多设备输入中未找到同批次其它设备，保留为单设备记录；不能据此证明设备齐全']))
                        part['session_error'] = '；'.join(single_errors)
                        output.append(part)
                    continue
                local_errors = list(errors)
                owners = [device['serial'] for device, _, _ in entries]
                if len(owners) != len(set(owners)):
                    local_errors.append(f'{token}：同设备同分段存在多个来源组')
                missing = [d['serial'] for d in devices if d['serial'] not in owners]
                if missing:
                    local_errors.append(f'{token}：缺少设备分段：{missing}')
                merged = dict(name=token, path=parent, cameras={}, camera_entries=[], imu=[],
                              extra={'audio': [], 'grip': []}, mcap=None, mcaps=[], _multi_device=True,
                              device_dirs=[d['directory'] for d in devices], device_name_by_source={},
                              session_info=info, session_error='；'.join(local_errors), jd_sources=[])
                for device, part, _ in entries:
                    # 保留录制归属，供平铺模式下区分同 part 号的不同录制。
                    if part.get('recording_identity') and 'recording_identity' not in merged:
                        merged['recording_identity'] = part['recording_identity']
                    for role, files in part['cameras'].items():
                        merged['cameras'].setdefault(role, []).extend(files)
                        merged['camera_entries'].append((role, list(files)))
                    merged['imu'].extend(part['imu'])
                    for key, files in part.get('extra', {}).items():
                        merged['extra'].setdefault(key, []).extend(files)
                    # 多设备 MCAP 会话包含每台设备各自的容器，逐一并入而不是只取首个。
                    device_mcaps = list(part.get('mcaps') or ())
                    if part.get('mcap') and part['mcap'] not in device_mcaps:
                        device_mcaps.insert(0, part['mcap'])
                    for source in device_mcaps:
                        if source not in merged['mcaps']:
                            merged['mcaps'].append(source)
                        merged['mcap'] = merged['mcap'] or source
                    if part.get('jd'):
                        from ego_checker.data.jd import CAMERA_ROLES
                        if set(part['cameras']) != set(CAMERA_ROLES.values()):
                            merged['session_error'] += ' JD数据组缺少四路相机文件'
                        merged['jd_sources'].extend(_sources(part))
                    for source in _sources(part):
                        merged['device_name_by_source'][source] = device['key']
                output.append(merged)
    # 批量会话不能共用Part输出名，否则截图/SEI会覆盖另一会话。
    counts = collections.Counter(p['name'] for p in output)
    for part in output:
        if counts[part['name']] > 1:
            key = part['session_info']['id'] + '|' + str(part['path'])
            # 平铺落盘时同一目录下多个录制共用 part 名，需按录制时间戳区分。
            identity = part.get('recording_identity') or {}
            if identity.get('stamp'):
                key += '|' + str(identity['stamp'])
            if not part.get('_multi_device'):
                key += '|' + '|'.join(map(str, _sources(part)))
            # 同名分段用会话开始时间区分：优先主设备记录的开始时间，
            # 缺失时退回文件名时间戳；两者都没有才使用哈希，保证名称仍唯一。
            started = _parse_start((part.get('session_info') or {}).get('session_start'))
            if started is None:
                started = identity.get('started') or identity.get('stamp_started')
            suffix = (started.strftime('%Y%m%d_%H%M%S') if started is not None
                      else hashlib.sha256(key.encode()).hexdigest()[:12])
            part['name'] = f'{part["path"].name}_{suffix}_{part["name"]}'
    # 同一会话内同 part 号、同开始时间仍可能重名；此时追加哈希确保名称唯一，
    # 避免 SEI/截图输出目录互相覆盖。
    final = collections.Counter(p['name'] for p in output)
    for part in output:
        if final[part['name']] > 1:
            key = part['session_info']['id'] + '|' + str(part['path'])
            identity = part.get('recording_identity') or {}
            if identity.get('stamp'):
                key += '|' + str(identity['stamp'])
            key += '|' + '|'.join(map(str, _sources(part)))
            part['name'] = (f'{part["name"]}_'
                            f'{hashlib.sha256(key.encode()).hexdigest()[:12]}')
    return output
