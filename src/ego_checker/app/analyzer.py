"""app.analyzer 的实现。"""
import collections
import json
import math
import re
import ego_checker.app.audio as audio_validation
from pathlib import Path
from time import perf_counter
from typing import Dict, List, Optional, Tuple
from ego_checker.analysis.audio import audio_cover_end_us, check_video_coverage
from ego_checker.analysis.context import apply_cam_segment_context, apply_imu_segment_context
from ego_checker.analysis.timing import _adaptive_cam_sync_ms_single, _adaptive_imu_sync_ms, _adaptive_rate_threshold_ms, check_cam_sync, check_frame_count, check_grip_sync, check_imu_drop_sources, check_imu_groups_diff, check_imu_sync, check_interval, check_rgb_drop, check_row_align, expected_interval_us
from ego_checker.data.csv_readers import _read_frames_csv, normalize_ts, read_csv_timestamps, read_imu_timestamps, imu_source_sequences, SourceRowIndex
from ego_checker.data import crypto
from ego_checker.data.discovery import ROLE_LABELS, _device_meta_files, _firmware_from_meta, _imu_device_name, _session_device_keys, _session_firmware_summary, _session_role_key, discover_parts
from ego_checker.data.camera_frequency import resolve_camera_frequency
from ego_checker.data.imu_frequency import resolve_imu_frequency
from ego_checker.analysis.imu_frequency import audit_magnetic_frequency
from ego_checker.data.grip_frequency import resolve_grip_frequency
from ego_checker.data.meta_integrity import (MetaIssue, _parse_iso_us,
                                             _timezone_offset_us,
                                             check_container_meta,
                                             check_device_metas,
                                             identify_product,
                                             is_flat_mcap_meta,
                                             select_recording_meta)
from ego_checker.data.video_validation import RecordingEdgeCheck, validate_device_media
from ego_checker.domain.constants import AUDIO_VIDEO_COVER_TOLERANCE_US, CAM_SYNC_THRESHOLD_US, FRAMES_SUFFIX, IMU_DROP_MULTIPLIER, IMU_SYNC_THRESHOLD_US, INTERVAL_WAVE_MS, MIN_VALID_TS, PRESENTATION_COL, RECORDING_VIDEO_EDGE_TOLERANCE_US, RGB_DROP_MULTIPLIER, ROW_ALIGN_THRESHOLD_US, US_PER_MS
from ego_checker.domain.models import (AbnormalFrame, CameraData, DropResult,
                                       FrameCountResult, IntervalResult,
                                       PartResult, RecordingCoverCheck, RowAlignResult, SyncResult)
from ego_checker.data.mcap import (basis_file_token,
                                   save_mcap_stream_field1_csv,
                                   save_mcap_stream_timestamp_csv)
from ego_checker.analysis.timing import _cam_sync_pair_groups, _cam_sync_by_pairs, _depth_sync_threshold_us
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.runtime.errors import describe_exception
from ego_checker.app.analysis_log import event, input_plan, part_progress, stage
from ego_checker.app.parallel import AnalysisWorkerError, PartAnalyzer


def _source_row_map(timestamps, rows) -> SourceRowIndex:
    return SourceRowIndex(timestamps, rows)


