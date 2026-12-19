"""data.mcap 的实现。"""
import csv
import collections
import os
import re
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.data.crypto import CryptoError, open_source


# 普通/深度MCAP相机的字段1时间戳与内嵌SEI时间戳允许的微小偏差。
# 超容差或SEI缺失不阻断分析（分析使用字段1时间戳），只在SEI对齐报告中说明异常。
SEI_TOLERANCE_US = 100


def _mcap_has_start_code(chunk: bytes) -> bool:
    return chunk.startswith(b"\x00\x00\x00\x01") or chunk.startswith(b"\x00\x00\x01")


_IMU_TS_RE = re.compile(rb'"timestamp_us":(\d+)')
_ANNEX_B_START_CODE_RE = re.compile(b"\x00\x00(?:\x00)?\x01")


def iter_mcap_messages_file_order(stream, validate_crcs=False, *, checkpoint=None):
    """Yield MCAP messages in file order with memory bounded to one chunk.

    SeekingReader queues every indexed chunk before any message when
    log_time_order=False.  Messages decoded from those chunks then remain behind
    the queued chunk indexes, which can retain an entire large RawImage MCAP in
    memory before the first message is yielded.  NonSeekingReader is deliberately
    used on the seekable file object to keep this path genuinely streaming.
    """
    from mcap.reader import NonSeekingReader
    reader = NonSeekingReader(stream, validate_crcs=validate_crcs)
    messages = reader.iter_messages(log_time_order=False)
    if checkpoint is None:
        return messages

    def checked_messages():
        for index, item in enumerate(messages):
            if index % 256 == 0:
                checkpoint()
            yield item
    return checked_messages()


def _check_mcap_envelope(path):
    """Reject an unfinished container before repeatedly decompressing its body."""
    magic = b'\x89MCAP0\r\n'
    with open_source(path) as stream:
        if stream.read(8) != magic:
            raise ValueError('MCAP起始标记无效')
        size = stream.seek(0, 2)
        if size < 16:
            raise EOFError('MCAP未完整收尾（缺少结束标记）')
        stream.seek(-8, 2)
        if stream.read(8) != magic:
            raise EOFError('MCAP未完整收尾（缺少结束标记）')


def _long_path(path: Path) -> str:
    """Windows 长路径前缀；避免接近 MAX_PATH 时创建临时文件失败."""
    text = os.fspath(path)
    if os.name != 'nt' or text.startswith('\\\\?\\'):
        return text
    absolute = os.path.abspath(text)
    if absolute.startswith('\\\\'):
        return '\\\\?\\UNC\\' + absolute[2:]
    return '\\\\?\\' + absolute


def _write_atomic_csv(out_path: Path, header, rows) -> Path:
    """Atomically write one extracted CSV without exposing partial files."""
    out_path = Path(out_path)
    temp_path = None
    try:
        # 多设备目录层级较深时导出路径可能超过 MAX_PATH(260)，普通 open 会报
        # “找不到路径”；使用长路径前缀直接创建。
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", delete=False,
                dir=_long_path(out_path.parent), prefix=".timeline-", suffix=".tmp") as stream:
            temp_path = stream.name
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(rows)
        os.replace(temp_path, _long_path(out_path))
    except BaseException:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise
    return out_path


def _save_timestamp_csv(out_path: Path, timestamps: List[int]) -> Path:
    """Atomically save one extracted timeline without exposing partial files."""
    return _write_atomic_csv(
        out_path, ["frame_index", "timestamp_us"],
        ((index, timestamp) for index, timestamp in enumerate(timestamps, 1)))


_MCAP_STREAM_EXPORT_NAMES = {
    "left_rgb": "camera_left",
    "right_rgb": "camera_right",
    "up_rgb": "camera_up",
    "color_rgb": "camera_color",
    "side_left": "camera_side_left",
    "side_right": "camera_side_right",
    "depth_rgb": "camera_depth_rgb",
    "depth": "depth",
    "imu": "imu",
    "audio": "audio",
    "grip": "grip",
}


TIMESTAMP_BASIS_FIELD1 = '消息字段1'
TIMESTAMP_BASIS_TEXT = '消息文本timestamp'
TIMESTAMP_BASIS_LOG_TIME = 'MCAP log_time / 1000'

_BASIS_FILE_TOKENS = {
    TIMESTAMP_BASIS_FIELD1: 'field1',
    TIMESTAMP_BASIS_TEXT: 'timestamp_us',
    TIMESTAMP_BASIS_LOG_TIME: 'log_time',
}


def basis_file_token(bases) -> str:
    """Map recorded timestamp bases to the filename field identifier.

    A merged stream whose channels use different bases cannot truthfully carry
    one field name, so it is ``mixed``.  A declared stream without messages has
    no basis at all and is ``empty``.
    """
    tokens = {_BASIS_FILE_TOKENS.get(str(basis), 'unknown')
              for basis in bases or () if basis}
    if not tokens:
        return 'empty'
    if len(tokens) == 1:
        return tokens.pop()
    return 'mixed'


def _safe_basis_token(token: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_-]+", "_", str(token or '')).strip('_')
    return value or 'unknown'


def _stream_export_name(stream_name: str) -> str:
    export_name = _MCAP_STREAM_EXPORT_NAMES.get(stream_name)
    if export_name is None:
        export_name = re.sub(r"[^A-Za-z0-9_-]+", "_", stream_name).strip("_")
    if not export_name:
        raise ValueError("MCAP 时间戳导出流名称为空")
    return export_name


def save_mcap_stream_timestamp_csv(
        mcap_path: Path, stream_name: str, timestamps: List[int],
        basis_token: str = 'field1') -> Path:
    """Save one MCAP sensor timeline as ``{stem}_{stream}_{basis}.csv``.

    ``basis_token`` names the field actually read for that stream
    (``field1``/``timestamp_us``/``log_time``/``mixed``/``empty``), so
    IMU/audio/grip sidecars never claim to be SEI data.  Camera and depth
    field-1 exports use the same naming through
    ``save_mcap_stream_field1_csv``.
    """
    mcap_path = Path(mcap_path)
    return _save_timestamp_csv(
        mcap_path.with_name(
            f"{mcap_path.stem}_{_stream_export_name(stream_name)}_"
            f"{_safe_basis_token(basis_token)}.csv"),
        timestamps,
    )




def save_mcap_stream_field1_csv(
        mcap_path: Path, stream_name: str, timestamps: List[int]) -> Path:
    """Save the protobuf field-1 camera timeline beside the source MCAP.

    Cameras and depth use this file as their only default sidecar.  It writes
    the analysis timeline in source order, so row N still denotes message N of
    that stream.
    """
    return save_mcap_stream_timestamp_csv(
        mcap_path, stream_name, timestamps, 'field1')


