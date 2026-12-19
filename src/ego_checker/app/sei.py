"""SEI timestamp export and alignment checks for one analyzed Part."""
from pathlib import Path

from ego_checker.data.mcap import SEI_TOLERANCE_US, save_mcap_stream_sei_comparison_csv
from ego_checker.domain.models import AbnormalFrame
import ego_checker.media.video as video


def export_part_sei(result, output_root: Path, log=None) -> None:
    """Export SEI alongside analysis while this Part's complete timelines exist."""
    if result.error or not result.cameras:
        return

    def write(message):
        if log:
            log(message)

    if any(camera.file.suffix.lower() == '.mcap'
           for camera in result.cameras.values()):
        output_dir = output_root / result.name
        comparisons = 0
        for item in result.mcap_sei_comparisons:
            try:
                save_mcap_stream_sei_comparison_csv(
                    item['mcap'], item['stream'], item['timestamps'], item['sei'])
                comparisons += 1
            except (OSError, ValueError) as exc:
                result.error = (result.error + " SEI对照导出失败("
                                f"{Path(item['mcap']).name}/{item['stream']}):{exc}").strip()
        if result.imu_by_device and not result.imu_error:
            for device, timestamps in result.imu_by_device.items():
                token = result.imu_export_tokens.get(device, 'unknown')
                video.save_sei_csv(timestamps, output_dir / f'{device}_imu_{token}.csv')
        elif result.imu and not result.imu_error:
            token = result.imu_export_tokens.get('', 'unknown')
            video.save_sei_csv(result.imu, output_dir / f'imu_{token}.csv')

        audit = result.sei_align_audit or {}
        anomalies = []
        for role, info in audit.items():
            for sample in info.get('samples', []):
                delta = sample.get('delta_us')
                if len(anomalies) < 200:
                    anomalies.append(AbnormalFrame(
                        csv_line=None, row_index=None,
                        value_us=abs(delta) if delta is not None else 0,
                        threshold_us=SEI_TOLERANCE_US, cam=role,
                        ts_a=sample.get('timestamp_us'),
                        ts_b=sample.get('sei_timestamp'),
                        detail=(f"消息序号={sample.get('sequence')}："
                                f"{sample.get('reason')}")))
        abnormal_count = sum(info.get('missing', 0) + info.get('out_of_tolerance', 0)
                             for info in audit.values())
        result.checks['sei_align'] = abnormal_count == 0
        result.over_frames_by_check['sei_align'] = anomalies[:200]
        result.over_frame_counts['sei_align'] = abnormal_count
        if abnormal_count:
            detail = '、'.join(
                f"{role} 缺失{info.get('missing', 0)}/超容差{info.get('out_of_tolerance', 0)}"
                for role, info in audit.items()
                if info.get('missing') or info.get('out_of_tolerance'))
            result.notices.append(
                f"SEI对齐：{abnormal_count}条消息SEI缺失或与字段1时间差超出容差"
                f"{SEI_TOLERANCE_US}µs（{detail}）；已按字段1时间戳继续分析")
        write(f"  Part {result.name}: MCAP 字段1/SEI对照 {comparisons} 路已保存到 MCAP 所在目录；"
              f"可用 IMU 保存路径 {output_dir}；SEI异常 {abnormal_count} 条")
        return

    camera_timestamps = {role: camera.timestamps
                         for role, camera in result.cameras.items()}
    write(f'  Part {result.name}:')
    alignment = video.run_sei_alignment(
        result.path, camera_timestamps, output_root / result.name, log=log,
        max_workers=1,
        video_by_role=video.resolve_camera_mp4s(
            {role: camera.file for role, camera in result.cameras.items()}))
    if not alignment:
        result.checks['sei_align'] = True
        return

    result.checks['sei_align'] = (
        all(item['pass'] for item in alignment.values()) and bool(alignment))
    anomalies = []
    for role, item in alignment.items():
        if item['pass'] or item['mismatch'] <= 0:
            continue
        csv_timestamps = camera_timestamps.get(role, [])
        sei_timestamps = list(item.get('sei_ts', []))
        for index in range(max(len(csv_timestamps), len(sei_timestamps))):
            sei_timestamp = (sei_timestamps[index]
                             if index < len(sei_timestamps) else None)
            csv_timestamp = (csv_timestamps[index]
                             if index < len(csv_timestamps) else None)
            if (sei_timestamp is not None and csv_timestamp is not None
                    and abs(sei_timestamp - csv_timestamp) <= SEI_TOLERANCE_US):
                continue
            deviation = (abs(sei_timestamp - csv_timestamp)
                         if sei_timestamp is not None and csv_timestamp is not None else 0)
            reason = ('SEI或CSV时间戳缺失'
                      if sei_timestamp is None or csv_timestamp is None else
                      f'偏差{deviation}µs超出容差{SEI_TOLERANCE_US}µs')
            if len(anomalies) < 200:
                anomalies.append(AbnormalFrame(
                    csv_line=index + 2, row_index=index, value_us=deviation,
                    threshold_us=SEI_TOLERANCE_US, cam=role,
                    ts_a=csv_timestamp, ts_b=sei_timestamp,
                    detail=f'SEI({role})第{index}行：{reason}'))
    result.over_frames_by_check['sei_align'] = anomalies[:200]
    result.over_frame_counts['sei_align'] = sum(
        max(0, item.get('mismatch', 0)) for item in alignment.values())
