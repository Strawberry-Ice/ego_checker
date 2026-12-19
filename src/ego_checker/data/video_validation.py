"""相机视频文件参数与录制起止容差校验（独立于传感器业务结论）。

- 视频文件：按 meta ``streams.<视频流>.segments[].file`` 逐个读取容器头，
  核对编码格式、分辨率与平均码率，并确认文件存在且为有效视频容器；
  码率由 stsz 样本字节与轨道时长计算，meta 未声明时不判缺失。

- 录制起止：复用 ``meta_integrity.recording_edge_checks`` 的测量结果。
- MCAP：只校验容器头；内嵌流的分辨率/帧率/编码由 MCAP 读取链路核对，
  本模块不解析 SPS，也不猜测缺失值。
"""
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from ego_checker.data.crypto import CryptoError, release_sources, source_head
from ego_checker.data.discovery import _device_meta_files
from ego_checker.data.meta_integrity import (META_BASELINES, _stream_enabled,
                                             identify_product,
                                             recording_edge_checks)
from ego_checker.media.video import decrypted_media_sibling, mp4_video_info


MCAP_MAGIC = b"\x89MCAP0\r\n"
VIDEO_BITRATE_RELATIVE_TOLERANCE = 0.10
VIDEO_BITRATE_ABSOLUTE_TOLERANCE = 50_000.0

_CODEC_ALIASES = {
    "h264": "h264", "avc": "h264", "avc1": "h264", "avc3": "h264",
    "h265": "h265", "hevc": "h265", "hvc1": "h265", "hev1": "h265",
    "mpeg4": "mpeg4", "mp4v": "mpeg4", "av1": "av1", "av01": "av1",
    "vp9": "vp9", "vp09": "vp9",
}

# meta 码率声明为可选字段：显式单位键优先；无单位数值按 bit/s 解释，
# 字符串值可自带 bps/kbps/Mbps 等单位。没有声明时只展示容器实测，
# 不把缺失当作错误或告警。
_BITRATE_FIELDS = (
    ("bitrate_bps", 1.0),
    ("bit_rate_bps", 1.0),
    ("bitrate_kbps", 1_000.0),
    ("bit_rate_kbps", 1_000.0),
    ("bitrate_mbps", 1_000_000.0),
    ("bit_rate_mbps", 1_000_000.0),
    ("video_bitrate_bps", 1.0),
    ("video_bitrate_kbps", 1_000.0),
    ("video_bitrate_mbps", 1_000_000.0),
    ("bitrate", 1.0),
    ("bit_rate", 1.0),
    ("video_bitrate", 1.0),
    ("target_bitrate", 1.0),
)
_BITRATE_UNITS = {
    "bps": 1.0, "bit/s": 1.0, "bits/s": 1.0,
    "kbps": 1_000.0, "kbit/s": 1_000.0, "kbits/s": 1_000.0,
    "mbps": 1_000_000.0, "mbit/s": 1_000_000.0, "mbits/s": 1_000_000.0,
    "gbps": 1_000_000_000.0, "gbit/s": 1_000_000_000.0,
}
_BITRATE_TEXT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([A-Za-z/]*)\s*$")


@dataclass
class VideoFileCheck:
    device: str
    stream: str
    file: str
    status: str
    codec_expected: str = ""
    codec_actual: str = ""
    width_expected: object = None
    width_actual: object = None
    height_expected: object = None
    height_actual: object = None
    bitrate_expected: object = None
    bitrate_actual: object = None
    bitrate_source: str = ""
    file_status: str = ""
    detail: str = ""
    source: str = ""


@dataclass
class RecordingEdgeCheck:
    device: str
    stream: str
    check: str
    path: str
    expected: str
    actual: str
    status: str
    reason: str
    source: str = ""


def _normalize_codec(value) -> str:
    text = re.sub(r"[^a-z0-9]", "", str(value or "").lower())
    if text in _CODEC_ALIASES:
        return _CODEC_ALIASES[text]
    if "h264" in text or "avc" in text:
        return "h264"
    if "h265" in text or "hevc" in text:
        return "h265"
    return text