def save_mcap_stream_sei_comparison_csv(
        mcap_path: Path, stream_name: str, timestamps: List[int],
        sei_timestamps: List[Optional[int]]) -> Path:
    """Save the field-1/SEI/delta comparison beside the source MCAP.

    ``timestamp_us`` repeats the field-1 value used by the analysis and by
    ``_field1.csv``; ``sei_timestamp_us`` is the value found in that frame's
    SEI NAL and ``delta_us = sei_timestamp_us - timestamp_us``.  A frame
    without SEI keeps its row with both SEI columns empty, so row N still
    denotes message N of that stream.
    """
    if len(timestamps) != len(sei_timestamps):
        raise ValueError(
            f"SEI对照时间轴长度不一致: 字段1={len(timestamps)} SEI={len(sei_timestamps)}")
    rows = []
    for index, (timestamp, sei_timestamp) in enumerate(
            zip(timestamps, sei_timestamps), 1):
        if sei_timestamp is None:
            rows.append((index, timestamp, "", ""))
        else:
            rows.append((index, timestamp, sei_timestamp,
                         sei_timestamp - timestamp))
    mcap_path = Path(mcap_path)
    return _write_atomic_csv(
        mcap_path.with_name(
            f"{mcap_path.stem}_{_stream_export_name(stream_name)}_sei.csv"),
        ["frame_index", "timestamp_us", "sei_timestamp_us", "delta_us"],
        rows,
    )


def save_depth_timestamp_csv(mcap_path: Path, timestamps: List[int]) -> Path:
    """Legacy API: atomically save the depth timeline beside its MCAP source."""
    mcap_path = Path(mcap_path)
    return _save_timestamp_csv(
        mcap_path.with_name(f"{mcap_path.stem}_sei.csv"), timestamps)


def _mcap_topic_role(topic: str) -> Optional[str]:
    from .jd import CAMERA_ROLES, CAMERA_TOPICS
    for camera, name in CAMERA_TOPICS.items():
        if topic == name:
            return CAMERA_ROLES[camera]
    n = topic.lower()
    if "camera_info" in n or "camerainfo" in n:
        return None
    if not any(kw in n for kw in ("camera", "video", "rgb", "color", "image")):
        return None
    # 深度彩色流必须先于通用 depth / color 判断，否则 /camera/depth_rgb
    # 会被折叠成普通 RGB；原始深度则使用独立角色和同步阈值。
    if "depth_rgb" in n or ("depth" in n and ("rgb" in n or "color" in n)):
        return "depth_rgb"
    if "depth" in n:
        return "depth"
    if "side" in n:
        if "left" in n and "right" not in n:
            return "side_left"
        if "right" in n and "left" not in n:
            return "side_right"
        return None
    if "left" in n and "right" not in n:
        return "left_rgb"
    if "right" in n and "left" not in n:
        return "right_rgb"
    if "color" in n:            # 夹爪彩色 RGB (如 /camera/color, camera_color)
        return "color_rgb"
    if "front" in n:
        return "front_rgb"
    if "back" in n or "rear" in n:
        return "back_rgb"
    if "top" in n:
        return "top_rgb"
    if "up" in n:
        return "up_rgb"
    return None


def _is_camera_info_message(topic: str, schema_name: str = "") -> bool:
    topic_name = topic.lower()
    schema = schema_name.lower().replace("_", "")
    return ("camera_info" in topic_name or "camerainfo" in topic_name
            or schema.endswith("camerainfo"))


def _read_protobuf_varint(data: bytes, offset: int, context: str):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError(f"{context} protobuf varint截断")
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ValueError(f"{context} protobuf varint溢出")
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, offset
    raise ValueError(f"{context} protobuf varint非法")


def _strict_protobuf_fields(data: bytes, context: str):
    """Read every protobuf field and reject duplicates, bad wires and truncation."""
    fields = {}
    offset = 0
    while offset < len(data):
        tag, offset = _read_protobuf_varint(data, offset, context)
        field, wire = tag >> 3, tag & 7
        if not field or field in fields:
            raise ValueError(f"{context} protobuf字段非法或重复")
        if wire == 0:
            value, offset = _read_protobuf_varint(data, offset, context)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if size > len(data) - offset:
                raise ValueError(f"{context} protobuf字段截断")
            value = data[offset:offset + size]
            offset += size
        elif wire == 2:
            size, offset = _read_protobuf_varint(data, offset, context)
            if size > len(data) - offset:
                raise ValueError(f"{context} protobuf载荷截断")
            value = data[offset:offset + size]
            offset += size
        else:
            raise ValueError(f"{context} protobuf不支持的wire类型")
        fields[field] = wire, value
    return fields


def _timestamp_us_from_field(field, context: str) -> int:
    if field is None or field[0] != 2 or not isinstance(field[1], bytes):
        raise ValueError(f"{context}字段1时间戳缺失或类型非法")
    timestamp = _strict_protobuf_fields(field[1], f"{context} Timestamp")
    seconds_field = timestamp.get(1)
    nanos_field = timestamp.get(2)
    if (seconds_field is None or seconds_field[0] != 0
            or nanos_field is None or nanos_field[0] != 0):
        raise ValueError(f"{context} Timestamp seconds/nanos缺失或类型非法")
    seconds = seconds_field[1]
    nanos = nanos_field[1]
    if seconds >= 2**63:
        seconds -= 2**64
    if not 0 <= nanos < 1_000_000_000:
        raise ValueError(f"{context} Timestamp nanos超出范围")
    return seconds * 1_000_000 + nanos // 1000


def _expected_camera_frame_ids(topic: str) -> Tuple[str, str]:
    """Accept the topic identity with or without one optical-frame suffix."""
    normalized = topic.strip("/").replace("/", "_")
    if not normalized:
        raise ValueError("相机topic为空")
    return normalized, normalized + "_optical_frame"


_RAW_IMAGE_FRAME_IDS = {
    f"/camera/{role}": f"camera_{role}"
    for role in ("depth", "depth_rgb", "left", "right", "up", "color",
                 "front", "back", "top", "side_left", "side_right")
}

# 非JD相机消息的 frame_id/topic 身份一致性校验：部分录制栈写入 MAC/sensor 路径
# 身份（如 54:14:FD:26:3B:CD/sensor-2-0/stream-0），与 topic 推导身份不一致。
# 身份不参与任何分析计算，暂时停用一致性校验；字段仍按结构保留供排查。
# JD（jd.CompressedVideo）走独立协议，camera_id 与 topic 的身份校验保持启用。
CAMERA_FRAME_ID_VALIDATION = False