def _resolved_path_text(path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


_META_INTEGRITY_CACHE: Dict[Tuple, List] = {}
_MEDIA_CHECK_CACHE: Dict[Tuple[str, Tuple[str, ...]], Tuple[List, List]] = {}


def _check_step(log, part_name: str, step: str, fn):
    """执行一个检查子步骤，并记录开始与耗时日志。

    长尾阶段的检查没有独立日志点时，进程一旦卡在源盘读取上，日志看起来会
    停在上一阶段；逐步骤打点用于把停滞定位到具体检查项。耗时只用于诊断，
    不参与任何判定。
    """
    event(log, '检查进度', part=part_name, step=step)
    started = perf_counter()
    try:
        return fn()
    finally:
        event(log, '检查耗时', part=part_name, step=step,
              elapsed_s=f'{perf_counter() - started:.3f}')


def _absolute_drop_threshold_us(opt: Dict, key: str) -> Optional[float]:
    """仅固定输入模式读取绝对丢帧阈值(ms)并换算为µs；自适应模式返回None."""
    if opt.get("adaptive_thresholds", False):
        return None
    value = opt.get(key)
    if value is None or value == "":
        return None
    try:
        threshold_ms = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(threshold_ms) or threshold_ms <= 0:
        return None
    return threshold_ms * US_PER_MS


def _canonical_meta(data: Dict) -> str:
    """元数据稳定序列化，用于比较顶层 meta 与 MCAP 内嵌副本."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, default=str,
                      separators=(',', ':'))


def _meta_product(data: Dict) -> str:
    device = data.get('device') if isinstance(data.get('device'), dict) else {}
    return identify_product(device.get('name')) or 'UNKNOWN'


def _device_dir_for_source(source, dirs) -> Path:
    """MCAP 所属设备目录：取包含该 source 的候选目录."""
    path = Path(source)
    for directory in dirs:
        try:
            if path.resolve().is_relative_to(Path(directory).resolve()):
                return Path(directory)
        except (OSError, ValueError):
            continue
    return Path(dirs[0]) if dirs else path.parent


def _recording_identity(part: Dict) -> Dict:
    """本次录制的会话标识；缺失时返回空字典."""
    identity = part.get('recording_identity')
    return identity if isinstance(identity, dict) else {}


def _recording_start_text(identity: Dict) -> str:
    started = identity.get('start') or identity.get('started')
    if hasattr(started, 'isoformat'):
        started = started.isoformat()
    return str(started or '').strip()


def _attach_meta_integrity(res: PartResult, part: Dict, opt: Dict) -> None:
    """meta 完整性/准确性检测（独立检查，默认开启）；异常不中断分析.

    - 顶层 meta 只检查本次录制；平铺 MCAP 走容器级结构检查。
    - 内嵌 meta 校验可读性，并与顶层 meta 比较；计数核对由整次录制汇总阶段执行。
    """
    if not opt.get("meta_check", True):
        return
    dirs = list(part.get("device_dirs") or []) or [
        part["path"], Path(part["path"]).parent]
    identity = _recording_identity(part)
    recording_uuid = str(identity.get("uuid") or "").strip()
    recording_stamp = str(identity.get("stamp") or "").strip()
    recording_start = _recording_start_text(identity)

    seen = set()
    try:
        for d in dirs:
            key = (str(Path(d)), recording_uuid, recording_start, recording_stamp)
            if key in seen:
                continue
            seen.add(key)
            if key not in _META_INTEGRITY_CACHE:
                _META_INTEGRITY_CACHE[key] = check_device_metas(
                    Path(d),
                    recording_uuid=recording_uuid or None,
                    recording_start=recording_start or None,
                    recording_stamp=recording_stamp or None)
            res.meta_integrity.extend(_META_INTEGRITY_CACHE[key])
    except (AnalysisStopped, MemoryError):
        raise
    except Exception:  # noqa: BLE001 - 检测自身异常降级，不中断分析
        pass

    mcap_sources = [Path(path) for path in part.get("mcaps", [])]
    if part.get("mcap"):
        mcap = Path(part["mcap"])
        if mcap not in mcap_sources:
            mcap_sources.insert(0, mcap)
    for source in mcap_sources:
        try:
            from ego_checker.data.mcap_metadata import read_mcap_metadata
            metadata, provenance = read_mcap_metadata(source)
            if not metadata:
                continue
            directory = _device_dir_for_source(source, dirs)
            top_path, top_data = select_recording_meta(
                directory, recording_uuid or None, recording_start or None,
                recording_stamp or None)
            if top_data is None:
                # 单 MCAP 输入常见：part 目录本身没有 meta，换设备目录再找。
                for candidate in dirs:
                    if str(Path(candidate)) == str(directory):
                        continue
                    top_path, top_data = select_recording_meta(
                        candidate, recording_uuid or None,
                        recording_start or None, recording_stamp or None)
                    if top_data is not None:
                        directory = Path(candidate)
                        break
            product = _meta_product(metadata)
            if top_data is not None:
                if _canonical_meta(metadata) == _canonical_meta(top_data):
                    continue  # 顶层 meta 已覆盖，避免同一问题按两个来源重复登记
                res.meta_integrity.append(MetaIssue(
                    "meta", "mcap.metadata", product,
                    "内嵌元数据与顶层meta一致", "内容不同", "WARN",
                    provenance))
            report = check_container_meta(
                metadata, provenance, base_dir=directory)
            res.meta_integrity.extend(report.items)
        except (AnalysisStopped, MemoryError):
            raise
        except Exception as exc:  # noqa: BLE001 - metadata diagnostics must not abort analysis
            res.meta_integrity.append(MetaIssue(
                "meta", "mcap.metadata", "UNKNOWN", "可读取内嵌元数据",
                str(exc), "ERROR", str(source)))


def _media_filter_metas(part: Dict, directory) -> Tuple[str, ...]:
    """当前录制在指定设备目录内对应的 meta；找不到时返回空（沿用原全扫口径）."""
    identity = _recording_identity(part)
    meta_path, _data = select_recording_meta(
        Path(directory),
        str(identity.get('uuid') or '').strip() or None,
        _recording_start_text(identity) or None,
        str(identity.get('stamp') or '').strip() or None)
    return ((_resolved_path_text(meta_path),) if meta_path else ())


def _media_check_jobs(parts: List[Dict]) -> List[Tuple[Path, Optional[List[str]]]]:
    """Collect each directory/meta validation once for the analysis run."""
    jobs = {}
    for part in parts:
        dirs = list(part.get("device_dirs") or []) or [
            part["path"], Path(part["path"]).parent]
        for directory in dirs:
            filter_key = _media_filter_metas(part, directory)
            key = (str(Path(directory)), filter_key)
            jobs.setdefault(key, (Path(directory), list(filter_key) or None))
    return list(jobs.values())


def _attach_media_checks(res: PartResult, part: Dict, opt: Dict) -> None:
    """Attach recording-level media checks to a part result."""
    if not opt.get("meta_check", True):
        return
    if not opt.get("_media_prevalidated"):
        _validate_recording_media(
            [part], opt, log=opt.get("_analysis_log"))
    dirs = list(part.get("device_dirs") or []) or [part["path"], Path(part["path"]).parent]
    for directory in dict.fromkeys(str(Path(item)) for item in dirs):
        filter_key = _media_filter_metas(part, directory)
        video_checks, edge_checks = _MEDIA_CHECK_CACHE.get(
            (directory, filter_key), ([], []))
        res.video_file_checks.extend(
            check for check in video_checks if check not in res.video_file_checks)
        res.recording_edge_checks.extend(
            check for check in edge_checks if check not in res.recording_edge_checks)


def _validate_recording_media(parts: List[Dict], opt: Dict, log=None,
                              progress=None) -> None:
    """Validate media once per directory/meta job before analyzing individual parts."""
    _MEDIA_CHECK_CACHE.clear()
    if not opt.get("meta_check", True):
        return
    checkpoint = opt.get("_read_checkpoint")
    jobs = _media_check_jobs(parts)
    for index, (directory, only_metas) in enumerate(jobs):
        key = (str(directory), tuple(only_metas or ()))
        if key not in _MEDIA_CHECK_CACHE:
            def _file_progress(done: int, source: str) -> None:
                event(log, '文件校验进度', directory=directory, checked=done,
                      source=(Path(source).name if source else ''))
            try:
                _MEDIA_CHECK_CACHE[key] = validate_device_media(
                    directory, checkpoint=checkpoint, only_metas=only_metas,
                    on_file=_file_progress)
            except (AnalysisStopped, MemoryError):
                raise
            except Exception as exc:  # noqa: BLE001 - media diagnostics must not abort analysis
                event(log, '视频文件校验异常', directory=directory,
                      reason=describe_exception(exc))
                _MEDIA_CHECK_CACHE[key] = ([], [])
        if progress:
            progress(str(directory), index + 1, len(jobs))


def _record_imu_frequency(res: PartResult, source: Path, timestamps,
                          device: str = "") -> None:
    resolved = resolve_imu_frequency(source, timestamps)
    if resolved.magnetic_reference:
        profile = dict(device=device, reference_hz=resolved.rate_hz,
                       sensor_rates_hz=resolved.sensor_rates_hz,
                       configuration_source=resolved.source or str(source),
                       configuration_errors=resolved.configuration_errors)
        # Metadata identities may repeat across files; source records are never deduplicated.
        if profile not in res.imu_frequency_profiles:
            res.imu_frequency_profiles.append(profile)
    if device:
        if resolved.error:
            res.imu_frequency_error_by_device[device] = resolved.error
            return
        previous = res.imu_frequency_hz_by_device.get(device)
        if previous is not None and previous != resolved.rate_hz:
            res.imu_frequency_error_by_device[device] = (
                f"同设备IMU频率来源冲突: {previous:g}Hz 与 {resolved.rate_hz:g}Hz")
            return
        res.imu_frequency_hz_by_device[device] = resolved.rate_hz
        res.imu_frequency_source_by_device[device] = resolved.source
        return
    if resolved.error:
        res.imu_frequency_error = resolved.error
        return
    if res.imu_frequency_hz is not None and res.imu_frequency_hz != resolved.rate_hz:
        res.imu_frequency_error = (
            f"IMU频率来源冲突: {res.imu_frequency_hz:g}Hz 与 {resolved.rate_hz:g}Hz")
        return
    res.imu_frequency_hz = resolved.rate_hz
    res.imu_frequency_source = resolved.source


def _record_grip_frequency(res: PartResult, source: Path, device: str = '',
                           timestamps=None) -> None:
    resolved = resolve_grip_frequency(source, timestamps)
    if device:
        if resolved.error:
            res.grip_frequency_error_by_device[device] = resolved.error
            return
        previous = res.grip_frequency_hz_by_device.get(device)
        if previous is not None and previous != resolved.rate_hz:
            res.grip_frequency_error_by_device[device] = (
                f'同设备夹爪JSON频率冲突：{res.grip_frequency_source_by_device[device]}={previous:g}Hz；'
                f'{resolved.source}={resolved.rate_hz:g}Hz')
            return
        res.grip_frequency_hz_by_device[device] = resolved.rate_hz
        res.grip_frequency_source_by_device[device] = resolved.source
    else:
        if resolved.error:
            res.grip_frequency_error = resolved.error
            return
        if res.grip_frequency_hz is not None and res.grip_frequency_hz != resolved.rate_hz:
            res.grip_frequency_error = (
                f'夹爪JSON频率冲突：{res.grip_frequency_source}={res.grip_frequency_hz:g}Hz；'
                f'{resolved.source}={resolved.rate_hz:g}Hz')
            return
        res.grip_frequency_hz = resolved.rate_hz
        res.grip_frequency_source = resolved.source


def _save_mcap_timeline(res: PartResult, mcap_path: Path,
                        stream_name: str, timestamps: List[int],
                        allow_empty: bool = False,
                        field1: bool = False,
                        sei_timestamps: Optional[List[Optional[int]]] = None,
                        basis_token: str = 'unknown') -> None:
    """Save extracted timestamps beside the recording; surface export errors.

    ``field1`` marks camera/depth streams: only ``_field1.csv`` is written.
    Their field-1/SEI comparison is written as ``_sei.csv`` by the workflow
    when SEI alignment is enabled, so the comparison axes are kept in
    ``res.mcap_sei_comparisons`` until then.  Other streams name their file by
    the field actually read (``basis_token``).
    """
    if not timestamps and not allow_empty:
        return
    try:
        if field1:
            save_mcap_stream_field1_csv(mcap_path, stream_name, timestamps)
        else:
            save_mcap_stream_timestamp_csv(
                mcap_path, stream_name, timestamps, basis_token)
    except OSError as exc:
        res.error = (res.error
                     + f" 时间戳导出失败({Path(mcap_path).name}/{stream_name}):{exc}").strip()
    if field1 and sei_timestamps is not None:
        if len(sei_timestamps) != len(timestamps):
            res.error = (res.error +
                         f" SEI对照时间轴长度不一致({Path(mcap_path).name}/{stream_name})").strip()
            return
        res.mcap_sei_comparisons.append(dict(
            mcap=str(Path(mcap_path)), stream=stream_name,
            timestamps=list(timestamps), sei=list(sei_timestamps)))



def _sequence_continuity(values):
    """Count skipped and non-monotonic counter steps from the normal step."""
    deltas = [b - a for a, b in zip(values, values[1:])]
    positive = [value for value in deltas if value > 0]
    if not positive:
        return 0, 0
    step = min(positive)
    gaps = 0
    anomalies = 0
    for delta in deltas:
        if delta <= 0 or delta % step:
            anomalies += 1
        else:
            gaps += delta // step - 1
    return gaps, anomalies


def _check_glove_streams(glove_streams, metadata):
    """Summarize node clocks and verify declared per-hand record totals."""
    from collections import defaultdict
    from statistics import median

    if not glove_streams:
        return [], []
    grouped = defaultdict(list)
    summaries = []
    for stream in glove_streams:
        timestamps = stream["timestamps"]
        intervals = [b - a for a, b in zip(timestamps, timestamps[1:])]
        positive = [value for value in intervals if value > 0]
        usb = stream["usb_seq_values"]
        sync = stream["sync_count_values"]
        usb_gaps, usb_anomalies = _sequence_continuity(usb)
        sync_gaps, sync_anomalies = _sequence_continuity(sync)
        sequence_status = ("SUSPECTED" if usb_gaps or usb_anomalies
                           or sync_gaps or sync_anomalies else "PASS")
        timing_status = ("FAIL" if any(value <= 0 for value in intervals) else "PASS")
        task_status = ("FAIL" if stream["sensor"] == "unknown"
                       or stream["sensor_type_mismatches"]
                       or (stream["sensor"] == "force" and stream["force_invalid"])
                       else "PASS")
        summary = dict(
            side=stream["side"], sensor=stream["sensor"], node_id=stream["node_id"],
            topic=stream["channel"], count=len(timestamps),
            rate_hz=(1_000_000.0 / median(positive)) if positive else None,
            interval_median_us=median(positive) if positive else None,
            interval_max_us=max(positive) if positive else None,
            backsteps=sum(value < 0 for value in intervals),
            duplicates=sum(value == 0 for value in intervals),
            timing_status=timing_status,
            usb_seq_steps=sorted({b - a for a, b in zip(usb, usb[1:])}),
            sync_count_steps=sorted({b - a for a, b in zip(sync, sync[1:])}),
            usb_seq_gaps=usb_gaps,
            usb_seq_anomalies=usb_anomalies,
            sync_count_gaps=sync_gaps,
            sync_count_anomalies=sync_anomalies,
            sequence_status=sequence_status,
            valid_values=sorted(stream["valid_values"]),
            force_invalid=stream["force_invalid"],
            sensor_type_values=sorted(stream["sensor_type_values"]),
            sensor_type_mismatches=stream["sensor_type_mismatches"],
            task_status=task_status,
            node_status=("FAIL" if "FAIL" in (timing_status, task_status)
                         else "SUSPECTED" if sequence_status == "SUSPECTED"
                         else "PASS"),
        )
        summaries.append(summary)
        grouped[(stream["side"], stream["sensor"])].append(stream)

    meta = metadata.get("glove", {}) if isinstance(metadata, dict) else {}
    count_checks = []
    for side, suffix in (("L", "left"), ("R", "right")):
        for sensor, key in (("imu", f"written_{suffix}"), ("force", f"force_written_{suffix}")):
            streams = grouped.get((side, sensor), [])
            actual = sum(len(item["timestamps"]) for item in streams)
            expected = meta.get(key)
            status = "PASS" if isinstance(expected, int) and expected == actual else "UNVERIFIED"
            if isinstance(expected, int) and expected != actual:
                status = "FAIL"
            count_checks.append(dict(side=side, sensor=sensor, nodes=len(streams),
                                     count=actual, expected=expected, status=status))
    count_checks.extend(dict(side=item["side"], sensor=f"node_{item['node_id']}",
                             nodes=1, count=item["count"], expected=None,
                             status=item["node_status"])
                        for item in summaries)
    for side in ("L", "R"):
        meta_count = meta.get(f"written_{'left' if side == 'L' else 'right'}")
        force_count = meta.get(f"force_written_{'left' if side == 'L' else 'right'}")
        expected_total = (meta_count + force_count
                          if isinstance(meta_count, int) and isinstance(force_count, int)
                          else None)
        actual_total = sum(item["count"] for item in summaries if item["side"] == side)
        count_checks.append(dict(side=side, sensor="total", nodes=0, count=actual_total,
                                 expected=expected_total,
                                 status=("PASS" if expected_total == actual_total else
                                         "FAIL" if expected_total is not None else "UNVERIFIED")))

    left = [item for item in glove_streams if item["side"] == "L"]
    right = [item for item in glove_streams if item["side"] == "R"]
    def timestamp_counts(items):
        counts = defaultdict(int)
        for item in items:
            for value in item["timestamps"]:
                counts[value] += 1
        return counts
    left_counts, right_counts = timestamp_counts(left), timestamp_counts(right)
    aligned = left_counts == right_counts
    count_checks.append(dict(side="L/R", sensor="timestamp_alignment",
                             nodes=len(left) + len(right), count=len(left_counts),
                             expected=len(right_counts), status="PASS" if aligned else "FAIL"))
    return summaries, count_checks


def _save_mcap_sensor_timelines(res: PartResult, mcap_path: Path,
                                cameras: Dict[str, List[int]],
                                imu: List[int], grip: List[int],
                                sei_timelines: Optional[Dict[str, List]] = None) -> None:
    sei_timelines = sei_timelines or {}
    for role, timestamps in cameras.items():
        _save_mcap_timeline(res, mcap_path, role, timestamps, field1=True,
                            sei_timestamps=sei_timelines.get(role))
    if imu or getattr(imu, 'channel_present', False):
        _save_mcap_timeline(res, mcap_path, 'imu', imu, allow_empty=True,
                            basis_token=basis_file_token(
                                getattr(imu, 'timestamp_bases', ())))
    _save_mcap_timeline(res, mcap_path, 'grip', grip,
                        basis_token=basis_file_token(
                            getattr(grip, 'timestamp_bases', ())))


def _extend_notices(res: PartResult, source) -> None:
    for notice in getattr(source, "notices", []):
        if notice not in res.notices:
            res.notices.append(notice)


def _merge_sei_audit(res: PartResult, role: str, info: Dict) -> None:
    """把MCAP提取的字段1/SEI核对结果并入报告角色；只累加计数与样本."""
    target = res.sei_align_audit.setdefault(role, dict(
        source=info.get('source', ''), total=0, missing=0,
        out_of_tolerance=0, max_abs_delta_us=0, samples=[]))
    target['total'] += info.get('total', 0)
    target['missing'] += info.get('missing', 0)
    target['out_of_tolerance'] += info.get('out_of_tolerance', 0)
    target['max_abs_delta_us'] = max(target['max_abs_delta_us'],
                                     info.get('max_abs_delta_us', 0))
    remaining = max(0, 200 - len(target['samples']))
    if remaining:
        target['samples'].extend(info.get('samples', [])[:remaining])


def _shared_frequency_cache(opt: Dict) -> Dict:
    """整轮分析共享的配置缓存；未提供时退回本段独立缓存."""
    cache = opt.get("_frequency_cache")
    return cache if isinstance(cache, dict) else {}


def _configured_fps(cameras: Dict[str, CameraData], res: PartResult) -> Optional[float]:
    """首个能解析到配置帧率的相机；全部缺失时返回 None 由调用方用实测帧率."""
    for role, camera in cameras.items():
        expected = _configured_expected_us(camera, role, res)
        if expected:
            return 1_000_000.0 / expected
    return None


def _configured_expected_us(camera: CameraData, role: str, res: PartResult) -> Optional[float]:
    """理论帧间隔(µs)：优先录制配置帧率，配置缺失或无效时返回 None 由调用方推定."""
    source = camera.file
    if not source:
        return None
    cache = res.frequency_cache
    try:
        frequency = resolve_camera_frequency(source, role, cache)
    except Exception:  # noqa: BLE001 - 配置异常不阻断分析，退回时间戳推定
        return None
    rate = frequency.rate_hz
    if not rate or rate <= 0:
        return None
    return 1_000_000.0 / rate


def _camera_device_groups(cameras: Dict[str, CameraData],
                          device_by_role: Dict[str, str]) -> Dict[str, List[str]]:
    """多设备会话的相机分组；单设备返回空字典表示沿用原「全部相机一组」口径.

    设备归属未知的相机不并入任何设备组，避免把未知来源与已知设备混算。
    """
    owners = {device_by_role.get(role, '') for role in cameras}
    known = {owner for owner in owners if owner}
    if len(known) < 2:
        return {}
    groups: Dict[str, List[str]] = {}
    for role in cameras:
        owner = device_by_role.get(role, '')
        if owner:
            groups.setdefault(owner, []).append(role)
    return {device: roles for device, roles in groups.items() if roles}


def analyze_part(part: Dict, options: Optional[Dict] = None) -> PartResult:
    """对单个 part 执行全部检查项，并附着 meta 完整性/准确性检测（GUI/CLI 共用）。"""
    res = _analyze_part_impl(part, options)
    for notice in part.get("notices") or []:
        if notice not in res.notices:
            res.notices.append(notice)
    log = (options or {}).get("_analysis_log")
    _check_step(log, res.name, '元数据完整性',
                lambda: _attach_meta_integrity(res, part, options or {}))
    if not (options or {}).get('_defer_media_checks'):
        _attach_media_checks(res, part, options or {})
    sei_root = (options or {}).get('_sei_output_root')
    if sei_root:
        from ego_checker.app.sei import export_part_sei
        export_part_sei(res, Path(sei_root), (options or {}).get('_analysis_log'))
    return res


def _analyze_part_impl(part: Dict, options: Optional[Dict] = None) -> PartResult:
    """对单个 part 执行全部检查项.

    options 可选:
      {"interval_ms": 10, "row_align_ms": 10, "cam_sync_ms": 1,
       "imu_sync_ms": 1, "rgb_drop_ms": 50, "imu_drop_ms": 1.5,
       "grip_drop_ms": 30, "rgb_drop_mult": 1.5, "imu_drop_mult": 1.5,
       "grip_drop_mult": 1.5, "depth_sync": True, "depth_sync_ms": 5}
    绝对阈值(*_drop_ms)优先于周期倍数(*_drop_mult)。
    mcap part: 普通/深度相机严格读取消息Protobuf字段1并校验身份及SEI，
    不回退log_time；JD读取自定义字段1并校验SEI，同时提取可用IMU。
    """
    opt = options or {}
    input_plan(opt.get('_analysis_log'), part)
    read_options = {"checkpoint": opt["_read_checkpoint"]} if opt.get("_read_checkpoint") else {}
    if part.get("session_error"):
        res = PartResult(name=part["name"], path=part["path"],
                         multi_device=bool(part.get("_multi_device")),
                         session_info=part.get("session_info", {}))
        res.error = part["session_error"]
        return res
    if part.get("_multi_device"):
        return _analyze_session(part, opt)
    if part.get("mcap"):
        return _analyze_mcap(part, opt)
    res = PartResult(name=part["name"], path=part["path"],
                     session_info=part.get("session_info", {}),
                     frequency_cache=_shared_frequency_cache(opt))
    device_keys = _session_device_keys(part)
    res.data_dirs = [str(part["path"])]
    if part.get("jd"):
        from ego_checker.data.jd import CAMERA_ROLES
        if set(part["cameras"]) != set(CAMERA_ROLES.values()):
            res.error = "JD数据组缺少四路相机文件"
    # 数据文件夹名称: 多设备会话显示会话根目录名, 否则显示 part 文件上层文件夹名
    if part.get("_multi_device"):
        res.data_folder = str(part["path"].name)
    else:
        res.data_folder = str(part["path"].parent.name)

    # 读取相机 CSV
    for role, files in part["cameras"].items():
        dev = device_keys.get(Path(files[0]), _imu_device_name(Path(files[0])))
        if dev and dev not in res.device_labels:
            res.device_labels.append(dev)
        ts_all: List[int] = []
        rows_all: List[int] = []
        err = ""
        source_entries: List[Dict] = []
        for f in files:
            event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='相机', source=f)
            if part.get("jd") and f.suffix.lower() == ".mp4":
                kind = "jd_pts"
                from ego_checker.data.jd import read_camera_pts
                t, r_, e = read_camera_pts(f)
            elif f.suffix.lower() == ".mcap":
                kind = "depth_mcap"
                # depth等MCAP相机严格读取消息字段1，不回退log_time。
                from ego_checker.media.video import extract_depth_timestamps
                t, r_, e = extract_depth_timestamps(f, **read_options)
                _extend_notices(res, t)
                for info in (getattr(t, 'sei_align_audit', {}) or {}).values():
                    _merge_sei_audit(res, role, info)
                if not e and role.split('__', 1)[0] == 'depth':
                    _save_mcap_timeline(
                        res, f, 'depth', t, field1=True,
                        sei_timestamps=(getattr(t, 'sei_timelines', {}) or {}).get('depth'))
            elif f.name.lower().endswith(FRAMES_SUFFIX):
                kind = "frames_csv"
                t, r_, e = _read_frames_csv(f, **read_options)
            else:
                kind = "csv"
                t, r_, e = read_csv_timestamps(f, drop_negative_col=PRESENTATION_COL, **read_options)
            source_entries.append({"path": str(f), "kind": kind})
            res.source_read_audits[str(Path(f))] = dict(getattr(t, "read_audit", {}),
                error=e or getattr(t, "read_audit", {}).get("error", ""))
            if e:
                err = (err + " " + e).strip()
                continue
            ts_all.extend(t)
            rows_all.extend(r_)
        if source_entries:
            res.capture_sources[role] = source_entries
        if not ts_all:
            res.error = (res.error + f" 相机{role}无数据").strip()
        res.cameras[role] = CameraData(
            role=role, label=ROLE_LABELS.get(role, role),
            file=files[0], timestamps=ts_all, rows=rows_all, n_rows=len(ts_all),
            error=err)
    if not res.cameras:
        res.error = "无有效相机数据"
        return res

    # 读取 IMU (多设备会话按设备拆分)
    imu_ts: List[int] = []
    imu_by_device: Dict[str, List[int]] = {}
    imu_source_maps: List[SourceRowIndex] = []
    for f in part["imu"]:
        event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='IMU', source=f)
        t, rows, e = read_imu_timestamps(f, checkpoint=opt.get("_read_checkpoint"))
        res.source_read_audits[str(Path(f))] = dict(getattr(t, "read_audit", {}),
            error=e or getattr(t, "read_audit", {}).get("error", ""))
        if e:
            res.imu_error = (res.imu_error + f" {f}: {e}").strip()
            continue
        _record_imu_frequency(res, Path(f), t)
        normalized_sources = imu_source_sequences(t)
        res.imu_order_valid = res.imu_order_valid and all(
            all(b >= a for a, b in zip(source, source[1:]))
            for source in normalized_sources)
        res.imu_drop_sources.extend(normalized_sources)
        imu_ts.extend(t)
        imu_source_maps.append(_source_row_map(t, rows))
        if part.get("_multi_device"):
            dev = _imu_device_name(f)
            imu_by_device.setdefault(dev, []).extend(t)
            res.imu_drop_sources_by_device.setdefault(dev, []).extend(normalized_sources)
    imu_ts = normalize_ts(imu_ts)
    res.imu = imu_ts if imu_ts else None
    if len(imu_source_maps) == 1:
        res.imu_row_by_timestamp = imu_source_maps[0]
    if imu_by_device:
        res.imu_by_device = {dev: normalize_ts(t) for dev, t in imu_by_device.items()}

    # 读取 grip (夹爪) 时间戳流 (额外流, 仅做丢帧/间隔检查)
    grip_ts: List[int] = []
    for f in part.get("extra", {}).get("grip", []):
        t, _, e = read_csv_timestamps(f, **read_options)
        if e:
            res.imu_error = (res.imu_error + " grip:" + e).strip()
        normalized_source = normalize_ts(t)
        if normalized_source:
            res.grip_drop_sources.append(normalized_source)
            _record_grip_frequency(res, Path(f), timestamps=t)
        grip_ts.extend(t)
    if grip_ts:
        res.grip = list(normalize_ts(grip_ts))

    _load_audio(part, res, opt)

    # 各相机时间戳归一化；归一化后立即记录帧数与首尾时间戳，供释放后报告使用。
    for c in res.cameras.values():
        c.timestamps = normalize_ts(c.timestamps)
        c.record_retained_edges()
    _load_video_durations(res, log=opt.get('_analysis_log'))

    if not res.firmware:
        res.firmware = _firmware_from_meta(part["path"])

    return _run_checks(res, opt)


def _load_audio(part: Dict, res: PartResult, options: Optional[Dict] = None) -> None:
    opt = options or {}
    if not opt.get("audio", True):
        # 用户关闭音频测试：不读取音频源，也不生成缺失/未验证证据（否则会误报音频问题）。
        res.audio_evidence = []
        res.audio = None
        res.audio_enabled = False
        return
    audio_args = {
        "target_duration_s": opt.get("audio_target_s"),
        "drift_ppm": opt.get("audio_drift_ppm"),
        "calculate_sha256": bool(opt.get("audio_sha256", False)),
    }
    if opt.get("_read_checkpoint"):
        audio_args["checkpoint"] = opt["_read_checkpoint"]
    device_keys = _session_device_keys(part)
    csv_devices = {}
    for f in part.get("extra", {}).get("audio", []):
        device = device_keys.get(Path(f), _imu_device_name(Path(f)))
        csv_devices[Path(f)] = device
        with stage(opt.get('_analysis_log'), f'音频读取及波形扫描 {f}'):
            res.audio_evidence.append(audio_validation.analyze_csv(
                f, device=device, **audio_args))
    mcaps = part.get("mcaps", []) or ([part["mcap"]] if part.get("mcap") else [])
    mcap_devices = {}
    for f in mcaps:
        device = device_keys.get(Path(f), _imu_device_name(Path(f)))
        mcap_path = Path(f)
        mcap_devices[mcap_path] = device
        preloaded = (opt.get("_mcap_audio_streams") or {}).get(mcap_path)
        with stage(opt.get('_analysis_log'), f'MCAP音频统计 {f}'):
            evidence = audio_validation.analyze_mcap(
                f, device=device, preloaded_streams=preloaded, **audio_args)
        res.audio_evidence.extend(evidence)
        active = [item for item in evidence if item.timestamps]
        for index, item in enumerate(active, 1):
            stream_name = 'audio' if len(active) == 1 else f'audio_{index}'
            _save_mcap_timeline(res, mcap_path, stream_name, item.timestamps,
                                basis_token='field1')
    if mcaps and part.get("extra", {}).get("audio"):
        # Mixed-device inputs are valid, but two representations of the same
        # audio cannot be silently concatenated or used as each other's fallback.
        duplicates = set(csv_devices.values()) & set(mcap_devices.values())
        for device in sorted(duplicates):
            res.audio_evidence.append(audio_validation.AudioEvidence(
                str(part["path"]), reason="同设备同时存在 CSV/MCAP 音频，来源对应关系未验证",
                device=device))

    # 多设备会话必须逐设备给出音频结论。没有音频源的设备也要生成独立证据：
    # 腕带为 N/A；其他设备按本地元数据判断为禁用、缺失文件或未验证。
    expected_devices = list(dict.fromkeys(res.camera_device_by_role.values()))
    present_devices = {e.device for e in res.audio_evidence if e.device}
    for device in expected_devices:
        if device in present_devices:
            continue
        roles = [role for role, owner in res.camera_device_by_role.items()
                 if owner == device]
        local_cameras = {
            role: [res.cameras[role].file]
            for role in roles if role in res.cameras and res.cameras[role].file
        }
        evidence = audio_validation.missing_audio(
            {"path": part["path"], "cameras": local_cameras, "imu": []}, roles)
        evidence.device = device
        res.audio_evidence.append(evidence)
    if not res.audio_evidence:
        evidence = audio_validation.missing_audio(part, res.cameras)
        sources = [camera.file for camera in res.cameras.values() if camera.file]
        if sources:
            evidence.device = _imu_device_name(sources[0])
        res.audio_evidence.append(evidence)
    # This legacy display field is never used as a merged clock for validation.
    res.audio = [t for e in res.audio_evidence for t in e.timestamps] or None


def _load_video_durations(res: PartResult, *, log=None) -> None:
    """Read MP4 container durations; use per-stream timestamps for MCAP video."""
    from ego_checker.media.video import mp4_duration_seconds, resolve_camera_mp4s

    video_by_role = resolve_camera_mp4s({
        role: camera.file for role, camera in res.cameras.items() if camera.file
    })
    for role, camera in res.cameras.items():
        files = video_by_role.get(role, [])
        for path in files:
            if path.name.endswith('.dec'):
                notice = (f"视频使用解密副本 {path.name}（主文件非有效MP4）；"
                          "源文件未改写")
                if notice not in res.notices:
                    res.notices.append(notice)
        if files:
            total = 0.0
            errors = []
            for path in files:
                with stage(log, f'读取视频时长 {path}'):
                    duration, error = mp4_duration_seconds(path)
                if error:
                    event(log, '读取异常', part=res.name, source=path, reason=error)
                if duration is None:
                    errors.append(f"{Path(path).name}:{error}")
                else:
                    total += duration
            if total > 0 and not errors:
                res.video_duration_by_role[role] = total
            else:
                res.video_duration_error_by_role[role] = "；".join(errors) or "视频时长不可用"
            continue
        if camera.file and camera.file.suffix.lower() == ".mcap":
            if camera.error:
                reason = ('MCAP未完整收尾（缺少结束标记）'
                          if 'MCAP未完整收尾（缺少结束标记）' in camera.error else camera.error)
                res.video_duration_error_by_role[role] = f"数据读取异常，{reason}；时长未验证"
                continue
            timestamps = camera.timestamps
            if len(timestamps) >= 2:
                # MCAP 没有独立视频容器时长，以首帧到尾帧加一个实测帧周期
                # 表示完整帧覆盖范围，与 MP4 presentation duration 口径一致。
                duration_us = timestamps[-1] - timestamps[0] + expected_interval_us(timestamps)
                if duration_us > 0:
                    res.video_duration_by_role[role] = duration_us / 1_000_000
                    continue
            res.video_duration_error_by_role[role] = "MCAP 视频时间戳不足，时长未验证"
        else:
            res.video_duration_error_by_role[role] = "未找到对应 MP4 视频"


_RECORDING_PART_DIR = re.compile(r'(part|rec|clip)_?\d+', re.IGNORECASE)


def _recording_group_key(part: Dict) -> Tuple[str, str]:
    """整次录制分组键：会话标识优先，否则用设备/录制目录."""
    info = part.get('session_info') or {}
    if info.get('id'):
        return 'session', str(info['id'])
    directory = Path(part.get('path') or '')
    if _RECORDING_PART_DIR.fullmatch(directory.name):
        directory = directory.parent
    return 'directory', str(directory)


def _recording_group_label(part: Dict) -> str:
    """整次录制在报告中的显示名：会话开始时间，否则目录名."""
    info = part.get('session_info') or {}
    started = str(info.get('session_start') or '').strip()
    if started:
        return started.replace('T', ' ')
    path = Path(part.get('path') or '')
    return (path.parent.name if _RECORDING_PART_DIR.fullmatch(path.name)
            else path.name)


def _camera_extent(camera: CameraData) -> Tuple[Optional[int], Optional[int]]:
    """相机最早/最晚时间戳；流式释放后取读取时固化的首尾值."""
    if camera.timestamps:
        return min(camera.timestamps), max(camera.timestamps)
    return camera.retained_min, camera.retained_max


def _cover_actual_text(evidence) -> str:
    """整次录制音频包裹的实测摘要（余量与音视频范围）."""
    parts = []
    if evidence.video_cover_start_margin_us is not None:
        parts.append(f'起点余量 {evidence.video_cover_start_margin_us:+d} µs')
    if evidence.video_cover_end_margin_us is not None:
        parts.append(f'终点余量 {evidence.video_cover_end_margin_us:+d} µs')
    if evidence.video_cover_start_us is not None and evidence.video_cover_end_us is not None:
        parts.append(f'音频范围 {evidence.video_cover_start_us}..{evidence.video_cover_end_us} µs')
    if evidence.video_span_start_us is not None and evidence.video_span_end_us is not None:
        parts.append(f'视频范围 {evidence.video_span_start_us}..{evidence.video_span_end_us} µs')
    return '；'.join(parts) or evidence.video_cover_reason


def _recording_meta_path(rep_part: Dict) -> Optional[Path]:
    """整次录制的 meta 来源：平铺归属优先，否则仅当目录内只有一份 meta."""
    identity = rep_part.get('recording_identity')
    if isinstance(identity, dict) and identity.get('meta'):
        return Path(identity['meta'])
    directory = Path(rep_part.get('path') or '')
    if _RECORDING_PART_DIR.fullmatch(directory.name):
        directory = directory.parent
    metas = _device_meta_files(directory)
    return metas[0] if len(metas) == 1 else None


def _apply_recording_edge_window(rep: PartResult, members, spans) -> None:
    """用实际相机 CSV 首尾核对 meta recording 起止；只处理可确定的单设备组.

    相对时钟或存在多台设备时保留原有分片核对结果，不用不可比的值冒充偏差。
    """
    if len(spans) != 1:
        return
    span = next(iter(spans.values()))
    if span['first'] < MIN_VALID_TS or span['last'] < MIN_VALID_TS:
        return
    meta_path = _recording_meta_path(members[0][0])
    if meta_path is None:
        return
    import json
    try:
        data = json.loads(Path(meta_path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return
    recording = data.get('recording') if isinstance(data, dict) else {}
    if not isinstance(recording, dict):
        return
    rows = []
    label = '/'.join(span['labels']) or '整次录制'
    device_block = data.get('device') if isinstance(data.get('device'), dict) else {}
    device_name = str(device_block.get('name') or '').strip()
    start_text = str(recording.get('start_time') or '').strip()
    end_text = str(recording.get('end_time') or '').strip()
    rec_start = _parse_iso_us(start_text) if start_text else None
    rec_end = _parse_iso_us(end_text) if end_text else None
    start_diff = (span['first'] - rec_start) if rec_start is not None else None
    end_diff = (span['last'] - rec_end) if rec_end is not None else None
    timezone = _timezone_offset_us(start_diff, end_diff, rec_start, rec_end,
                                   span['first'], span['last'])
    timezone_note = ''
    if timezone is not None:
        _offset, minutes = timezone
        timezone_note = (f'；疑似设备/分析机时区差{minutes / 60:+g}h，'
                         f'未作为数据缺失判定')
    for key, check, moment, diff, edge in (
            ('start_time', 'start', span['first'], start_diff, '首帧'),
            ('end_time', 'end', span['last'], end_diff, '尾帧')):
        text = start_text if check == 'start' else end_text
        expected = (f'|整次录制{edge}-录制'
                    f'{"开始" if check == "start" else "结束"}'
                    f'|<{RECORDING_VIDEO_EDGE_TOLERANCE_US}µs')
        if not text:
            rows.append(RecordingEdgeCheck(
                device=device_name, stream='整次录制', check=check,
                path=f'recording.{key}->csv', expected=expected,
                actual='未比较', status='UNVERIFIED',
                reason=f'meta recording.{key} 为空，未与 CSV 首尾比较',
                source=str(meta_path)))
            continue
        parsed = _parse_iso_us(text)
        if parsed is None:
            rows.append(RecordingEdgeCheck(
                device=device_name, stream='整次录制', check=check,
                path=f'recording.{key}->csv', expected='可解析ISO8601时间',
                actual=text, status='ERROR', reason='录制时间不可解析',
                source=str(meta_path)))
            continue
        if abs(diff) < RECORDING_VIDEO_EDGE_TOLERANCE_US:
            status = 'PASS'
        elif timezone is not None:
            status = 'WARN'
        else:
            status = 'ERROR'
        rows.append(RecordingEdgeCheck(
            device=device_name, stream='整次录制', check=check,
            path=f'recording.{key}->csv', expected=expected,
            actual=(f'整次录制{edge}{moment}µs（{label}），'
                    f'录制{"开始" if check == "start" else "结束"}{parsed}µs，'
                    f'差{diff:+d}µs{timezone_note}'),
            status=status,
            reason=('' if status == 'PASS' else
                    '疑似设备与分析机时区不一致，未比较'
                    if status == 'WARN' else '差值达到容差'),
            source=str(meta_path)))
    for _part, result in members:
        result.recording_edge_checks = []
    rep.recording_edge_checks = rows


def _apply_recording_group_checks(members) -> None:
    """整次录制音视频首尾核对：每台设备一条音频包裹结论与录制起止偏差.

    音频包裹的起点取首片（最早出现该设备数据的分片）音频首帧与相机最早首帧，
    终点取尾片音频最末末端与相机最晚末帧；中间分片不参与端点。
    """
    rep_part, rep = members[0]
    device_mode = any(result.camera_device_by_role.values()
                      for _part, result in members)
    spans: Dict[str, Dict] = {}
    camera_devices = set()
    for _part, result in members:
        group: Dict[str, Dict] = {}
        for role, camera in result.cameras.items():
            first, last = _camera_extent(camera)
            if first is None or last is None:
                continue
            device = result.camera_device_by_role.get(role, '') if device_mode else ''
            camera_devices.add(device)
            item = group.setdefault(device, {'first': first, 'last': last,
                                             'labels': []})
            item['first'] = min(item['first'], first)
            item['last'] = max(item['last'], last)
            label = camera.label or ROLE_LABELS.get(role, role)
            if label not in item['labels']:
                item['labels'].append(label)
        for device, item in group.items():
            entry = spans.setdefault(device, {'first': item['first'],
                                              'last': item['last'],
                                              'labels': [],
                                              'cover_first': None,
                                              'cover_last': None})
            entry['first'] = min(entry['first'], item['first'])
            entry['last'] = max(entry['last'], item['last'])
            for label in item['labels']:
                if label not in entry['labels']:
                    entry['labels'].append(label)
            # 音频包裹只看首片最早首帧与尾片最晚末帧，中间分片不参与端点。
            if entry['cover_first'] is None:
                entry['cover_first'] = item['first']
            entry['cover_last'] = item['last']

    streams: Dict[str, Dict] = {}
    for _part, result in members:
        group: Dict[str, Dict] = {}
        for evidence in result.audio_evidence:
            if evidence.status == 'N/A':
                continue
            device = evidence.device if device_mode else ''
            if device_mode and not device and len(camera_devices) == 1:
                device = next(iter(camera_devices))
            item = group.setdefault(device, {'first': None, 'end': None,
                                             'sources': [], 'bad': []})
            first = (min(evidence.timestamps) if evidence.timestamps
                     else evidence.retained_first_timestamp)
            end = audio_cover_end_us(evidence)
            if first is not None:
                item['first'] = (first if item['first'] is None
                                 else min(item['first'], first))
            if end is not None:
                item['end'] = end if item['end'] is None else max(item['end'], end)
            source = str(evidence.source or '')
            if source and source not in item['sources']:
                item['sources'].append(source)
            if (evidence.integrity == 'FAIL'
                    or evidence.status in ('ERROR', 'UNVERIFIED')):
                if source not in item['bad']:
                    item['bad'].append(source)
        for device, item in group.items():
            entry = streams.setdefault(device, {'first': None, 'end': None,
                                                'sources': [], 'bad': [],
                                                'cover_first': None,
                                                'cover_last': None})
            # 起点取首片音频首帧，终点取尾片音频最末末端。
            if item['first'] is not None and entry['cover_first'] is None:
                entry['cover_first'] = item['first']
            if item['end'] is not None:
                entry['cover_last'] = item['end']
            for source in item['sources']:
                if source not in entry['sources']:
                    entry['sources'].append(source)
            for source in item['bad']:
                if source not in entry['bad']:
                    entry['bad'].append(source)

    group_label = _recording_group_label(rep_part)
    rep.recording_cover_checks = []
    for device in sorted(set(spans) | set(streams), key=str):
        if device not in streams:
            continue
        stream = streams[device]
        span = spans.get(device)
        video_first = span['cover_first'] if span else None
        video_last = span['cover_last'] if span else None
        source_names = [Path(item).name for item in stream['sources']]
        if len(source_names) > 2:
            audio_sources = (f'共 {len(source_names)} 个音频段；'
                             f'首 {source_names[0]}；末 {source_names[-1]}')
        else:
            audio_sources = '；'.join(source_names)
        check = RecordingCoverCheck(
            device=device, label=group_label,
            audio_sources=audio_sources,
            video_label='/'.join(span['labels']) if span else '',
            expected=(f'起点余量、终点余量均 '
                      f'≥-{AUDIO_VIDEO_COVER_TOLERANCE_US} µs'),
            source=str(_recording_meta_path(rep_part) or ''))
        if video_first is None or video_last is None:
            check.status = 'UNVERIFIED'
            check.reason = '同设备视频时间戳不可用，未比较'
        elif stream['cover_first'] is None or stream['cover_last'] is None:
            check.status = 'UNVERIFIED'
            check.reason = '音频时间戳不可用，未比较'
        elif ((stream['cover_first'] >= MIN_VALID_TS)
              != (video_first >= MIN_VALID_TS)):
            check.status = 'UNVERIFIED'
            check.reason = '音视频时间戳量级不一致，疑似不同时钟域，未比较'
        else:
            aggregate = audio_validation.AudioEvidence('整次录制', device=device)
            aggregate.retained_first_timestamp = stream['cover_first']
            # 释放后逐包列表已清空；末端由 release 阶段固化的完整值提供。
            aggregate.retained_last_timestamp = stream['cover_last']
            aggregate.retained_audio_end_us = stream['cover_last']
            check_video_coverage(
                aggregate, video_first, video_last,
                video_label=check.video_label)
            check.status = aggregate.video_cover_status
            check.reason = aggregate.video_cover_reason
            check.actual = _cover_actual_text(aggregate)
        if stream['bad']:
            # 仍有分段音频读取失败时，可读分段的首尾只作证据，不宣称已验证。
            bad_names = '；'.join(Path(item).name for item in stream['bad'])
            check.status = 'UNVERIFIED'
            check.reason = (f'部分分段音频完整读取未通过，整次录制首尾未验证：'
                            f'{bad_names}')
        rep.recording_cover_checks.append(check)

    _apply_recording_edge_window(rep, members, spans)


def _resolved_source_key(path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


def _aggregate_recording_counts(members):
    """汇总整次录制各设备/流在 MCAP 中的消息数.

    返回 (counts, complete)：counts[device][stream] = 消息数；complete[device]
    为 False 表示该设备至少一个分片读取异常，不能拿部分合计做精确比较。
    """
    counts = collections.defaultdict(lambda: collections.defaultdict(int))
    complete = collections.defaultdict(lambda: True)
    seen_topics = collections.defaultdict(set)
    for part, result in members:
        mapping = {
            str(Path(path)): str(device)
            for path, device in (part.get('device_name_by_source') or {}).items()}
        for source, audit in (result.source_read_audits or {}).items():
            key = str(Path(source))
            device = mapping.get(key) or _imu_device_name(Path(source))
            if not isinstance(audit, dict):
                complete[device] = False
                continue
            if audit.get('error'):
                complete[device] = False
            topic_counts = audit.get('topic_counts') or {}
            for stream in audit.get('mcap_streams') or []:
                if not isinstance(stream, dict):
                    continue
                topic = str(stream.get('topic') or '')
                if not topic:
                    continue
                kind = str(stream.get('kind') or '')
                role = str(stream.get('role') or '')
                if kind == '相机' and role:
                    stream_key = role
                elif kind == 'IMU':
                    lower = topic.lower()
                    if 'accel' in lower:
                        stream_key = 'imu_accel'
                    elif 'gyro' in lower:
                        stream_key = 'imu_gyro'
                    else:
                        stream_key = 'imu'
                elif kind == '手套':
                    stream_key = 'glove'
                else:
                    continue
                identity = (key, device, stream_key)
                if topic in seen_topics[identity]:
                    continue
                seen_topics[identity].add(topic)
                value = topic_counts.get(topic, stream.get('count', 0))
                if isinstance(value, int):
                    counts[device][stream_key] += value
            for topic, value in topic_counts.items():
                topic = str(topic)
                identity = (key, device, 'audio')
                if 'audio' not in topic.lower() or topic in seen_topics[identity]:
                    continue
                seen_topics[identity].add(topic)
                if isinstance(value, int):
                    counts[device]['audio'] += value
    return counts, complete


def _match_count_device(counts, name: str, serial: str):
    """把 meta 的 device 映射到计数聚合键（name 或 name[serial]）."""
    if name in counts:
        return name
    labeled = f'{name}[{serial}]' if serial else ''
    if labeled and labeled in counts:
        return labeled
    candidates = [key for key in counts
                  if str(key).split('[', 1)[0] == name]
    return candidates[0] if len(candidates) == 1 else None


def _declared_recording_parts(meta: Dict, directory: Path):
    """meta files.recording 声明的 MCAP 分片绝对键."""
    files = meta.get('files') if isinstance(meta.get('files'), dict) else {}
    values = files.get('recording')
    if isinstance(values, str):
        values = [values]
    result = set()
    for rel in values or []:
        if isinstance(rel, str) and rel:
            result.add(_resolved_source_key(Path(directory) / rel))
    return result


def _analyzed_sources_for_device(members, device_key: str):
    """本次分析实际读取成功的该设备 MCAP 源."""
    result = set()
    for part, res in members:
        mapping = {
            str(Path(path)): str(device)
            for path, device in (part.get('device_name_by_source') or {}).items()}
        for source in (res.source_read_audits or {}):
            key = str(Path(source))
            device = mapping.get(key) or _imu_device_name(Path(source))
            if device == device_key:
                result.add(_resolved_source_key(source))
    return result


def _apply_embedded_recording_meta_checks(members, counts, complete) -> None:
    """无顶层 meta 时，用 MCAP 内嵌容器 meta 做整次录制计数核对."""
    rep = members[0][1]
    seen = set()
    for part, result in members:
        directory = Path(part.get('path') or '.').parent
        for device, metadata in (result.device_metadata_by_device or {}).items():
            if not isinstance(metadata, dict) or not is_flat_mcap_meta(metadata):
                continue
            identity = (device, _canonical_meta(metadata))
            if identity in seen:
                continue
            seen.add(identity)
            report = check_container_meta(
                metadata, f'{part.get("path")}#{device}',
                base_dir=directory,
                counts_by_stream=dict(counts.get(device) or {}),
                counts_complete=bool(complete.get(device, True)))
            rep.meta_integrity.extend(report.items)


def _apply_recording_meta_checks(members) -> None:
    """整次录制 meta 计数核对：平铺 MCAP 的声明计数 vs 全部分片消息合计.

    只在所有声明分片都已分析且读取无错误时判定计数不一致；否则记 WARN
    未比较，避免把部分读取结果当成数据缺失。
    """
    if not members:
        return
    rep_part, rep = members[0]
    dirs = list(dict.fromkeys(
        str(Path(item)) for item in (rep_part.get('device_dirs') or [])))
    if not dirs:
        dirs = [str(Path(rep_part.get('path') or '.').parent)]
    identity = _recording_identity(rep_part)
    recording_uuid = str(identity.get('uuid') or '').strip()
    recording_stamp = str(identity.get('stamp') or '').strip()
    recording_start = _recording_start_text(identity)
    counts, complete = _aggregate_recording_counts(members)
    checked = set()
    for directory in dirs:
        meta_path, meta_data = select_recording_meta(
            Path(directory), recording_uuid or None, recording_start or None,
            recording_stamp or None)
        if not meta_data or not is_flat_mcap_meta(meta_data):
            continue
        key = str(Path(meta_path))
        if key in checked:
            continue
        checked.add(key)
        device = meta_data.get('device') if isinstance(meta_data.get('device'), dict) else {}
        name = str(device.get('name') or '').strip()
        serial = str(device.get('serial_number') or '').strip()
        device_key = _match_count_device(counts, name, serial)
        if device_key is None:
            rep.meta_integrity.append(MetaIssue(
                'statistics', 'statistics.counts',
                identify_product(name) or 'UNKNOWN',
                '该设备整次录制MCAP消息计数', '未找到，未比较', 'WARN',
                str(meta_path)))
            continue
        declared = _declared_recording_parts(meta_data, Path(directory))
        analyzed = _analyzed_sources_for_device(members, device_key)
        missing = sorted(declared - analyzed)
        is_complete = bool(complete.get(device_key, True)) and not missing
        report = check_container_meta(
            meta_data, str(meta_path), base_dir=Path(directory),
            counts_by_stream=dict(counts.get(device_key) or {}),
            counts_complete=is_complete, missing_parts=missing)
        rep.meta_integrity.extend(report.items)
    if not checked:
        _apply_embedded_recording_meta_checks(members, counts, complete)


def apply_recording_window_checks(results: List[PartResult],
                                  parts: List[Dict]) -> None:
    """整次录制的音视频首尾核对；GUI 与 CLI 在报告生成前共同调用.

    音频包裹视频只在整次录制首尾判定一次，不再逐分片判定；录制起止用实际
    相机 CSV 首尾与 meta recording 起止比较。结果挂在每组首个 Part 上。
    """
    if not results:
        return
    groups = collections.OrderedDict()
    for position, result in enumerate(results):
        part = parts[position] if position < len(parts) else {'path': result.path}
        groups.setdefault(_recording_group_key(part), []).append((part, result))
    for members in groups.values():
        try:
            _apply_recording_group_checks(members)
        except Exception as exc:  # noqa: BLE001
            members[0][1].notices.append(
                f'整次录制首尾核对失败：{describe_exception(exc)}')
        try:
            _apply_recording_meta_checks(members)
        except Exception as exc:  # noqa: BLE001
            members[0][1].notices.append(
                f'整次录制元数据计数核对失败：{describe_exception(exc)}')


def _mcap_role_for_device(device: str, role: str) -> str:
    """结合设备身份重映射 mcap 相机角色, 避免多设备同名 topic (/camera/left) 互相覆盖.

    - EGO (双目): left→left_rgb, right→right_rgb
    - WristCam-L : 任意相机路 → wrist_left
    - WristCam-R : 任意相机路 → wrist_right
    其它设备保持原角色.
    """
    d = (device or "").upper()
    if "WRISTCAM-L" in d or d.startswith("WRISTCAM_L") or d == "WRISTCAM-L":
        return "wrist_left"
    if "WRISTCAM-R" in d or d.startswith("WRISTCAM_R") or d == "WRISTCAM-R":
        return "wrist_right"
    # EGO 双目及其它: 用 topic 推导的 role (left_rgb / right_rgb / ...)
    return role


def _analyze_session(part: Dict, opt: Dict) -> PartResult:
    """多设备会话 part: 混合源分析.

    EGO 双目时间戳来自 .mcap (extract_mcap_timestamps), 腕带相机来自 mp4/CSV,
    IMU 按设备拆分 (mcap 设备取 mcap IMU, CSV 设备取 imu 文件). 合并后统一跑测试.
    """
    from ego_checker.media.video import extract_mcap_sensor_timestamps
    read_options = {"checkpoint": opt["_read_checkpoint"]} if opt.get("_read_checkpoint") else {}
    res = PartResult(name=part["name"], path=part["path"], multi_device=True,
                     session_info=part.get("session_info", {}),
                     frequency_cache=_shared_frequency_cache(opt))
    res.data_folder = str(part["path"].name)
    res.data_dirs = ([str(Path(path)) for path in part.get("device_dirs") or []]
                     or [str(part["path"])])
    imu_merged: List[int] = []
    imu_source_maps_by_device: Dict[str, List[SourceRowIndex]] = collections.defaultdict(list)
    device_keys = _session_device_keys(part)
    camera_sources = []
    mcap_audio_streams = {}
    glove_streams_by_device = collections.defaultdict(list)
    glove_checks_by_device = collections.defaultdict(list)

    # 同设备同相机只允许一个来源。先检查完整来源清单，避免拼接或后写覆盖。
    declared_sources = collections.defaultdict(list)
    for role, files in part.get("camera_entries") or list(part["cameras"].items()):
        for source in files:
            dev = device_keys.get(Path(source), _imu_device_name(Path(source)))
            declared_sources[(dev, _mcap_role_for_device(dev, role))].append(Path(source))
    conflicts = [(identity, paths) for identity, paths in declared_sources.items() if len(paths) > 1]
    if conflicts:
        res.error = "；".join(
            f"相机来源冲突({dev}/{role})：" + "、".join(str(p) for p in paths)
            for (dev, role), paths in conflicts)
        return res

    # 1) mcap 设备: 提取相机 + IMU (相机角色结合设备身份重映射, 避免同名覆盖)
    for mc in part.get("mcaps", []):
        event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='MCAP共享扫描', source=mc)
        dev = device_keys.get(Path(mc), _imu_device_name(Path(mc)))
        metadata = {}
        try:
            metadata = audio_validation.metadata_for(mc)
        except (AnalysisStopped, MemoryError):
            raise
        except Exception as exc:  # noqa: BLE001 - metadata is optional for sensor analysis
            res.notices.append(f"MCAP内嵌元数据读取失败，按无元数据分析：{exc}")
        try:
            cams_ts, imu_ts, grip_ts = extract_mcap_sensor_timestamps(mc, isolate_camera_errors=True, **read_options)
        except AnalysisStopped:
            raise
        except Exception as e:  # noqa: BLE001
            res.error = (res.error + f" MCAP提取失败({Path(mc).name}):{e}").strip()
            res.imu_error = (res.imu_error + f" MCAP源读取不完整: {mc}: {e}").strip()
            res.camera_source_errors.append(f'{mc}: {e}')
            continue
        _save_mcap_sensor_timelines(res, Path(mc), cams_ts, imu_ts, grip_ts,
                                    getattr(imu_ts, 'sei_timelines', None))
        local_glove = getattr(imu_ts, "glove_streams", [])
        if local_glove:
            local_summaries, local_checks = _check_glove_streams(local_glove, metadata)
            for summary in local_summaries:
                summary["device"] = dev
            for check in local_checks:
                check["device"] = dev
            glove_streams_by_device[dev].extend(local_summaries)
            glove_checks_by_device[dev].extend(local_checks)

        res.device_metadata_by_device[dev] = metadata
        res.imu_export_tokens[dev] = basis_file_token(
            getattr(imu_ts, 'timestamp_bases', ()))
        res.source_read_audits[str(Path(mc))] = getattr(imu_ts, 'read_audit', {})
        _extend_notices(res, imu_ts)
        for role, info in (getattr(imu_ts, 'sei_align_audit', {}) or {}).items():
            _merge_sei_audit(res, _mcap_role_for_device(dev, role), info)
        mcap_audio_streams[Path(mc)] = getattr(imu_ts, "audio_streams", None)
        if getattr(imu_ts, "jd_layout", False):
            from ego_checker.data.jd import CAMERA_ROLES
            missing = [role for role in CAMERA_ROLES.values() if not cams_ts.get(role)]
            if not imu_ts:
                missing.append("imu")
            if missing:
                res.required_streams_missing.extend(f"{dev}:{role}" for role in missing)
                res.checks["required_streams"] = False
        # 单目腕带: 若设备是腕带, 只取一路相机映射为 wrist_left/right
        for role, ts in cams_ts.items():
            base_role = _mcap_role_for_device(dev, role)
            camera_sources.append((base_role, dev, Path(mc), ts, list(range(len(ts))),
                                   getattr(imu_ts, 'camera_errors', {}).get(role, ''),
                                   [{"path": str(mc), "kind": "mcap_sensor", "role": role}]))
        if imu_ts:
            _record_imu_frequency(res, Path(mc), imu_ts, dev)
            res.imu_order_valid = res.imu_order_valid and getattr(
                imu_ts, "order_valid", all(b >= a for a, b in zip(imu_ts, imu_ts[1:])))
            res.imu_by_device.setdefault(dev, []).extend(imu_ts)
            imu_source_maps_by_device[dev].append(
                _source_row_map(imu_ts, range(len(imu_ts))))
            imu_merged.extend(imu_ts)
            normalized_sources = imu_source_sequences(imu_ts)
            res.imu_drop_sources.extend(normalized_sources)
            res.imu_drop_sources_by_device.setdefault(dev, []).extend(normalized_sources)
        if grip_ts:
            _record_grip_frequency(res, Path(mc), dev, grip_ts)
            res.grip_by_device.setdefault(dev, []).extend(grip_ts)
            source_sequences = getattr(grip_ts, "source_sequences", None) or [list(grip_ts)]
            normalized_sources = [normalize_ts(list(source))
                                  for source in source_sequences if source]
            res.grip_drop_sources.extend(normalized_sources)
            res.grip_drop_sources_by_device.setdefault(dev, []).extend(normalized_sources)

    # 2) CSV 相机 (腕带)
    camera_entries = part.get("camera_entries") or list(part["cameras"].items())
    for role, files in camera_entries:
        if not files:
            continue
        dev = device_keys.get(Path(files[0]), _imu_device_name(Path(files[0])))
        ts_all: List[int] = []
        rows_all: List[int] = []
        err = ""
        source_entries: List[Dict] = []
        for f in files:
            event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='相机', source=f)
            if f in part.get("jd_sources", []) and f.suffix.lower() == ".mp4":
                kind = "jd_pts"
                from ego_checker.data.jd import read_camera_pts
                t, r_, e = read_camera_pts(f)
            elif f.suffix.lower() == ".mcap":
                kind = "depth_mcap"
                # depth等MCAP相机严格读取消息字段1，不回退log_time。
                from ego_checker.media.video import extract_depth_timestamps
                t, r_, e = extract_depth_timestamps(f, **read_options)
                _extend_notices(res, t)
                for info in (getattr(t, 'sei_align_audit', {}) or {}).values():
                    _merge_sei_audit(res, role, info)
                if not e and role.split('__', 1)[0] == 'depth':
                    _save_mcap_timeline(
                        res, f, 'depth', t, field1=True,
                        sei_timestamps=(getattr(t, 'sei_timelines', {}) or {}).get('depth'))
            elif f.name.lower().endswith(FRAMES_SUFFIX):
                kind = "frames_csv"
                t, r_, e = _read_frames_csv(f, **read_options)
            else:
                kind = "csv"
                t, r_, e = read_csv_timestamps(f, drop_negative_col=PRESENTATION_COL, **read_options)
            source_entries.append({"path": str(f), "kind": kind})
            res.source_read_audits[str(Path(f))] = dict(getattr(t, "read_audit", {}),
                error=e or getattr(t, "read_audit", {}).get("error", ""))
            if e:
                err = (err + " " + e).strip()
                continue
            ts_all.extend(t)
            rows_all.extend(r_)
        base_role = _mcap_role_for_device(dev, role)
        camera_sources.append((base_role, dev, Path(files[0]), ts_all, rows_all, err,
                               source_entries))

    role_counts = collections.Counter(source[0] for source in camera_sources)
    source_groups = collections.defaultdict(list)
    for base_role, dev, source, *_rest in camera_sources:
        source_groups[(dev, base_role)].append(source)
    conflicts = [(identity, paths) for identity, paths in source_groups.items() if len(paths) > 1]
    if conflicts:
        res.error = "；".join(
            f"相机来源冲突({dev}/{role})：" + "、".join(str(p) for p in paths)
            for (dev, role), paths in conflicts)
        return res
    for base_role, dev, source, timestamps, rows, err, source_entries in camera_sources:
        role = (_session_role_key(base_role, dev)
                if role_counts[base_role] > 1 else base_role)
        if role in res.cameras:
            res.error = f"相机设备键冲突：{dev}/{base_role}；来源 {source} 与 {res.cameras[role].file}"
            return res
        if not timestamps:
            res.error = (res.error + f" 相机{dev}:{base_role}无数据").strip()
        label = ROLE_LABELS.get(base_role, base_role)
        if role_counts[base_role] > 1:
            label = f"{dev} {label}"
        res.cameras[role] = CameraData(
            role=role, label=label, file=source, timestamps=timestamps,
            rows=rows, n_rows=len(timestamps), error=err)
        if source_entries:
            res.capture_sources[role] = source_entries
        res.camera_device_by_role[role] = dev

    # 3) CSV IMU (腕带), 按设备拆分
    for f in part["imu"]:
        dev = device_keys.get(Path(f), _imu_device_name(f))
        event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='IMU', source=f)
        t, rows, e = read_imu_timestamps(f, checkpoint=opt.get("_read_checkpoint"))
        res.source_read_audits[str(Path(f))] = dict(getattr(t, "read_audit", {}),
            error=e or getattr(t, "read_audit", {}).get("error", ""))
        if e:
            res.imu_error = (res.imu_error + f" {f}: {e}").strip()
            continue
        _record_imu_frequency(res, Path(f), t, dev)
        imu_merged.extend(t)
        normalized_sources = imu_source_sequences(t)
        res.imu_order_valid = res.imu_order_valid and all(
            all(b >= a for a, b in zip(source, source[1:]))
            for source in normalized_sources)
        res.imu_by_device.setdefault(dev, []).extend(t)
        imu_source_maps_by_device[dev].append(_source_row_map(t, rows))
        res.imu_drop_sources.extend(normalized_sources)
        res.imu_drop_sources_by_device.setdefault(dev, []).extend(normalized_sources)

    imu_merged = normalize_ts(imu_merged)
    res.imu = imu_merged if imu_merged else None
    if res.imu_by_device:
        res.imu_by_device = {dev: normalize_ts(t)
                             for dev, t in res.imu_by_device.items() if t}
        res.imu_row_by_timestamp_by_device = {
            dev: maps[0] for dev, maps in imu_source_maps_by_device.items()
            if len(maps) == 1
        }

    # 4) grip (夹爪) 额外时间戳流
    grip_ts: List[int] = []
    for f in part.get("extra", {}).get("grip", []):
        t, _, e = read_csv_timestamps(f, **read_options)
        if e:
            res.imu_error = (res.imu_error + " grip:" + e).strip()
        grip_ts.extend(t)
        dev = device_keys.get(Path(f), _imu_device_name(f))
        if t:
            _record_grip_frequency(res, Path(f), dev, t)
        res.grip_by_device.setdefault(dev, []).extend(t)
        normalized_source = normalize_ts(t)
        if normalized_source:
            res.grip_drop_sources.append(normalized_source)
            res.grip_drop_sources_by_device.setdefault(dev, []).append(normalized_source)
    if res.grip_by_device:
        res.grip_by_device = {
            dev: list(normalize_ts(timestamps))
            for dev, timestamps in res.grip_by_device.items() if timestamps
        }
        if len(res.grip_by_device) == 1:
            res.grip = next(iter(res.grip_by_device.values()))
    elif grip_ts:
        res.grip = list(normalize_ts(grip_ts))

    audio_options = dict(opt)
    audio_options["_mcap_audio_streams"] = mcap_audio_streams
    _load_audio(part, res, audio_options)

    for c in res.cameras.values():
        c.timestamps = normalize_ts(c.timestamps)
        c.record_retained_edges()
    res.glove_streams = [dict(report_summary=item)
                         for streams in glove_streams_by_device.values()
                         for item in streams]
    res.glove_checks = [item for checks in glove_checks_by_device.values()
                        for item in checks]
    for device, metadata in res.device_metadata_by_device.items():
        glove_profile = metadata.get('glove', {}) if isinstance(metadata, dict) else {}
        if not isinstance(glove_profile, dict) or glove_profile.get('enabled') is not True:
            continue
        for side, label in (('L', 'left'), ('R', 'right')):
            for sensor, field in (('imu', f'written_{label}'),
                                  ('force', f'force_written_{label}')):
                expected = glove_profile.get(field)
                present = any(item['side'] == side and item['sensor'] == sensor
                              for item in glove_streams_by_device.get(device, []))
                if isinstance(expected, int) and expected > 0 and not present:
                    res.glove_checks.append(dict(device=device, side=side, sensor=sensor,
                                                 nodes=0, count=0, expected=expected,
                                                 status='FAIL'))

    _load_video_durations(res, log=opt.get('_analysis_log'))

    if not res.cameras:
        res.error = "无有效相机数据"
        return res
    if not res.firmware:
        res.firmware = (_session_firmware_summary(part, device_keys)
                        or _firmware_from_meta(part["path"]))
    return _run_checks(res, opt)


def _analyze_mcap(part: Dict, opt: Dict) -> PartResult:
    """mcap part: 提取各相机视频时间戳及可用 IMU/音频，运行通用检查。"""
    from ego_checker.media.video import extract_mcap_sensor_timestamps
    read_options = {"checkpoint": opt["_read_checkpoint"]} if opt.get("_read_checkpoint") else {}
    mcap_path = part["mcap"]
    res = PartResult(name=part["name"], path=part["path"],
                     session_info=part.get("session_info", {}),
                     frequency_cache=_shared_frequency_cache(opt))
    res.data_folder = str(part["path"].parent.name)
    dev = _imu_device_name(Path(mcap_path))
    if dev and dev not in res.device_labels:
        res.device_labels.append(dev)
    res.data_dirs = [str(part["path"])]
    metadata = {}
    try:
        metadata = audio_validation.metadata_for(mcap_path)
    except (AnalysisStopped, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001 - metadata is optional for sensor analysis
        res.notices.append(f"MCAP内嵌元数据读取失败，按无元数据分析：{exc}")
    if isinstance(metadata, dict) and metadata:
        res.device_metadata_by_device[dev] = metadata
    try:
        event(opt.get('_analysis_log'), '读取开始', part=res.name, kind='MCAP共享扫描', source=mcap_path)
        cams_ts, imu_ts, grip_ts = extract_mcap_sensor_timestamps(mcap_path, isolate_camera_errors=True, **read_options)
    except AnalysisStopped:
        raise
    except Exception as e:  # noqa: BLE001
        if opt.get('_analysis_log'):
            import traceback
            opt['_analysis_log']('[读取异常] MCAP\n' + traceback.format_exc())
        res.error = f"MCAP 提取失败: {e}"
        return res
    if not cams_ts:
        res.error = "MCAP 未提取到相机时间戳"
        return res
    glove_streams = getattr(imu_ts, "glove_streams", [])
    summaries, checks = _check_glove_streams(glove_streams, metadata)
    res.glove_streams = [dict(report_summary=item) for item in summaries]
    res.glove_checks = checks
    _save_mcap_sensor_timelines(res, mcap_path, cams_ts, imu_ts, grip_ts,
                                getattr(imu_ts, 'sei_timelines', None))
    res.imu_export_tokens[''] = basis_file_token(
        getattr(imu_ts, 'timestamp_bases', ()))
    res.source_read_audits[str(Path(mcap_path))] = getattr(imu_ts, 'read_audit', {})
    _extend_notices(res, imu_ts)
    for role, info in (getattr(imu_ts, 'sei_align_audit', {}) or {}).items():
        _merge_sei_audit(res, role, info)
    for role, ts in cams_ts.items():
        res.cameras[role] = CameraData(
            role=role, label=ROLE_LABELS.get(role, role),
            file=mcap_path, timestamps=ts, rows=list(range(len(ts))),
            n_rows=len(ts), error=getattr(imu_ts, 'camera_errors', {}).get(role, ''))
        res.capture_sources[role] = [
            {"path": str(mcap_path), "kind": "mcap_sensor", "role": role}]
    res.imu_order_valid = getattr(imu_ts, "order_valid", all(b >= a for a, b in zip(imu_ts, imu_ts[1:])))
    res.imu_drop_sources = imu_source_sequences(imu_ts)
    res.imu = list(imu_ts) if imu_ts else None
    if imu_ts:
        _record_imu_frequency(res, Path(mcap_path), imu_ts)
    res.imu_row_by_timestamp = _source_row_map(
        imu_ts, range(len(imu_ts))) if imu_ts else {}
    grip_sources = getattr(grip_ts, "source_sequences", None) or ([list(grip_ts)] if grip_ts else [])
    res.grip_drop_sources = [normalize_ts(list(source))
                             for source in grip_sources if source]
    res.grip = list(normalize_ts(grip_ts)) if grip_ts else None
    if grip_ts:
        _record_grip_frequency(res, Path(mcap_path), timestamps=grip_ts)
    audio_options = dict(opt)
    audio_options["_mcap_audio_streams"] = {
        Path(mcap_path): getattr(imu_ts, "audio_streams", None),
    }
    _load_audio(part, res, audio_options)
    _load_video_durations(res, log=opt.get('_analysis_log'))
    if not res.firmware:
        res.firmware = _firmware_from_meta(part["path"])
    result = _run_checks(res, opt)

    # MCAP 没有可用消息时，通用检查会把可选 IMU 视为跳过。若设备元数据明确
    # 声明流已启用，则缺失必须是数据失败，并保留具体缺流名称供报告解释。
    meta = metadata
    streams = meta.get("streams", {}) if isinstance(meta, dict) else {}
    role_by_stream = {
        "color_left": "left_rgb",
        "color_right": "right_rgb",
        "color_up": "up_rgb",
        "depth_rgb": "depth_rgb",
        "depth": "depth",
    }
    for stream_name, role in role_by_stream.items():
        profile = streams.get(stream_name, {}) if isinstance(streams, dict) else {}
        if isinstance(profile, dict) and profile.get("enabled") is True and role not in result.cameras:
            result.required_streams_missing.append(role)
    imu_profile = streams.get("imu", {}) if isinstance(streams, dict) else {}
    if isinstance(imu_profile, dict) and imu_profile.get("enabled") is True and not result.imu:
        result.required_streams_missing.append("imu")
    if getattr(imu_ts, "jd_layout", False):
        from ego_checker.data.jd import CAMERA_ROLES
        for role in (*CAMERA_ROLES.values(), "imu"):
            present = bool(result.imu) if role == "imu" else role in result.cameras
            if not present and role not in result.required_streams_missing:
                result.required_streams_missing.append(role)
    if result.required_streams_missing:
        result.checks["required_streams"] = False
    return result


def _run_checks(res: PartResult, opt: Dict) -> PartResult:
    """在 res.cameras / res.imu 已就绪后, 统一执行 8 项检查并汇总异常帧."""
    log = opt.get('_analysis_log')
    event(log, '检查进度', part=res.name, step='频率与配置核对')
    res.imu_frequency_audit = []
    res.imu_frequency_validation_errors = []
    for profile in res.imu_frequency_profiles:
        device = profile['device']
        sources = (res.imu_drop_sources_by_device.get(device, []) if device
                   else res.imu_drop_sources)
        rows = audit_magnetic_frequency(profile, sources)
        res.imu_frequency_audit.extend(rows)
        res.imu_frequency_validation_errors.extend(
            f'{device or "当前设备"}: {profile["configuration_source"]}: {error}'
            for error in profile['configuration_errors'])
        res.imu_frequency_validation_errors.extend(
            f'{device or "当前设备"}/{row["sensor"]}: {row["reason"]}；{row["configuration_source"]}'
            for row in rows if row['status'] == 'ERROR')
    if res.imu_frequency_profiles:
        res.checks['imu_frequency'] = not res.imu_frequency_validation_errors
    invalid = {role: f'{camera.file}: {camera.error or "相机无数据"}'
               for role, camera in res.cameras.items()
               if camera.error or not camera.timestamps}
    cameras = {role: camera for role, camera in res.cameras.items() if role not in invalid}
    camera_errors = [f'{role}: {error}' for role, error in invalid.items()]
    if camera_errors:
        res.error = (res.error + ' 相机输入未完整读取：' + '；'.join(camera_errors)).strip()
        for role, error in invalid.items():
            for kind in ('interval', 'rgb_drop', 'imu_sync', 'grip_sync'):
                res.unavailable_checks[f'{kind}_{role}'] = error
        res.unavailable_checks['rgb_drop'] = '；'.join(camera_errors)
        res.notices.append('相机异常已隔离，完整来源继续独立检查；异常段不参与跨段补偿、SEI对齐及组帧截图。')
    if res.camera_source_errors:
        res.unavailable_checks['rgb_drop'] = '；'.join(camera_errors + res.camera_source_errors)

    def available(key, roles):
        errors = ([f'{role}: {invalid[role]}' for role in roles if role in invalid]
                  + res.camera_source_errors)
        if errors:
            res.unavailable_checks[key] = '；'.join(errors)
        return not errors

    if res.imu_error:
        res.invalidate_imu_results()
    adaptive = bool(opt.get("adaptive_thresholds", False))
    res.depth_sync_enabled = bool(opt.get("depth_sync", True))
    res.depth_sync_threshold_us = _depth_sync_threshold_us(adaptive, opt.get('depth_sync_ms', 5.0))
    if not res.depth_sync_enabled and any(
            role.split('__', 1)[0] == 'depth' for role in res.cameras):
        res.notices.append('Depth 相机间同步未测试（用户关闭）；Depth RGB 仅与左、右、上三目比较，'
                           '不含 Depth；鱼眼内部同步及其它检查照常执行。')
    interval_ms = opt.get("interval_ms", INTERVAL_WAVE_MS)
    row_align_ms = opt.get("row_align_ms", ROW_ALIGN_THRESHOLD_US / US_PER_MS)
    cam_sync_ms = opt.get("cam_sync_ms", CAM_SYNC_THRESHOLD_US / US_PER_MS)
    imu_sync_ms = opt.get("imu_sync_ms", IMU_SYNC_THRESHOLD_US / US_PER_MS)
    rgb_drop_mult = opt.get("rgb_drop_mult", RGB_DROP_MULTIPLIER)
    rgb_drop_threshold_us = _absolute_drop_threshold_us(opt, "rgb_drop_ms")

    def guard(keys, label, fn):
        # 评估参数相关计算失败时仅该检查项报错，完好数据继续分析，不中断整体。
        try:
            return fn()
        except (AnalysisStopped, MemoryError):
            raise
        except Exception as exc:  # noqa: BLE001
            reason = f'{label}计算失败：{describe_exception(exc)}'
            for key in keys:
                res.unavailable_checks.setdefault(key, reason)
            res.notices.append(reason)
            return None

    # 时长 / 帧率 (以首个相机为参考)
    if cameras:
        first_role = next(iter(cameras))
        ref = cameras[first_role]
        if len(ref.timestamps) >= 2:
            end = ref.timestamps[-1]
            intervals = len(ref.timestamps) - 1
            # 末行时间戳量级异常（如写中断残留的截断半行）时回退末第二行：
            # 偏差约一个帧周期，避免负时长污染采集时长总和；原始记录仍全量参与其它检查。
            if end < ref.timestamps[-2] / 10 or end > ref.timestamps[-2] * 10:
                end = ref.timestamps[-2]
                intervals -= 1
                res.duration_note = (
                    f'末行时间戳{ref.timestamps[-1]}µs量级异常，'
                    f'时长计算至末第二行{end}µs（偏差约一个帧周期）')
                res.notices.append(res.duration_note)
            res.duration_s = (end - ref.timestamps[0]) / 1e6
            if res.duration_s > 0:
                res.fps = intervals / res.duration_s

    # 自适应阈值: 帧率基准优先取录制配置，配置缺失时才用实测帧率。
    # 计算失败时回退固定阈值，不中断其它检查。
    if adaptive:
        def _adaptive_thresholds():
            nonlocal interval_ms, row_align_ms, cam_sync_ms, imu_sync_ms
            threshold_fps = _configured_fps(cameras, res) or res.fps
            interval_ms = _adaptive_rate_threshold_ms(threshold_fps)
            row_align_ms = _adaptive_rate_threshold_ms(threshold_fps)
            cam_sync_ms = _adaptive_cam_sync_ms_single({
                role: camera for role, camera in cameras.items() if res.depth_sync_enabled
                or role.split('__', 1)[0] != 'depth'})
            if not res.imu_error and not res.imu_frequency_error:
                imu_sync_ms = _adaptive_imu_sync_ms(res.imu_frequency_hz)
        guard([], '自适应阈值', _adaptive_thresholds)

    event(log, '检查进度', part=res.name, step='相机帧数、帧间隔与同行对齐')
    depth_roles = [role for role in ('depth', 'depth_rgb') if role in res.cameras]
    fisheye_roles = [role for role in res.cameras if role not in depth_roles]
    # 多设备会话：帧数对齐与同行对齐只在各设备自己的相机组内比较，不跨设备取差值。
    # 单目设备组内没有第二路相机可比，按跳过处理且不计入失败。
    device_groups = _camera_device_groups(cameras, res.camera_device_by_role)
    if device_groups:
        device_ok = True
        for device, device_roles in device_groups.items():
            device_cameras = {role: cameras[role] for role in device_roles}
            if len(device_roles) < 2:
                reason = f'{device or "归属未知设备"}为单目相机，组内无第二路可比，跳过帧数对齐与同行对齐'
                res.frame_count_skipped_devices[device] = reason
                res.notices.append(reason)
                continue
            if available('frame_count', device_roles):
                frame_count = check_frame_count(device_cameras)
                res.frame_count_by_device[device] = frame_count
                if not frame_count.passed:
                    device_ok = False
            row_roles = [role for role in device_roles if role != 'depth']
            if len(row_roles) >= 2 and available('row_align', row_roles):
                row_align = check_row_align(
                    {role: cameras[role] for role in row_roles},
                    threshold_us=int(row_align_ms * US_PER_MS))
                res.row_align_by_device[device] = row_align
                if not row_align.passed:
                    device_ok = False
        res.checks['frame_count'] = device_ok
        res.checks['row_align'] = device_ok
    else:
        if available('frame_count', res.cameras):
            res.frame_count = check_frame_count(cameras)
            res.checks["frame_count"] = res.frame_count.passed
        if depth_roles and fisheye_roles:
            for group, roles in (('depth', depth_roles), ('fisheye', fisheye_roles)):
                if available(f'frame_count_{group}', roles):
                    frame_count = check_frame_count({role: cameras[role] for role in roles})
                    res.frame_count_groups[group] = frame_count
                    res.checks[f'frame_count_{group}'] = frame_count.passed

        row_roles = (fisheye_roles if 'depth' in res.cameras and 'depth_rgb' in res.cameras
                     else [role for role in res.cameras if role != 'depth'])
        if available('row_align', row_roles):
            res.row_align = check_row_align(
                {role: cameras[role] for role in row_roles}, threshold_us=int(row_align_ms * US_PER_MS))
            res.checks["row_align"] = res.row_align.passed

    # 理论间隔优先取录制配置帧率；配置缺失或无效时才按时间戳推定。
    configured_rates = {}
    for role, c in cameras.items():
        def _interval(role=role, c=c):
            expected = _configured_expected_us(c, role, res)
            configured_rates[role] = expected
            res.intervals[role] = check_interval(
                c, threshold_us=int(interval_ms * US_PER_MS), expected_us=expected)
            res.checks[f"interval_{role}"] = res.intervals[role].passed
        guard([f'interval_{role}'], f'相机{role}帧间隔', _interval)

    # 相机基准同步: 含深度流的产品按「同步组」计算
    # (Depth基准/Depth RGB基准/鱼眼组),
    # 其它数据保持原「全组两两最近邻」逻辑不变
    event(log, '检查进度', part=res.name, step='相机同步')
    def _cam_sync_stage():
        pair_groups = _cam_sync_pair_groups(
            res.cameras, adaptive=adaptive, depth_sync=res.depth_sync_enabled,
            depth_sync_ms=res.depth_sync_threshold_us / US_PER_MS)
        if pair_groups is not None:
            for group, pairs in pair_groups.items():
                roles = {role for pair in pairs for role in pair[:2]}
                if available(f'cam_sync_group_{group}', roles):
                    res.cam_sync_groups[group] = _cam_sync_by_pairs(
                        cameras, pairs, directed=(group != 'fisheye'))
                    res.cam_sync.update(res.cam_sync_groups[group])
            res.cam_sync_grouped = True
        else:
            sync_roles = [role for role in res.cameras if res.depth_sync_enabled
                          or role.split('__', 1)[0] != 'depth']
            if available('cam_sync', sync_roles):
                res.cam_sync = check_cam_sync(
                    {role: cameras[role] for role in sync_roles},
                    threshold_us=int(cam_sync_ms * US_PER_MS))
            else:
                for role in sync_roles:
                    res.unavailable_checks[f'cam_sync_{role}'] = res.unavailable_checks['cam_sync']
        for role, sr in res.cam_sync.items():
            res.checks[f"cam_sync_{role}"] = sr.passed
        for group, sync_results in res.cam_sync_groups.items():
            res.checks[f"cam_sync_group_{group}"] = all(
                item.passed for item in sync_results.values())
    guard([f'cam_sync_{role}' for role in cameras], '相机同步', _cam_sync_stage)

    event(log, '检查进度', part=res.name, step='IMU同步')
    def _imu_sync_stage():
        if res.imu_error:
            pass  # 本 Part 的 IMU 输入未完整读取，不用前缀或其它来源替代。
        elif res.multi_device or res.camera_device_by_role:
            # 多设备会话中，每路相机只与所属设备的 IMU 时钟比较。本设备没有
            # IMU 时保留为无匹配，不得退回合并池借用其它设备的时钟。
            res.imu_sync = {}
            for device in dict.fromkeys(res.camera_device_by_role.get(role, "") for role in cameras):
                device_cameras = {role: camera for role, camera in cameras.items()
                                  if res.camera_device_by_role.get(role, "") == device}
                if device in res.imu_frequency_error_by_device:
                    for role in device_cameras:
                        res.unavailable_checks[f'imu_sync_{role}'] = res.imu_frequency_error_by_device[device]
                    continue
                timestamps = res.imu_by_device.get(device, [])
                device_threshold_ms = (_adaptive_imu_sync_ms(
                    res.imu_frequency_hz_by_device.get(device))
                                       if adaptive else imu_sync_ms)
                sync = check_imu_sync(
                    device_cameras, timestamps,
                    threshold_us=int(device_threshold_ms * US_PER_MS),
                    source_rows=res.imu_row_by_timestamp_by_device.get(device),
                )
                res.imu_sync.update(sync)
            res.imu_sync = {role: res.imu_sync[role] for role in cameras if role in res.imu_sync}
        elif res.imu_frequency_error:
            for role in cameras:
                res.unavailable_checks[f'imu_sync_{role}'] = res.imu_frequency_error
        else:
            res.imu_sync = check_imu_sync(cameras, res.imu or [],
                                          threshold_us=int(imu_sync_ms * US_PER_MS),
                                          source_rows=res.imu_row_by_timestamp)
        for role, sr in res.imu_sync.items():
            res.checks[f"imu_sync_{role}"] = sr.passed
    guard([f'imu_sync_{role}' for role in cameras], 'IMU同步', _imu_sync_stage)

    event(log, '检查进度', part=res.name, step='夹爪同步与各流连续性')
    # 夹爪同步仅匹配相机所属设备；多设备缺少归属时不猜测、不借用其它夹爪时钟。
    def _grip_sync_stage():
        res.grip_sync = {}
        if res.camera_device_by_role:
            for role, camera in cameras.items():
                device = res.camera_device_by_role.get(role, "")
                timestamps = res.grip_by_device.get(device, [])
                if not timestamps:
                    continue
                frequency = res.grip_frequency_hz_by_device.get(device)
                error = res.grip_frequency_error_by_device.get(device)
                if not error and frequency is None:
                    error = f'{device or "归属未知设备"}缺少夹爪配置频率且无法推算；不借用其它设备配置'
                    res.grip_frequency_error_by_device[device] = error
                if error:
                    res.unavailable_checks[f'grip_sync_{role}'] = error
                    continue
                sync = check_grip_sync({role: camera}, timestamps, frequency_hz=frequency,
                                       frequency_source=res.grip_frequency_source_by_device.get(device, ''))
                if role in sync:
                    res.grip_sync[role] = sync[role]
        elif res.grip:
            if not res.grip_frequency_error and res.grip_frequency_hz is None:
                res.grip_frequency_error = '缺少夹爪配置频率且无法按时间戳推算'
            if res.grip_frequency_error:
                for role in cameras:
                    res.unavailable_checks[f'grip_sync_{role}'] = res.grip_frequency_error
            else:
                res.grip_sync = check_grip_sync(cameras, res.grip, frequency_hz=res.grip_frequency_hz,
                                               frequency_source=res.grip_frequency_source)
        for role, sr in res.grip_sync.items():
            res.checks[f"grip_sync_{role}"] = sr.passed
    _check_step(log, res.name, '夹爪同步',
                lambda: guard([f'grip_sync_{role}' for role in cameras],
                              '夹爪同步', _grip_sync_stage))

    for role, c in cameras.items():
        # 丢帧阈值基准同样优先取录制配置帧率，配置缺失时才按时间戳推定。
        def _rgb_drop(role=role, c=c):
            exp = configured_rates.get(role)
            if exp is None:
                exp = expected_interval_us(c.timestamps)   # 无配置时的兜底：1/帧率
            res.rgb_drop[role] = check_rgb_drop(
                c, exp, multiplier=rgb_drop_mult, threshold_us=rgb_drop_threshold_us)
            res.checks[f"rgb_drop_{role}"] = res.rgb_drop[role].passed
        _check_step(log, res.name, f'相机{role}丢帧',
                    lambda: guard([f'rgb_drop_{role}'], f'相机{role}丢帧', _rgb_drop))

    def _imu_drop_stage():
        if res.imu_error:
            pass
        elif res.imu_frequency_error:
            res.checks["imu_frequency"] = False
        elif res.imu:
            imu_drop_mult = opt.get("imu_drop_mult", IMU_DROP_MULTIPLIER)
            imu_drop_threshold_us = _absolute_drop_threshold_us(opt, "imu_drop_ms")
            if len(res.imu_by_device) > 1:
                # 多设备: IMU 丢帧按设备拆分, 并计算多组 IMU 差值
                all_pass = True
                for dev, dts in res.imu_by_device.items():
                    if dev in res.imu_frequency_error_by_device:
                        res.checks['imu_frequency'] = False
                        all_pass = False
                        continue
                    sources = res.imu_drop_sources_by_device.get(dev) or [dts]
                    dr = check_imu_drop_sources(
                        sources, multiplier=imu_drop_mult,
                        frequency_hz=res.imu_frequency_hz_by_device.get(dev),
                        threshold_us=imu_drop_threshold_us)
                    res.imu_drop_by_device[dev] = dr
                    if not dr.passed:
                        all_pass = False
                res.checks["imu_drop"] = all_pass
                res.imu_groups_diff = check_imu_groups_diff(list(res.imu_by_device.values()))
            elif not res.imu_frequency_error_by_device:
                sources = res.imu_drop_sources or [res.imu]
                single_rate = res.imu_frequency_hz
                if single_rate is None and len(res.imu_frequency_hz_by_device) == 1:
                    single_rate = next(iter(res.imu_frequency_hz_by_device.values()))
                res.imu_drop = check_imu_drop_sources(
                    sources, multiplier=imu_drop_mult,
                    frequency_hz=single_rate,
                    threshold_us=imu_drop_threshold_us)
                res.checks["imu_drop"] = res.imu_drop.passed
            else:
                res.checks['imu_frequency'] = False
        else:
            res.checks["imu_drop"] = True
    _check_step(log, res.name, 'IMU丢帧',
                lambda: guard(['imu_drop', 'imu_frequency'], 'IMU丢帧', _imu_drop_stage))

    # grip (夹爪) 额外流连续性检查
    def _grip_drop_stage():
        grip_drop_threshold_us = _absolute_drop_threshold_us(opt, "grip_drop_ms")
        if res.grip_by_device:
            grip_mult = opt.get("grip_drop_mult", opt.get("imu_drop_mult", IMU_DROP_MULTIPLIER))
            all_pass = True
            for dev, timestamps in res.grip_by_device.items():
                sources = res.grip_drop_sources_by_device.get(dev) or [timestamps]
                dr = check_imu_drop_sources(
                    sources, multiplier=grip_mult, detect_duplicates=True,
                    stream_label=f"{dev}夹爪", deduplicate_sources=False,
                    infer_frequency=True, threshold_us=grip_drop_threshold_us)
                dr.role = "grip"
                dr.label = f"{dev}夹爪"
                for abnormal in dr.abnormal:
                    abnormal.cam = dr.label
                res.grip_drop_by_device[dev] = dr
                all_pass = all_pass and dr.passed
            combined = DropResult(role="grip", label="夹爪", passed=all_pass)
            drops = list(res.grip_drop_by_device.values())
            combined.total_frames = sum(dr.total_frames for dr in drops)
            combined.total_gaps = sum(dr.total_gaps for dr in drops)
            combined.total_lost_frames = sum(dr.total_lost_frames for dr in drops)
            combined.backstep_count = sum(dr.backstep_count for dr in drops)
            combined.duplicate_count = sum(dr.duplicate_count for dr in drops)
            combined.max_gap_us = max((dr.max_gap_us for dr in drops), default=0)
            combined.abnormal = [item for dr in drops for item in dr.abnormal]
            combined.detail = "; ".join(f"{dev}: {dr.detail}" for dev, dr in res.grip_drop_by_device.items())
            res.grip_drop = combined
            res.checks["grip_drop"] = all_pass
        elif (any(len(source) >= 2 for source in res.grip_drop_sources)
              or (res.grip and len(res.grip) >= 2)):
            grip_mult = opt.get("grip_drop_mult", opt.get("imu_drop_mult", IMU_DROP_MULTIPLIER))
            sources = res.grip_drop_sources or [res.grip]
            res.grip_drop = check_imu_drop_sources(
                sources, multiplier=grip_mult, detect_duplicates=True,
                stream_label="夹爪", deduplicate_sources=False,
                infer_frequency=True, threshold_us=grip_drop_threshold_us)
            res.grip_drop.role = "grip"
            res.grip_drop.label = "夹爪"
            res.checks["grip_drop"] = res.grip_drop.passed
    _check_step(log, res.name, '夹爪丢帧',
                lambda: guard(['grip_drop'], '夹爪丢帧', _grip_drop_stage))

    # PCM integrity is independent from diagnostic-only legacy audio PTS.
    # Never feed variable-size PCM packets to the fixed-period drop estimator.
    if not res.imu_error and not res.imu_order_valid:
        res.checks["imu_source_order"] = False

    # 汇总异常帧
    for key, item in (
            ("frame_count", res.frame_count),
            ("row_align", res.row_align),
    ):
        res.over_frames_by_check[key] = item.abnormal
    for role, it in res.intervals.items():
        res.over_frames_by_check[f"interval_{role}"] = it.abnormal
    for role, it in res.cam_sync.items():
        res.over_frames_by_check[f"cam_sync_{role}"] = it.abnormal
    for role, it in res.imu_sync.items():
        res.over_frames_by_check[f"imu_sync_{role}"] = it.abnormal
    for role, it in res.grip_sync.items():
        res.over_frames_by_check[f"grip_sync_{role}"] = it.abnormal
    for role, it in res.rgb_drop.items():
        res.over_frames_by_check[f"rgb_drop_{role}"] = it.abnormal
    if res.imu_drop_by_device:
        all_af: List[AbnormalFrame] = []
        for dev, dr in res.imu_drop_by_device.items():
            all_af.extend(dr.abnormal)
        res.over_frames_by_check["imu_drop"] = all_af
    elif res.imu_drop is not None:
        res.over_frames_by_check["imu_drop"] = res.imu_drop.abnormal

    res.checks_completed = True
    return res


# 流式分析保留的边界样本上限（严格固定，不足时判 UNVERIFIED，不外扩）。
BOUNDARY_CAM_SAMPLES = 12
BOUNDARY_IMU_SAMPLES = 1000
BOUNDARY_GRIP_SAMPLES = 10


def extract_boundary_samples(res: PartResult, *, boundary_only: bool = False) -> Dict:
    """保存跨段补偿所需的边界样本后，释放本段的大块时间戳.

    只保留尾部/头部固定条数；完整列表随后清空以便回收内存。样本不足或
    数据异常时标记 unverified，由跨段补偿判为 UNVERIFIED，不用外扩补齐。
    boundary_only 只固化跨段边界报告所需的相机首尾/样本与 IMU 来源首尾，
    不排序完整 IMU 序列，供异常段在释放前保留来源级证据。
    """
    if getattr(res, '_data_released', False):
        return res.boundary_samples
    samples = {
        'cameras': {},
        'imu_by_device': {},
        'camera_span': None,
        'imu_frequency_hz': res.imu_frequency_hz,
        'imu_frequency_hz_by_device': dict(res.imu_frequency_hz_by_device),
        'unverified': '',
    }
    for role, camera in res.cameras.items():
        timestamps = camera.timestamps
        if not timestamps:
            samples['cameras'][role] = dict(head=[], tail=[], count=0, error=camera.error)
            continue
        rows = camera.rows
        samples['cameras'][role] = dict(
            head=list(timestamps[:BOUNDARY_CAM_SAMPLES]),
            tail=list(timestamps[-BOUNDARY_CAM_SAMPLES:]),
            # 头/尾样本各自的原始行号，供跨段详情展示“最近邻源行号”。
            head_rows=list(rows[:BOUNDARY_CAM_SAMPLES]),
            tail_rows=list(rows[-BOUNDARY_CAM_SAMPLES:]) if rows else [],
            count=len(timestamps),
            first=timestamps[0], last=timestamps[-1],
            # 边界检查只需首尾记录；释放原始列表前固化。
            first_row=(rows[0] + 1) if rows else None,
            last_row=(rows[-1] + 1) if rows else None,
            label=camera.label, file=camera.file, error=camera.error)
    if res.cameras and all(c.timestamps for c in res.cameras.values()):
        samples['camera_span'] = (
            min(c.timestamps[0] for c in res.cameras.values()),
            max(c.timestamps[-1] for c in res.cameras.values()))
    # IMU 源序列的边界首尾：释放原始序列前固化，供跨段边界检查使用。
    samples['imu_sources'] = []
    for sequence in res.imu_drop_sources:
        rows = getattr(sequence, 'source_rows', []) or []
        if not sequence or len(sequence) != len(rows):
            continue
        sensor = getattr(sequence, 'sensor_type', '') or ''
        samples['imu_sources'].append(dict(
            source=str(getattr(sequence, 'source', '') or ''), sensor=sensor,
            count=len(sequence), first=sequence[0], last=sequence[-1],
            first_row=rows[0] + 1, last_row=rows[-1] + 1))
    if boundary_only:
        res.boundary_samples = samples
        res.streamed = True
        return samples
    for device, timestamps in res.imu_by_device.items():
        ordered = sorted(timestamps)
        row_map = res.imu_row_by_timestamp_by_device.get(device, {})
        head = ordered[:BOUNDARY_IMU_SAMPLES]
        tail = ordered[-BOUNDARY_IMU_SAMPLES:] if ordered else []
        samples['imu_by_device'][device] = dict(
            head=head, tail=tail,
            # 头/尾样本的源数据行下标（0 基，同时刻成对记录取首次出现行），
            # 供跨段详情回溯“源IMU数据行号”；释放原始序列前固化。
            head_rows=[row_map.get(t) for t in head],
            tail_rows=[row_map.get(t) for t in tail],
            count=len(ordered), first=ordered[0] if ordered else None,
            last=ordered[-1] if ordered else None)
    if res.imu:
        ordered = sorted(res.imu)
        head = ordered[:BOUNDARY_IMU_SAMPLES]
        tail = ordered[-BOUNDARY_IMU_SAMPLES:]
        samples['imu'] = dict(head=head, tail=tail,
                              head_rows=[res.imu_row_by_timestamp.get(t) for t in head],
                              tail_rows=[res.imu_row_by_timestamp.get(t) for t in tail],
                              count=len(ordered),
                              first=ordered[0], last=ordered[-1])
    # 夹爪时间轴只用于段内同步；保留首尾固定样本供报告与复核，其余释放。
    samples['grip_by_device'] = {}
    for device, timestamps in (res.grip_by_device or {}).items():
        ordered = sorted(timestamps)
        samples['grip_by_device'][device] = dict(
            head=ordered[:BOUNDARY_GRIP_SAMPLES],
            tail=ordered[-BOUNDARY_GRIP_SAMPLES:] if ordered else [],
            count=len(ordered),
            first=ordered[0] if ordered else None,
            last=ordered[-1] if ordered else None)
    if res.grip:
        ordered = sorted(res.grip)
        samples['grip'] = dict(head=ordered[:BOUNDARY_GRIP_SAMPLES],
                               tail=ordered[-BOUNDARY_GRIP_SAMPLES:],
                               count=len(ordered),
                               first=ordered[0], last=ordered[-1])
    res.boundary_samples = samples
    res.streamed = True
    return samples


def release_part_data(res: PartResult) -> None:
    """跨段补偿完成后释放本段时间戳，仅保留报告需要的统计量."""
    if getattr(res, '_data_released', False):
        return
    for camera in res.cameras.values():
        if camera.retained_count is None:
            camera.record_retained_edges()
        if camera.timestamps:
            camera.retained_min, camera.retained_max = _camera_extent(camera)
        camera.timestamps = []
        camera.rows = []
    res.imu = None
    res.imu_by_device = {}
    res.imu_row_by_timestamp = {}
    res.imu_row_by_timestamp_by_device = {}
    # SEI对照轴只在可选导出时使用，导出完成或未启用后随本段数据释放。
    res.mcap_sei_comparisons = []
    # 原始 IMU 序列只用于丢帧统计，统计结果已在 DropResult 中，可释放。
    res.imu_drop_sources = []
    res.imu_drop_sources_by_device = {}
    # 音频逐包列表仅参与分析期计算；保留「是否存在」的标记供报告统计使用。
    for evidence in res.audio_evidence:
        evidence.had_timestamps = bool(evidence.timestamps)
        evidence.had_sizes = bool(evidence.sizes)
        evidence.retained_packets = len(evidence.timestamps)
        # 音画范围核对需要音频最早/最晚时间戳，释放逐包列表前固化。
        if evidence.timestamps:
            evidence.retained_first_timestamp = min(evidence.timestamps)
            evidence.retained_last_timestamp = max(evidence.timestamps)
        # 整次录制末端需包含末包 PCM 时长，释放逐包列表前固化。
        evidence.retained_audio_end_us = audio_cover_end_us(evidence)
        # 报告首尾覆盖需要 CSV 物理行号，释放逐包列表前固化。
        if evidence.source_rows:
            evidence.retained_first_row = evidence.source_rows[0]
            evidence.retained_last_row = evidence.source_rows[-1]
        evidence.timestamps = []
        evidence.system_timestamps = []
        evidence.sizes = []
        evidence.pcm_start_samples = []
        evidence.source_rows = []
        evidence.csv_records = []
    res.audio = None
    # 夹爪只保留首尾固定样本；报告仅据此判断是否存在夹爪时间轴。
    grip_samples = (res.boundary_samples or {}).get('grip_by_device', {})
    res.grip_by_device = {
        device: list(sample['head']) + list(sample['tail'])
        for device, sample in grip_samples.items() if sample.get('count')}
    res.grip = list((res.boundary_samples or {}).get('grip', {}).get('head', [])) + \
        list((res.boundary_samples or {}).get('grip', {}).get('tail', [])) or None
    # 分析期缓存和夹爪原始序列不再参与报告、跨段检查或帧截取。
    # frequency_cache 可能是整轮共享缓存，这里只解除本段引用，不原地清空。
    res.frequency_cache = {}
    res.grip_drop_sources = []
    res.grip_drop_sources_by_device = {}
    res._data_released = True


def compact_part_details(res: PartResult, limit: int = 200, *,
                         clear_retry_state: bool = False,
                         keep_camera_anomalies: bool = False) -> None:
    """Bound retained abnormal-frame evidence after all segment retries finish."""
    if limit < 0:
        raise ValueError('异常详情样本上限不能为负数')
    for evidence in res.audio_evidence:
        if evidence.continuity_event_count is None:
            evidence.continuity_event_count = len(evidence.continuity_events)
        if len(evidence.continuity_events) > limit:
            evidence.continuity_events = evidence.continuity_events[:limit]
    visited = set()
    stack = [res.frame_count, res.frame_count_groups, res.frame_count_by_device,
             res.intervals, res.row_align, res.row_align_by_device,
             res.cam_sync, res.cam_sync_groups, res.imu_sync, res.grip_sync,
             res.rgb_drop, res.imu_drop, res.imu_drop_by_device,
             res.grip_drop, res.grip_drop_by_device]
    while stack:
        value = stack.pop()
        if id(value) in visited:
            continue
        visited.add(id(value))
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, (list, tuple, set)):
            stack.extend(value)
        elif isinstance(value, (FrameCountResult, IntervalResult, RowAlignResult,
                                SyncResult, DropResult)):
            abnormal = getattr(value, 'abnormal', None)
            if value.abnormal_count is None:
                value.abnormal_count = len(abnormal)
            if len(abnormal) > limit and not (
                    keep_camera_anomalies and isinstance(value, SyncResult)
                    and value.mode == 'camera'):
                value.abnormal = abnormal[:limit]
            if isinstance(value, SyncResult):
                if value.context_match_count is None:
                    value.context_match_count = len(value.context_matches)
                if len(value.context_matches) > limit:
                    value.context_matches = value.context_matches[:limit]
                if clear_retry_state:
                    value.local_result = None
                    value.edge_queries.clear()
                    value.diff_counts.clear()
                elif value.local_result is not None:
                    stack.append(value.local_result)
    for key, abnormal in res.over_frames_by_check.items():
        res.over_frame_counts.setdefault(key, len(abnormal))
        if len(abnormal) > limit:
            res.over_frames_by_check[key] = abnormal[:limit]


def run_analysis(root: Path, options: Optional[Dict] = None,
                 progress=None, *, log=None) -> Tuple[List[PartResult], str]:
    """Public analysis runs own a log unless their caller already supplies one."""
    if log is not None:
        return _run_analysis(root, options, progress, log=log)
    from ego_checker.runtime.run_log import AnalysisRunLog
    with AnalysisRunLog() as run_log:
        run_log.configuration(root, None, options or {})
        results, error = _run_analysis(root, options, progress, log=run_log.write)
        run_log.outcome = 'FAILED' if error or any(r.error for r in results) else 'COMPLETED'
        return results, error


def _run_analysis(root: Path, options: Optional[Dict] = None,
                  progress=None, *, log=None) -> Tuple[List[PartResult], str]:
    """配置本轮解密缓存后执行分析；缓存位于报告输出目录，结束后清理。"""
    output_dir = (options or {}).get("_output_dir")
    try:
        if output_dir:
            crypto.configure_cache(Path(output_dir))
        crypto.set_read_progress(log)
        return _run_analysis_impl(root, options, progress, log=log)
    finally:
        crypto.cleanup_cache()


def _run_analysis_impl(root: Path, options: Optional[Dict] = None,
                       progress=None, *, log=None) -> Tuple[List[PartResult], str]:
    """扫描 root 下所有 part 并逐个分析.

    progress: 可选回调 fn(part_name, index, total) 用于 GUI 进度显示.
    """
    # 每轮分析重新读取 meta 与视频容器头；避免同一进程内重复分析同一目录时沿用旧结果。
    _META_INTEGRITY_CACHE.clear()
    _MEDIA_CHECK_CACHE.clear()
    with stage(log, '扫描数据目录'):
        parts, err = discover_parts(root, input_mode=(options or {}).get("input_mode", "single"),
                                checkpoint=(options or {}).get("_read_checkpoint"),
                                layout_mode=(options or {}).get("layout_mode", "separate"),
                                pairing_level=(options or {}).get("pairing_level", "meta"),
                                private_key=(options or {}).get("private_key"))
    event(log, '扫描结果', parts=len(parts), error=err)
    if not parts:
        return [], err
    with stage(log, '整次录制视频文件校验'):
        _validate_recording_media(parts, options or {}, log=log)
    results: List[PartResult] = []
    total = len(parts)
    # 两种落盘格式都采用滑动窗口：当前段的前后邻居都就绪后做跨段补偿并释放它。
    # 保留完整原数据的旧实现仍可通过 stream_release=False 关闭。
    streamed = bool((options or {}).get("stream_release", True))
    pending: List[Tuple[Dict, PartResult]] = []
    with PartAnalyzer(parts, dict(options or {}, _analysis_log=log, _frequency_cache={},
                                 _media_prevalidated=True),
                      analyze=analyze_part, compact=streamed,
                      checkpoint=(options or {}).get("_read_checkpoint"), log=log) as batch:
        for i, part in enumerate(parts):
            event(log, '分析进度', part=part['name'], current=i+1, total=total)
            if progress:
                progress(part["name"], i, total)
            try:
                with stage(log, f"分析 {part['name']}"):
                    result = batch.get(i)
                    if streamed and not result.streamed:
                        # 先固化成固定边界样本，原始时间戳随 release 释放。
                        extract_boundary_samples(result, boundary_only=bool(result.error))
                    results.append(result)
            except (AnalysisStopped, MemoryError, AnalysisWorkerError, TimeoutError):
                raise
            except Exception as e:  # noqa: BLE001
                if log:
                    import traceback
                    log(f"[分段异常] {part['name']}\n{traceback.format_exc()}")
                r = PartResult(name=part["name"], path=part["path"],
                               multi_device=bool(part.get("_multi_device")),
                               session_info=part.get("session_info", {}))
                r.error = f"分析异常: {e}"
                results.append(r)
            part_progress(log, results[-1])
            if streamed:
                pending.append((part, results[-1]))
                # 中间段的前后邻居都就绪：处理它的两个方向后即可释放。
                while len(pending) >= 3:
                    _apply_streamed_triplet(log, pending[0], pending[1], pending[2], options)
                    compact_part_details(pending[1][1])
                    if pending[1][1].streamed:
                        release_part_data(pending[1][1])
                    pending.pop(1)
    if streamed:
        # 收尾：剩余段已无后继邻居，只补 previous 或单独处理末段。
        while len(pending) > 1:
            _apply_streamed_triplet(log, None, pending[0], pending[1], options)
            compact_part_details(pending[0][1])
            if pending[0][1].streamed:
                release_part_data(pending[0][1])
            pending.pop(0)
        if pending:
            result = pending[0][1]
            compact_part_details(result)
            if result.streamed:
                release_part_data(result)
        apply_recording_window_checks(results, parts)
        return results, ""
    # 补齐 IMU 相邻分段边界参考 (GUI 与 CLI 共用)
    try:
        with stage(log, 'IMU 跨段同步'):
            apply_imu_segment_context(parts, results, options)
    except (AnalysisStopped, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001
        if log:
            import traceback
            log('[跨段异常] IMU\n' + traceback.format_exc())
        for result in results:
            result.error = (result.error + f" IMU跨段参考失败: {describe_exception(exc)}").strip()
    # 补齐 相机同步 相邻分段边界参考 (分段切割相位错位时消除边界误报)
    try:
        with stage(log, '相机跨段同步'):
            apply_cam_segment_context(parts, results, options)
    except (AnalysisStopped, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001
        if log:
            import traceback
            log('[跨段异常] 相机\n' + traceback.format_exc())
        for result in results:
            result.error = (result.error + f" 相机跨段参考失败: {describe_exception(exc)}").strip()
    apply_recording_window_checks(results, parts)
    return results, ""


def _apply_streamed_triplet(log, previous, current, following, options) -> None:
    """处理中间段的两个跨段方向；失败不中断整体分析."""
    from ego_checker.analysis.context import apply_streamed_triplet
    try:
        apply_streamed_triplet(previous, current, following, options)
    except (AnalysisStopped, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001
        if log:
            import traceback
            log('[跨段异常] 相邻段补偿\n' + traceback.format_exc())
        result = current[1]
        result.error = (result.error + f" 跨段边界补偿失败: {describe_exception(exc)}").strip()


def _apply_streamed_context(log, parts, results, options) -> None:
    """平铺模式：用固定边界样本完成跨段补偿，随后释放本段原始时间戳.

    相邻段补偿只依赖边界样本，因此补偿结束后可立即丢弃完整时间戳，
    常驻内存只保留各段固定的头/尾样本。
    """
    from ego_checker.analysis.context import apply_streamed_segment_context
    try:
        with stage(log, '相邻段边界补偿'):
            apply_streamed_segment_context(parts, results, options)
    except (AnalysisStopped, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001
        if log:
            import traceback
            log('[跨段异常] 边界补偿\n' + traceback.format_exc())
        for result in results:
            result.error = (result.error + f" 跨段边界补偿失败: {describe_exception(exc)}").strip()
    for result in results:
        if result.streamed:
            release_part_data(result)
    if log:
        event(log, '跨段完成', parts=len(results),
              truncated=sum(1 for r in results if r.boundary_truncation_errors))


def load_whitelist(path: Optional[Path]) -> set:
    """读取白名单文件 (每行一个 part 名), 用于从 FAIL 统计中排除."""
    ws: set = set()
    if not path or not path.exists():
        return ws
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    ws.add(line)
    except OSError:
        pass
    return ws


def apply_whitelist(results: List[PartResult], whitelist: set) -> None:
    for r in results:
        if r.name in whitelist:
            r.whitelisted = True