def _positive_number(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def format_bitrate(value) -> str:
    """把 bit/s 数值格式化为报告文本；无效值返回 '-'。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if number <= 0:
        return "-"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f} Mbps"
    if number >= 1_000:
        return f"{number / 1_000:.0f} kbps"
    return f"{number:.0f} bps"


def _parse_bitrate_value(value, scale: float) -> Optional[float]:
    """解析单个码率声明为 bit/s；布尔、非正数和未知单位返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number * scale if number > 0 else None
    match = _BITRATE_TEXT.fullmatch(str(value))
    if not match:
        return None
    number = float(match.group(1))
    if number <= 0:
        return None
    suffix = match.group(2).lower()
    if suffix:
        unit_scale = _BITRATE_UNITS.get(suffix)
        return number * unit_scale if unit_scale is not None else None
    return number * scale


def _declared_bitrate(profile: Dict) -> Tuple[Optional[float], str]:
    """读取 meta 可选码率声明，返回 (bit/s, 字段路径)；未声明或不可解析时返回 None。"""
    for prefix, block in (("", profile), ("cameraparam.", profile.get("cameraparam"))):
        if not isinstance(block, dict):
            continue
        for key, scale in _BITRATE_FIELDS:
            if key not in block:
                continue
            parsed = _parse_bitrate_value(block.get(key), scale)
            if parsed is not None:
                return parsed, prefix + key
    return None, ""


def _mcap_container_ok(path: Path) -> Tuple[bool, str]:
    """主文件容器头有效即通过；加密主文件只解密首块，不生成整文件副本。"""
    try:
        head = source_head(Path(path), len(MCAP_MAGIC))
    except CryptoError as exc:
        return False, str(exc)
    if head == MCAP_MAGIC:
        return True, ""
    last_error = "不是有效的 MCAP 容器"
    sibling = Path(path).with_name(Path(path).name + ".dec")
    if sibling.is_file():
        try:
            with sibling.open("rb") as stream:
                if stream.read(len(MCAP_MAGIC)) == MCAP_MAGIC:
                    return True, ""
        except OSError as exc:
            last_error = f"读取失败:{exc}"
    return False, last_error


def _mcap_check(meta_path: Path, base_dir: Path, device: str,
                rel: str) -> VideoFileCheck:
    ok, error = _mcap_container_ok(base_dir / rel)
    return VideoFileCheck(
        device=device, stream="MCAP内嵌", file=rel,
        status="PASS" if ok else "ERROR",
        file_status="有效" if ok else error,
        detail=("MCAP内嵌视频流；分辨率/帧率/编码由MCAP读取链路核对"
                if ok else error),
        source=str(meta_path))


def _mp4_check(meta_path: Path, base_dir: Path, device: str, stream: str,
               profile: Dict, rel: str,
               checkpoint=None) -> VideoFileCheck:
    path = base_dir / rel
    if checkpoint:
        checkpoint()
    check = VideoFileCheck(device=device, stream=stream, file=rel,
                           status="UNVERIFIED", source=str(meta_path))
    readable = decrypted_media_sibling(path)
    if readable is None:
        readable = path
    if not readable.is_file():
        check.status = "ERROR"
        check.file_status = "缺失"
        check.detail = "视频文件不存在"
        return check
    try:
        info = mp4_video_info(readable)
    except CryptoError as exc:
        check.status = "ERROR"
        check.file_status = str(exc)
        check.detail = str(exc)
        return check
    finally:
        release_sources((path,))
    check.width_actual = info.width
    check.height_actual = info.height
    check.codec_actual = info.codec
    check.bitrate_actual = info.bitrate
    check.bitrate_source = "容器stsz" if info.bitrate is not None else ""
    if not info.valid:
        check.status = "ERROR"
        check.file_status = info.error or "无效视频容器"
        check.detail = info.error or "无法解析视频容器"
        return check
    check.file_status = "有效"
    sibling_note = (f"使用解密同伴{readable.name}"
                    if readable != path else "")
    mismatches: List[str] = []
    unverified: List[str] = []

    expected_codec = str(profile.get("format") or "").strip()
    check.codec_expected = expected_codec
    if expected_codec and info.codec:
        if _normalize_codec(expected_codec) != _normalize_codec(info.codec):
            mismatches.append(f"编码格式 {expected_codec}→{info.codec}")
    elif not expected_codec:
        unverified.append("meta未声明编码格式")

    expected_width = _positive_number(profile.get("width"))
    expected_height = _positive_number(profile.get("height"))
    check.width_expected = expected_width
    check.height_expected = expected_height
    if expected_width is not None and expected_height is not None:
        if (info.width, info.height) != (int(expected_width), int(expected_height)):
            mismatches.append(
                f"分辨率 {int(expected_width)}x{int(expected_height)}"
                f"→{info.width}x{info.height}")
    else:
        unverified.append("meta未声明分辨率")

    expected_bitrate, bitrate_field = _declared_bitrate(profile)
    check.bitrate_expected = expected_bitrate
    if expected_bitrate is not None:
        if info.bitrate is None:
            unverified.append(f"容器未提供可解析码率（meta {bitrate_field}）")
        else:
            tolerance = max(VIDEO_BITRATE_ABSOLUTE_TOLERANCE,
                            expected_bitrate * VIDEO_BITRATE_RELATIVE_TOLERANCE)
            if abs(info.bitrate - expected_bitrate) > tolerance:
                mismatches.append(
                    f"码率 {format_bitrate(expected_bitrate)}→"
                    f"{format_bitrate(info.bitrate)}")

    if mismatches:
        check.status = "ERROR"
    elif unverified:
        check.status = "WARN"
    else:
        check.status = "PASS"
    details = mismatches + unverified
    if sibling_note:
        details.append(sibling_note)
    check.detail = "；".join(details)
    return check


def validate_device_media(directory: Path, checkpoint=None,
                          only_metas=None, on_file=None
                          ) -> Tuple[List[VideoFileCheck], List[RecordingEdgeCheck]]:
    """扫描设备目录下指定 meta，返回 (视频文件校验, 录制起止容差) 结果。

    only_metas 用于平铺多录制：只校验当前 part 归属的 meta，避免把同目录
    其它录制的检查结果带入本份报告。未提供时扫描目录内全部 meta。
    on_file 可选，回调 (已检查文件数, 相对路径)；每 20 个文件与结束时各调用
    一次，用于在整次录制数百个视频的长校验中留下可追溯的进度。
    """
    directory = Path(directory)
    video_checks: List[VideoFileCheck] = []
    edge_checks: List[RecordingEdgeCheck] = []
    checked_files = 0
    reported_files = 0
    progress_step = 20
    allowed = None
    if only_metas:
        allowed = set()
        for item in only_metas:
            try:
                allowed.add(str(Path(item).resolve()))
            except OSError:
                allowed.add(str(Path(item)))
    seen_meta = set()
    for meta_path in _device_meta_files(directory):
        try:
            key = str(meta_path.resolve())
        except OSError:
            key = str(meta_path)
        if key in seen_meta:
            continue
        if allowed is not None and key not in allowed:
            continue
        seen_meta.add(key)
        if checkpoint:
            checkpoint()
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        device_block = data.get("device") if isinstance(data.get("device"), dict) else {}
        device = str(device_block.get("name") or directory.name).strip()
        product = identify_product(device)
        baseline = META_BASELINES.get(product)
        streams = data.get("streams") if isinstance(data.get("streams"), dict) else {}
        recording = data.get("recording") if isinstance(data.get("recording"), dict) else {}
        for row in recording_edge_checks(recording, streams, baseline):
            edge_checks.append(RecordingEdgeCheck(
                device=device, stream=row["stream"], check=row["check"],
                path=row["path"], expected=row["expected"], actual=row["actual"],
                status=row["status"], reason=row["reason"], source=str(meta_path)))
        if not baseline:
            continue
        # 相对路径以设备目录为基准；meta 位于 calib/ 时仍指向设备目录下的分片。
        base_dir = directory
        mcap_files = set()
        for stream in baseline["video"]:
            profile = streams.get(stream)
            if not isinstance(profile, dict):
                continue
            if _stream_enabled(stream, profile) is False:
                continue
            segments = profile.get("segments")
            if not isinstance(segments, list):
                continue
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                rel = segment.get("file")
                if not isinstance(rel, str) or not rel:
                    continue
                if Path(rel).suffix.lower() == ".mcap":
                    mcap_files.add(rel)
                    continue
                checked_files += 1
                if on_file is not None and (checked_files == 1
                                            or checked_files % progress_step == 0):
                    reported_files = checked_files
                    on_file(checked_files, rel)
                video_checks.append(_mp4_check(
                    meta_path, base_dir, device, stream, profile, rel,
                    checkpoint=checkpoint))
        mcap_results = [_mcap_check(meta_path, base_dir, device, rel)
                        for rel in sorted(mcap_files)]
        failed = [check for check in mcap_results if check.status == "ERROR"]
        if failed:
            # 只列失败文件；全通过时合并为一行，避免数百个分段占满报告。
            video_checks.extend(failed)
        elif mcap_results:
            video_checks.append(VideoFileCheck(
                device=device, stream="MCAP内嵌",
                file=f"{len(mcap_results)} 个MCAP文件", status="PASS",
                file_status="有效",
                detail="MCAP容器头有效；内嵌流参数由MCAP读取链路核对",
                source=str(meta_path)))
    if on_file is not None and checked_files and checked_files != reported_files:
        on_file(checked_files, "")
    return video_checks, edge_checks