def _camera_frame_id(field, context: str) -> str:
    """非JD相机身份字段：存在且可解码时原样保留，缺失/类型不符/非UTF-8时返回空串."""
    if field is None or field[0] != 2 or not isinstance(field[1], bytes):
        return ''
    try:
        return field[1].decode('utf-8')
    except UnicodeDecodeError:
        return ''


def parse_raw_image(data: bytes, topic: Optional[str]) -> dict:
    """D3B RawImage: timestamp/width/height/encoding/step/data/frame_id = 1..7.

    This is the embedded foxglove.RawImage descriptor used by the recording
    producer, not the CompressedVideo field layout. Never search pixel bytes
    for timestamps or expose them as a compressed bitstream.
    """
    context = "foxglove.RawImage"
    fields = _strict_protobuf_fields(data, context)
    timestamp_us = _timestamp_us_from_field(fields.get(1), context)
    if not -62135596800_000000 <= timestamp_us <= 253402300799_999999:
        raise ValueError(f"{context} Timestamp seconds超出范围")

    def uint32(number, name):
        field = fields.get(number)
        if field is None or field[0] != 0 or not 0 < field[1] <= 0xffffffff:
            raise ValueError(f"{context}字段{number} {name}缺失、类型非法或超出范围")
        return field[1]

    def text(number, name, codec):
        field = fields.get(number)
        if field is None or field[0] != 2 or not field[1]:
            raise ValueError(f"{context}字段{number} {name}缺失或类型非法")
        try:
            return field[1].decode(codec)
        except UnicodeDecodeError as exc:
            raise ValueError(f"{context}字段{number} {name}不是{codec}") from exc

    width, height, step = uint32(2, "width"), uint32(3, "height"), uint32(5, "step")
    encoding = text(4, "encoding", "ascii").lower()
    if not re.fullmatch(r"[a-z0-9_]+", encoding) or encoding in (
            "h264", "h265", "avc", "hevc", "jpeg", "mjpeg", "png"):
        raise ValueError(f"{context}字段4 encoding不是原始像素编码: {encoding!r}")
    frame_id = _camera_frame_id(fields.get(7), context)
    if topic not in _RAW_IMAGE_FRAME_IDS:
        raise ValueError(f"{context}缺少或不支持的固定topic: {topic!r}")
    if CAMERA_FRAME_ID_VALIDATION and frame_id != _RAW_IMAGE_FRAME_IDS[topic]:
        raise ValueError(f"{context}字段7 frame_id与topic不一致: {frame_id!r} != {_RAW_IMAGE_FRAME_IDS[topic]!r}")

    payload = fields.get(6)
    if payload is None or payload[0] != 2 or not payload[1]:
        raise ValueError(f"{context}字段6 data缺失或类型非法")
    # Row padding is legal. Check known pixel widths; other raw encodings still
    # require a positive row stride and exactly height * step bytes.
    pixel_bytes = {"mono8": 1, "mono16": 2, "rgb8": 3, "bgr8": 3,
                   "rgba8": 4, "bgra8": 4, "rgb16": 6, "bgr16": 6,
                   "rgba16": 8, "bgra16": 8}.get(encoding, 1)
    numeric = re.fullmatch(r"(8|16|32|64)[usf]c([1-9][0-9]*)", encoding)
    if numeric:
        pixel_bytes = int(numeric[1]) // 8 * int(numeric[2])
    if step < width * pixel_bytes:
        raise ValueError(f"{context}字段5 step小于width对应的像素行长度")
    if len(payload[1]) != height * step:
        raise ValueError(f"{context}字段6 data长度与height * step不一致: {len(payload[1])} != {height * step}")
    return dict(timestamp_us=timestamp_us, frame_id=frame_id, format=encoding,
                width=width, height=height, step=step, data=payload[1])


def parse_compressed_video(data: bytes, schema_name="", topic=None) -> dict:
    """Camera parser compatibility entry; dispatch RawImage by schema name."""
    if schema_name == "foxglove.RawImage":
        return parse_raw_image(data, topic)
    if schema_name == "jd.CompressedVideo":
        from .jd import video
        return video(data, topic)
    context = schema_name or "相机消息"
    fields = _strict_protobuf_fields(data, context)
    timestamp_us = _timestamp_us_from_field(fields.get(1), context)
    identity = fields.get(2)
    payload = fields.get(3)
    encoding = fields.get(4)
    if topic is None:
        raise ValueError(f"{context}缺少topic，无法确认相机角色")
    frame_id = _camera_frame_id(identity, context)
    if CAMERA_FRAME_ID_VALIDATION:
        expected_frame_ids = _expected_camera_frame_ids(topic)
        if frame_id not in expected_frame_ids:
            raise ValueError(
                f"相机frame_id/camera_id与topic不一致: {frame_id!r}，允许值: {expected_frame_ids!r}")
    if payload is None or payload[0] != 2 or not isinstance(payload[1], bytes) or not payload[1]:
        raise ValueError(f"{context}字段3视频/图像载荷缺失或非法")
    if encoding is None or encoding[0] != 2 or not isinstance(encoding[1], bytes):
        raise ValueError(f"{context}字段4编码格式缺失或类型非法")
    try:
        format_name = encoding[1].decode("ascii").lower()
    except UnicodeDecodeError as exc:
        raise ValueError(f"{context}字段4编码格式不是ASCII") from exc
    if not format_name:
        raise ValueError(f"{context}字段4编码格式为空")
    sei_timestamp = None
    sei_delta_us = None
    if format_name in ("h264", "h265"):
        # SEI重复/冲突仍按SEI结构错误处理；时间差超容差不阻断解析，
        # 由提取层记录审计结果并在SEI对齐报告中展示。
        sei_timestamp = extract_sei_mcap(payload[1], format_name)
        if sei_timestamp is not None:
            sei_delta_us = sei_timestamp - timestamp_us
    return {
        "h264_data": payload[1],
        "format": format_name,
        "frame_id": frame_id,
        "timestamp_us": timestamp_us,
        "sei_timestamp": sei_timestamp,
        "sei_delta_us": sei_delta_us,
    }


def _iter_annex_b_nalus(data: bytes):
    """Yield NAL bytes without Annex-B start codes, preserving source order."""
    starts = list(_ANNEX_B_START_CODE_RE.finditer(data))
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        nal = data[match.end():end]
        if nal:
            yield nal


def _sei_rbsp(nal: bytes, codec: str) -> Optional[bytes]:
    if codec == "h264":
        if not nal or nal[0] & 0x1f != 6:
            return None
        payload = nal[1:]
    elif codec == "h265":
        if len(nal) < 2 or ((nal[0] >> 1) & 0x3f) not in (39, 40):
            return None
        payload = nal[2:]
    else:
        return None
    # Remove emulation-prevention bytes only inside a confirmed SEI NAL.
    rbsp = bytearray()
    zero_count = 0
    for byte in payload:
        if zero_count >= 2 and byte == 3:
            zero_count = 0
            continue
        rbsp.append(byte)
        zero_count = zero_count + 1 if byte == 0 else 0
    return bytes(rbsp)


def extract_sei_mcap(video_data: bytes, codec: str = "h264") -> Optional[int]:
    """Extract exactly one timestamp from confirmed H.264/H.265 SEI NALs.

    Bytes in non-SEI NALs are never searched. Multiple equal timestamps are a
    duplicate protocol error; different timestamps are a conflict.
    """
    codec = (codec or "").lower()
    if codec not in ("h264", "h265"):
        return None
    timestamps = []
    pattern = re.compile(rb"timestamp_us=(\d+)")
    marker = b"timestamp_us="
    for nal in _iter_annex_b_nalus(video_data):
        rbsp = _sei_rbsp(nal, codec)
        if rbsp is None:
            continue
        matches = list(pattern.finditer(rbsp))
        if marker in rbsp and not matches:
            raise ValueError(f"{codec.upper()} SEI timestamp_us字段非法")
        timestamps.extend(int(match.group(1)) for match in matches)
    if not timestamps:
        return None
    if len(timestamps) > 1:
        if len(set(timestamps)) == 1:
            raise ValueError(f"{codec.upper()} SEI timestamp_us重复")
        raise ValueError(f"{codec.upper()} SEI timestamp_us冲突: {timestamps}")
    return timestamps[0]


def extract_foxglove_timestamp(data: bytes) -> int:
    """Strictly read camera field 1 Timestamp; malformed protobuf is an error."""
    fields = _strict_protobuf_fields(data, "普通相机")
    return _timestamp_us_from_field(fields.get(1), "普通相机")


def extract_camera_message_timestamp(
        data: bytes, log_time_ns: Optional[int] = None,
        schema_name: str = "", topic: Optional[str] = None) -> int:
    """普通（非JD）MCAP相机时间戳契约。

    ``log_time_ns``仅为旧调用签名兼容，不参与时间戳选择；字段缺失报错。
    相机身份字段仅解析保留，不做topic一致性校验（校验由
    CAMERA_FRAME_ID_VALIDATION统一控制）。H.264/H.265 的SEI与字段1时间差
    在SEI_TOLERANCE_US内视为一致，超容差或SEI缺失不阻断解析，由提取层
    记录审计并在SEI对齐报告中展示。
    """
    del log_time_ns
    return parse_compressed_video(data, schema_name, topic)["timestamp_us"]


def extract_imu_ts(data: bytes, log_time_ns: Optional[int] = None, schema_name="") -> Optional[int]:
    if schema_name == "jd.Imu":
        from .jd import imu_timestamp
        return imu_timestamp(data)
    if schema_name.lower() == "sensors.imu":
        fields = _strict_protobuf_fields(data, schema_name)
        return _timestamp_us_from_field(fields.get(1), schema_name)
    if data:
        m = _IMU_TS_RE.search(data)
        if m:
            return int(m.group(1))
    if log_time_ns is not None:
        return log_time_ns // 1000
    return None


def _corruption_like(exc: Exception) -> bool:
    """记录框架溢出/截断或块CRC不符属于数据区损坏；业务协议错误不算."""
    import struct
    try:
        from mcap.stream_reader import CRCValidationError
    except ImportError:
        CRCValidationError = ()
    return isinstance(exc, (OverflowError, struct.error, EOFError, CRCValidationError))


def _locate_mcap_corruption(path: Path):
    """只读定位首个损坏 chunk，并统计损坏前已读/summary声明的消息数.

    只走记录框架、不解析消息内容；遇到首个坏块即停，内存以单个 chunk 为界。
    无法确认（文件不可读、框架本身越界、chunk 过大）时返回 None，不猜造位置。
    """
    import struct
    import zlib
    path = Path(path)
    try:
        total_size = path.stat().st_size
        read_counts: Dict[int, int] = {}
        declared = None
        declared_total = None
        bad_offset = None
        bad_inner = None
        bad_reason = ''
        with open_source(path) as stream:
            if stream.read(8) != b'\x89MCAP0\r\n':
                return None
            # 声明计数直接从 summary 区读取：数据区可能已损坏，不能依赖全量扫描。
            if total_size >= 45:
                stream.seek(total_size - 37)  # Footer 记录(29字节) + 尾部magic(8字节)
                footer = stream.read(29)
                if footer[0] == 0x02 and struct.unpack_from('<Q', footer, 1)[0] == 20:
                    summary_start = struct.unpack_from('<Q', footer, 9)[0]
                    if 8 <= summary_start < total_size - 37:
                        stream.seek(summary_start)
                        while stream.tell() < total_size - 37:
                            h = stream.read(9)
                            if len(h) < 9:
                                break
                            ln = struct.unpack_from('<Q', h, 1)[0]
                            if ln > total_size - stream.tell():
                                break
                            if h[0] == 0x0B and ln >= 46:  # Statistics
                                body = stream.read(ln)
                                declared_total = struct.unpack_from('<Q', body, 0)[0]
                                # 26..42 为消息起止时间；42 起是通道计数 map 的字节长度。
                                pos = 46
                                count = struct.unpack_from('<I', body, 42)[0] // 10
                                declared = {}
                                for _ in range(count):
                                    if pos + 10 > len(body):
                                        break
                                    cid, num = struct.unpack_from('<HQ', body, pos)
                                    declared[cid] = num
                                    pos += 10
                                break
                            stream.seek(ln, 1)
            stream.seek(8)
            while bad_offset is None:
                header = stream.read(9)
                if len(header) < 9:
                    break
                op = header[0]
                length = struct.unpack_from('<Q', header, 1)[0]
                offset = stream.tell() - 9
                if length > total_size - stream.tell():
                    break  # 顶层框架越界：无法可靠定位，交给原始异常说明
                if op == 0x06 and length <= 64 * 1024 * 1024:  # Chunk
                    body = stream.read(length)
                    usize, ucrc = struct.unpack_from('<QI', body, 16)
                    comp_len = struct.unpack_from('<I', body, 28)[0]
                    compression = body[32:32 + comp_len].decode('utf-8', 'replace')
                    data_start = 32 + comp_len + 8
                    # 按声明的 records_length 取数据，排除记录级尾部CRC。
                    records_length = struct.unpack_from('<Q', body, 32 + comp_len)[0]
                    raw = body[data_start:data_start + records_length]
                    try:
                        if compression == 'lz4':
                            import lz4.frame
                            raw = lz4.frame.decompress(raw)
                        elif compression == 'zstd':
                            import zstandard
                            raw = zstandard.decompress(raw, usize)
                        elif compression:
                            continue  # 未知压缩：不猜造损坏位置
                    except Exception:
                        bad_offset, bad_reason = offset, 'chunk解压失败'
                        break
                    if ucrc and zlib.crc32(raw) != ucrc:
                        bad_offset, bad_reason = offset, 'chunk数据CRC不符'
                        break
                    i = 0
                    while i + 9 <= len(raw):
                        rop = raw[i]
                        rlen = struct.unpack_from('<Q', raw, i + 1)[0]
                        if rlen > len(raw) - i - 9:
                            bad_offset, bad_inner, bad_reason = offset, i, 'chunk内记录框架越界'
                            break
                        if rop == 0x05 and rlen >= 22:
                            cid = struct.unpack_from('<H', raw, i + 9)[0]
                            read_counts[cid] = read_counts.get(cid, 0) + 1
                        i += 9 + rlen
                    if bad_offset is None and i < len(raw):
                        bad_offset, bad_inner, bad_reason = offset, i, 'chunk尾部记录头不完整'
                else:
                    stream.seek(length, 1)
        if bad_offset is None:
            return None
        read_total = sum(read_counts.values())
        location = f'文件偏移 {bad_offset}'
        if bad_inner is not None:
            location += f'（块内偏移 {bad_inner}）'
        text = f'MCAP数据区损坏：{bad_reason}，首个损坏chunk {location}'
        if declared_total is not None:
            text += f'；消息数 声明{declared_total}/损坏前已读{read_total}'
            if declared:
                detail = '、'.join(
                    f'channel={cid}:声明{declared.get(cid, 0)}/已读{read_counts.get(cid, 0)}'
                    for cid in sorted(set(declared) | set(read_counts)))
                text += f'（{detail}）'
        return text
    except Exception:
        return None


_CORRUPTION_DIAGNOSIS_CACHE: Dict[tuple, Optional[str]] = {}


def mcap_read_error(path: Path, exc: Exception) -> str:
    """Only name an unfinished container when its physical end marker is absent."""
    path = Path(path)
    detail = f'{type(exc).__name__}: {exc}'.rstrip(': ')
    magic = b'\x89MCAP0\r\n'
    try:
        with open_source(path) as stream:
            header = stream.read(8)
            length = stream.seek(0, 2)
            stream.seek(max(0, length - 8))
            trailer = stream.read(8)
        if header == magic and (length < 16 or trailer != magic):
            return 'MCAP未完整收尾（缺少结束标记）；' + detail
    except (OSError, CryptoError):
        pass  # Preserve the original I/O error instead of guessing a corruption cause.
    if _corruption_like(exc):
        # 同一文件重试3次只定位一次；文件变化后重新扫描。
        try:
            stat = path.stat()
            key = (str(path), stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = None
        diagnosis = _CORRUPTION_DIAGNOSIS_CACHE.get(key) if key else None
        if key and key not in _CORRUPTION_DIAGNOSIS_CACHE:
            diagnosis = _locate_mcap_corruption(path)
            if len(_CORRUPTION_DIAGNOSIS_CACHE) >= 8:
                _CORRUPTION_DIAGNOSIS_CACHE.clear()
            _CORRUPTION_DIAGNOSIS_CACHE[key] = diagnosis
        if diagnosis:
            return diagnosis + '；' + detail
    return detail


def extract_depth_timestamps(mcap_path: Path, *, checkpoint=None) -> Tuple[List[int], List[int], str]:
    import time
    failures = []
    for attempt in range(1, 4):
        if checkpoint:
            checkpoint()
        timestamps, rows, error = _extract_depth_timestamps_once(mcap_path, checkpoint=checkpoint)
        if not error:
            return timestamps, rows, ''
        failures.append(f'第{attempt}次：{error}')
        if attempt < 3:
            time.sleep(.05)
    return [], [], 'depth MCAP读取失败（已尝试3次）：' + '；'.join(failures)


def _extract_depth_timestamps_once(mcap_path: Path, *, checkpoint=None):
    """从 depth 等 mcap 提取每帧时间戳 (µs).

    普通/深度相机严格读取 protobuf field 1 的 Timestamp，不回退 log_time；
    压缩视频身份字段仅解析保留。H.264/H.265 的SEI与字段1时间差按
    SEI_TOLERANCE_US 核对，超容差/缺失不阻断解析，审计结果供SEI对齐报告。
    JD 使用独立自定义字段布局并保持原有严格SEI校验。
    返回 (timestamps, rows, error); rows 为 0 基帧号.
    """
    mcap_path = Path(mcap_path)
    ts = CameraTimeline()
    ts.sei_align_audit = {}
    notice_keys = set()
    sei_capable = False
    sei_values = []
    try:
        boundary = McapBoundaryCapture(mcap_path)
        observed_counts = collections.Counter()
        _check_mcap_envelope(mcap_path)
        _, _, expected_counts, expected_total = _mcap_summary_contract(mcap_path)
        with open_source(mcap_path) as f:
            for _s, _ch, msg in iter_mcap_messages_file_order(f, validate_crcs=True, checkpoint=checkpoint):
                observed_counts[_ch.id] += 1
                schema_name = getattr(_s, "name", "")
                if (_is_camera_info_message(_ch.topic, schema_name)
                        or _mcap_topic_role(_ch.topic) is None):
                    continue
                parsed = parse_compressed_video(msg.data, schema_name, _ch.topic)
                format_name = parsed.get("format", "").lower()
                if format_name not in ("h264", "h265"):
                    key = (_ch.topic, format_name)
                    if key not in notice_keys:
                        notice_keys.add(key)
                        ts.notices.append(_no_sei_format_notice(
                            mcap_path, _ch.topic, format_name))
                if format_name in ("h264", "h265"):
                    sei_capable = True
                if schema_name == "jd.CompressedVideo":
                    t = parsed["timestamp_us"]
                    if extract_sei_mcap(
                            parsed.get("h264_data", b""), parsed.get("format", "")) != t:
                        raise ValueError("JD视频SEI与消息时间不一致或SEI缺失")
                else:
                    t = parsed["timestamp_us"]
                    if format_name in ("h264", "h265"):
                        _record_sei_audit(ts.sei_align_audit,
                                          _mcap_topic_role(_ch.topic) or 'depth',
                                          str(mcap_path), observed_counts[_ch.id], t,
                                          parsed.get("sei_timestamp"))
                if t is not None:
                    ts.append(t)
                    # 与字段1逐条对齐；非H.26x帧保留空位，导出时按行号对应消息。
                    sei_values.append(
                        parsed.get("sei_timestamp")
                        if format_name in ("h264", "h265") else None)
                boundary.add(_ch, schema_name, '相机', _mcap_topic_role(_ch.topic),
                             t, observed_counts[_ch.id], '消息字段1')
        _validate_mcap_message_counts(expected_counts, expected_total, observed_counts)
        ts.read_audit = boundary.finish()
        if sei_capable:
            ts.sei_timelines = {'depth': sei_values}
    except AnalysisStopped:
        raise
    except Exception as e:  # noqa: BLE001
        detail = mcap_read_error(mcap_path, e)
        return [], [], f"depth mcap 解析失败: {detail}"
    if not ts:
        return [], [], "depth mcap 未提取到时间戳"
    return ts, list(range(len(ts))), ""




class ImuTimeline(list):
    """Raw arrival order plus per-channel ordering evidence (channels may interleave)."""

    def __init__(self):
        super().__init__()
        self.order_valid = True
        self.source_sequences = []
        # 相机角色 -> 与字段1逐条对齐的SEI时间戳（无SEI的帧为None），仅供可选对照导出。
        self.sei_timelines = {}
        self.sei_formats = set()
        # 各通道实际读取的时间戳来源，用于导出文件的字段标识命名。
        self.timestamp_bases = set()
        # A declared channel can legitimately contain zero messages.  Keep that
        # state separate from the list contents so callers may emit a header-only
        # IMU evidence file without treating the stream as valid analysis data.
        self.channel_present = False


class CameraTimeline(list):
    """Camera timestamps plus non-error codec notices."""

    def __init__(self):
        super().__init__()
        self.notices = []
        self.sei_align_audit = {}
        # 与字段1逐条对齐的SEI时间戳（无SEI的帧为None），仅供可选对照导出。
        self.sei_timelines = {}


def _parse_glove_message(data, topic):
    """Read the stable GloveImu scalar fields needed for stream attribution."""
    fields = _strict_protobuf_fields(data, "ego.GloveImu")

    def integer(number, required=True):
        item = fields.get(number)
        if item is None:
            if required:
                raise ValueError(f"ego.GloveImu字段{number}缺失")
            return 0
        if item[0] != 0:
            raise ValueError(f"ego.GloveImu字段{number}类型非法")
        return item[1]

    timestamp = integer(1)
    board_id = integer(5)
    node_id = integer(6)
    sensor_type = integer(24, required=False)
    valid = integer(30, required=False)
    task = "imu" if 1 <= node_id <= 12 else "force" if 13 <= node_id <= 17 else "unknown"
    expected_sensor_type = {"imu": 0, "force": 1}.get(task)

    if not timestamp or board_id not in (1, 2) or node_id <= 0:
        raise ValueError("ego.GloveImu时间戳/board_id/node_id非法")
    expected_board = 1 if "/glove/L/" in topic else 2 if "/glove/R/" in topic else None
    if expected_board is not None and board_id != expected_board:
        raise ValueError(f"{topic} board_id={board_id}与topic左右手不一致")
    return dict(timestamp_us=timestamp, board_id=board_id, node_id=node_id,
                task=task, expected_sensor_type=expected_sensor_type,
                sensor_type=sensor_type, valid=valid,
                usb_seq=integer(4, required=False),
                sync_count=integer(7, required=False),
                connection=integer(3, required=False),
                requested_mode=integer(8, required=False),
                finite=integer(23, required=False))


class McapBoundaryCapture:
    """Constant-size endpoints per actual channel, collected during the first scan."""
    def __init__(self, path):
        self.path = Path(path)
        stat = self.path.stat()
        self.signature = (stat.st_size, stat.st_mtime_ns)
        self.streams = {}

    def add(self, channel, schema, kind, role, timestamp, ordinal, basis, error=''):
        entry = self.streams.setdefault(channel.id, dict(
            channel_id=channel.id, topic=channel.topic, schema=schema,
            kind=kind, role=role, count=0, first=None, last=None,
            first_message=None, last_message=None, timestamp_basis=basis, error=''))
        if entry['timestamp_basis'] != basis:
            error = error or '同通道时间戳来源发生变化'
        if error or timestamp is None:
            entry['error'] = entry['error'] or error or '通道消息未提取到时间戳'
            return
        if not entry['count']:
            entry['first'], entry['first_message'] = timestamp, ordinal
        entry['last'], entry['last_message'] = timestamp, ordinal
        entry['count'] += 1

    def finish(self):
        stat = self.path.stat()
        if self.signature != (stat.st_size, stat.st_mtime_ns):
            raise OSError('MCAP文件在读取期间发生变化')
        return dict(signature=self.signature, error='', mcap_streams=list(self.streams.values()))


def _no_sei_format_notice(mcap_path: Path, topic: str, format_name: str) -> str:
    shown_format = format_name or "未知"
    return (f"{Path(mcap_path).name}:{topic} 编码格式 {shown_format} 无SEI；"
            "使用消息字段1时间戳分析（非错误）")


def _is_grip_topic(topic: str, schema_name: str = "") -> bool:
    """识别夹爪位置流；兼容 grip/gripper 命名与 UMI 固件 /mag_encoder + ego.MagEncoder。

    与 CSV 发现 _csv_source_kind 的夹爪口径一致。
    """
    name = topic.lower()
    schema = schema_name.lower()
    return ("grip" in name or "mag_encoder" in name or "magencoder" in name
            or schema.endswith("magencoder"))


def _is_imu_info_message(topic: str, schema_name: str = "") -> bool:
    """Calibration/info packets are not sampled IMU records."""
    topic_name = topic.lower()
    schema = schema_name.lower().replace("_", "")
    return "imu_info" in topic_name or "imuinfo" in topic_name or schema.endswith("imuinfo")


def _mcap_summary_contract(mcap_path: Path):
    """Return whether the MCAP summary declares IMU and grip channels.

    Empty channels never appear in ``iter_messages``.  The summary is therefore
    the only non-destructive way to distinguish a declared-but-empty IMU stream
    from a file that has no IMU stream at all.  Legal MCAP files may omit their
    summary; actual messages still mark the channel as present in the streaming
    pass below.
    """
    try:
        from mcap.reader import make_reader
        with open_source(mcap_path) as stream:
            summary = make_reader(stream).get_summary()
        if summary is None:
            return False, False, None, None

        imu_present = False
        grip_present = False
        for channel in summary.channels.values():
            topic = channel.topic
            schema = summary.schemas.get(channel.schema_id)
            schema_name = getattr(schema, "name", "")
            if (_mcap_topic_role(topic) is not None
                    and not _is_camera_info_message(topic, schema_name)):
                continue
            topic_lower = topic.lower()
            if (not topic_lower.startswith("/glove/")
                    and any(token in topic_lower for token in ("imu", "accel", "gyro"))
                    and not _is_imu_info_message(topic, schema_name)):
                imu_present = True
            elif _is_grip_topic(topic, schema_name):
                grip_present = True
        statistics = summary.statistics
        if statistics is None:
            return imu_present, grip_present, None, None
        return (imu_present, grip_present,
                dict(statistics.channel_message_counts), statistics.message_count)
    except Exception:  # Missing/corrupt summary is handled by the streaming pass.
        return False, False, None, None


def _declared_sensor_channels(mcap_path: Path) -> Tuple[bool, bool]:
    """Compatibility helper returning declared IMU/grip presence only."""
    imu_present, grip_present, _counts, _total = _mcap_summary_contract(mcap_path)
    return imu_present, grip_present


def _validate_mcap_message_counts(expected_by_channel, expected_total,
                                  observed_by_channel) -> None:
    """Reject a silently incomplete streaming pass when summary statistics exist."""
    if expected_by_channel is None or expected_total is None:
        return
    observed = dict(observed_by_channel)
    observed_total = sum(observed.values())
    differences = []
    for channel_id in sorted(set(expected_by_channel) | set(observed)):
        expected = expected_by_channel.get(channel_id, 0)
        actual = observed.get(channel_id, 0)
        if expected != actual:
            differences.append(f"channel={channel_id}:声明{expected}/读取{actual}")
    if expected_total != observed_total or differences:
        detail = "、".join(differences[:10]) or "各通道计数之和不符"
        raise OSError(
            f"MCAP消息读取不完整: 总数声明{expected_total}/读取{observed_total}; {detail}")


def _record_sei_audit(audit, role, source, sequence, timestamp_us, sei_timestamp):
    """逐通道记录字段1与SEI时间差；仅超容差/缺失样本保留明细（最多200条）."""
    info = audit.setdefault(role, dict(
        source=source, total=0, missing=0, out_of_tolerance=0,
        max_abs_delta_us=0, samples=[]))
    info['total'] += 1
    if sei_timestamp is None:
        info['missing'] += 1
        sample = dict(sequence=sequence, timestamp_us=timestamp_us,
                      sei_timestamp=None, delta_us=None,
                      reason=f'SEI缺失（容差{SEI_TOLERANCE_US}µs）')
    else:
        delta = sei_timestamp - timestamp_us
        info['max_abs_delta_us'] = max(info['max_abs_delta_us'], abs(delta))
        if abs(delta) <= SEI_TOLERANCE_US:
            return
        info['out_of_tolerance'] += 1
        sample = dict(sequence=sequence, timestamp_us=timestamp_us,
                      sei_timestamp=sei_timestamp, delta_us=delta,
                      reason=f'SEI与字段1时间差{delta}µs，超出容差{SEI_TOLERANCE_US}µs')
    if len(info['samples']) < 200:
        info['samples'].append(sample)


def extract_mcap_sensor_timestamps(
        mcap_path: Path, log=None, *, isolate_camera_errors: bool = False, checkpoint=None,
) -> Tuple[Dict[str, List[int]], List[int], List[int]]:
    """Retry container failures, never returning an incomplete read's prefix.

    Analysis may isolate malformed camera messages by role. Such roles return
    empty timelines and explicit ``imu.camera_errors``; other roles are usable
    only after the entire container and its message counts have been validated.
    The strict public default continues to reject any malformed message.
    """
    import time
    failures = []
    for attempt in range(1, 4):
        if checkpoint:
            checkpoint()
        try:
            return _extract_mcap_sensor_timestamps_once(
                mcap_path, log, isolate_camera_errors=isolate_camera_errors, checkpoint=checkpoint)
        except AnalysisStopped:
            raise
        except Exception as exc:
            failures.append(f"第{attempt}次: {mcap_read_error(mcap_path, exc)}")
            if attempt < 3:
                time.sleep(.05)
    raise OSError("MCAP读取失败（已尝试3次）：" + "；".join(failures))


def _extract_mcap_sensor_timestamps_once(mcap_path: Path, log=None, *, isolate_camera_errors=False,
                                        checkpoint=None):
    """从 MCAP 单次提取相机、IMU 和夹爪时间戳 (µs)。"""
    from ego_checker.data.csv_readers import SensorSequence
    # 加密源经流式解密读取；来源/审计仍记录原始路径，保证报告可回溯。
    source_path = Path(mcap_path)
    boundary = McapBoundaryCapture(source_path)
    _check_mcap_envelope(source_path)
    cams: Dict[str, List[int]] = {}
    imu_ts = ImuTimeline()
    grip_ts = ImuTimeline()
    imu_ts.jd_layout = False
    imu_ts.notices = []
    imu_ts.camera_errors = {}
    imu_ts.sei_align_audit = {}
    (imu_ts.channel_present, grip_ts.channel_present,
     expected_counts, expected_total) = _mcap_summary_contract(source_path)
    from ego_checker.data.audio import McapAudioStreams
    audio_streams = McapAudioStreams(source_path, checkpoint=checkpoint)
    observed_counts = collections.Counter()
    observed_topic_counts = collections.Counter()
    notice_keys = set()
    previous_imu = {}
    imu_by_channel = {}
    grip_by_channel = {}
    glove_by_stream = {}
    glove_channel_counts = collections.Counter()
    with open_source(source_path) as f:
        # Legal MCAP may omit summary. Discover channels in the actual data stream.
        for global_ordinal, (_schema, channel, msg) in enumerate(
                iter_mcap_messages_file_order(
                    f, validate_crcs=True, checkpoint=checkpoint), 1):
            observed_counts[channel.id] += 1
            observed_topic_counts[channel.topic] += 1
            audio_streams.consume(_schema, channel, msg)
            if getattr(_schema, "name", "") in ("jd.CompressedVideo", "jd.Imu", "jd.FramePts"):
                imu_ts.jd_layout = True
            role = _mcap_topic_role(channel.topic)
            schema_name = getattr(_schema, "name", "")
            if role is not None and not _is_camera_info_message(
                    channel.topic, schema_name):
                if role in imu_ts.camera_errors:
                    continue  # 已失败的整路不可用；仍读完容器以校验 CRC 与消息总数。
                try:
                    parsed = parse_compressed_video(msg.data, schema_name, channel.topic)
                    if schema_name == "jd.CompressedVideo":
                        if extract_sei_mcap(parsed.get("h264_data", b""), parsed.get("format", "")) != parsed["timestamp_us"]:
                            raise ValueError("JD视频SEI与消息时间不一致或SEI缺失")
                except ValueError as exc:
                    if not isolate_camera_errors:
                        raise
                    imu_ts.camera_errors[role] = (
                        f'{source_path} topic={channel.topic} channel={channel.id} '
                        f'消息序号={observed_counts[channel.id]}: {exc}')
                    boundary.add(channel, schema_name, '相机', role, None,
                                 observed_counts[channel.id], '消息字段1', str(exc))
                    cams[role] = []  # 清除该来源已读前缀，不能成为成功分析或导出结果。
                    imu_ts.sei_timelines.pop(role, None)
                    imu_ts.sei_formats.discard(role)
                    continue
                format_name = parsed.get("format", "").lower()
                if format_name in ("h264", "h265"):
                    imu_ts.sei_formats.add(role)
                if format_name not in ("h264", "h265"):
                    key = (channel.topic, format_name)
                    if key not in notice_keys:
                        notice_keys.add(key)
                        imu_ts.notices.append(_no_sei_format_notice(
                            source_path, channel.topic, format_name))
                # 字段1为分析时间戳；H.264/H.265 与SEI的时间差超容差或SEI缺失
                # 不阻断解析，逐通道汇总后由SEI对齐报告展示。
                if schema_name != "jd.CompressedVideo" and format_name in ("h264", "h265"):
                    _record_sei_audit(imu_ts.sei_align_audit, role, str(source_path),
                                      observed_counts[channel.id], parsed["timestamp_us"],
                                      parsed.get("sei_timestamp"))
                ts = parsed["timestamp_us"]
                boundary.add(channel, schema_name, '相机', role, ts,
                             observed_counts[channel.id], '消息字段1')
                if ts is not None:
                    cams.setdefault(role, []).append(ts)
                    # 与字段1逐条对齐；非H.26x帧保留空位，导出时按行号对应消息。
                    imu_ts.sei_timelines.setdefault(role, []).append(
                        parsed.get("sei_timestamp")
                        if format_name in ("h264", "h265") else None)
            elif schema_name == "ego.GloveImu" or channel.topic.startswith("/glove/"):
                if schema_name != "ego.GloveImu":
                    raise ValueError(f"手套topic使用不支持的schema: {channel.topic} ({schema_name})")
                glove_channel_counts[channel.id] += 1
                glove = _parse_glove_message(msg.data, channel.topic)
                side = "L" if glove["board_id"] == 1 else "R"
                sensor = glove["task"]
                key = (side, sensor, glove["node_id"])
                stream = glove_by_stream.setdefault(key, dict(
                    side=side, sensor=sensor, node_id=glove["node_id"],
                    channel=channel.topic, timestamps=[],
                    sensor_type_values=set(), sensor_type_mismatches=0,
                    valid_values=set(), force_invalid=0,
                    usb_seq_values=[], sync_count_values=[]))
                stream["timestamps"].append(glove["timestamp_us"])
                stream["usb_seq_values"].append(glove["usb_seq"])
                stream["sync_count_values"].append(glove["sync_count"])
                stream["sensor_type_values"].add(glove["sensor_type"])
                if (glove["expected_sensor_type"] is not None
                        and glove["sensor_type"] != glove["expected_sensor_type"]):
                    stream["sensor_type_mismatches"] += 1
                stream["valid_values"].add(glove["valid"])
                if sensor == "force" and glove["valid"] != 1:
                    stream["force_invalid"] += 1
                boundary.add(channel, schema_name, "手套", f"{side}/{sensor}/{glove['node_id']}",
                             glove["timestamp_us"], glove_channel_counts[channel.id], "字段1 timestamp_us")
            elif (any(s in channel.topic.lower() for s in ("imu", "accel", "gyro"))
                  and not _is_imu_info_message(channel.topic, schema_name)):
                imu_ts.channel_present = True
                ts = extract_imu_ts(msg.data, msg.log_time, getattr(_schema, "name", ""))
                basis = (TIMESTAMP_BASIS_FIELD1
                         if schema_name == 'jd.Imu' or schema_name.lower() == 'sensors.imu'
                         else TIMESTAMP_BASIS_TEXT if _IMU_TS_RE.search(msg.data)
                         else TIMESTAMP_BASIS_LOG_TIME)
                imu_ts.timestamp_bases.add(basis)
                boundary.add(channel, schema_name, 'IMU', '', ts,
                             observed_counts[channel.id], basis)
                if ts is not None:
                    if channel.id in previous_imu and ts < previous_imu[channel.id]:
                        imu_ts.order_valid = False
                    previous_imu[channel.id] = ts
                    imu_ts.append(ts)
                    imu_by_channel.setdefault(channel.id, SensorSequence(
                        source=f'{source_path}#channel={channel.id}',
                        sensor_type=channel.topic)).append(ts)
            elif _is_grip_topic(channel.topic, getattr(_schema, "name", "")):
                grip_ts.channel_present = True
                ts = extract_imu_ts(msg.data, msg.log_time)
                # 与上面的调用保持一致：夹爪不传schema，因此只可能来自消息文本或log_time。
                grip_ts.timestamp_bases.add(
                    TIMESTAMP_BASIS_TEXT if _IMU_TS_RE.search(msg.data)
                    else TIMESTAMP_BASIS_LOG_TIME)
                if ts is not None:
                    grip_ts.append(ts)
                    grip_by_channel.setdefault(channel.id, SensorSequence(
                        source=f'{source_path}#channel={channel.id}',
                        sensor_type=channel.topic)).append(ts)
    _validate_mcap_message_counts(expected_counts, expected_total, observed_counts)
    imu_ts.read_audit = boundary.finish()
    imu_ts.read_audit["topic_counts"] = dict(observed_topic_counts)
    # 只有确实含H.26x消息的流才提供SEI对照；JPEG/RawImage不生成空的SEI列文件。
    imu_ts.sei_timelines = {
        role: values for role, values in imu_ts.sei_timelines.items()
        if role in imu_ts.sei_formats}
    # 保留每个通道在 MCAP 中的原始消息顺序；最近邻同步检查会自行建立
    # 排序索引，而连续性检查必须看到重复与倒退，不能在提取层静默消除。
    imu_ts.source_sequences = list(imu_by_channel.values())
    grip_ts.source_sequences = list(grip_by_channel.values())
    imu_ts.glove_streams = list(glove_by_stream.values())
    imu_ts.audio_streams = audio_streams
    imu_ts.topic_counts = dict(observed_topic_counts)
    return cams, imu_ts, grip_ts


def extract_mcap_timestamps(mcap_path: Path, log=None) -> Tuple[Dict[str, List[int]], List[int]]:
    """兼容旧接口：返回相机与 IMU；夹爪由 extract_mcap_sensor_timestamps 返回。"""
    cams, imu_ts, _grip_ts = extract_mcap_sensor_timestamps(mcap_path, log=log)
    return cams, imu_ts  # Caller validates order before building a nearest-neighbor index.
