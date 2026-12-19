"""JD schema-1字段读取；整数微秒不经浮点秒，保留原始记录。"""
import re
from pathlib import Path


BASE_PATTERN = r"[A-Za-z0-9]{16}[0-9]{6}V[0-9]{8}"
CAMERA_ROLES = {1: "left_rgb", 2: "right_rgb", 3: "side_left", 4: "side_right"}
CAMERA_TOPICS = {1: "camra/left", 2: "camra/right",
                 3: "camra/bottom_left", 4: "camra/bottom_right"}


def camera_file(name):
    match = re.fullmatch(r"(" + BASE_PATTERN + r")_([1-4])\.mp4", name)
    return (match[1], int(match[2])) if match else None


def read_camera_pts(video_path):
    """按视频文件精确关联共享PTS；保留物理行号，不猜时间列或其它组。"""
    identity = camera_file(Path(video_path).name)
    if identity is None:
        return [], [], "不是JD相机文件"
    base, camera = identity
    timestamps, rows = [], []
    counts = {index: 0 for index in CAMERA_ROLES}
    try:
        with Path(video_path).with_name(base + "_pts.csv").open(encoding="utf-8") as source:
            for row, line in enumerate(source):
                cells = line.rstrip("\n").split(",")
                if (len(cells) != 3 or cells[0] not in ("1", "2", "3", "4")
                        or not cells[1].isascii() or not cells[1].isdecimal()):
                    raise ValueError("JD PTS列或镜头编号非法")
                current = int(cells[0])
                if int(cells[1]) != counts[current]:
                    raise ValueError("JD PTS帧索引不连续")
                counts[current] += 1
                value = seconds_us(cells[2])
                if current == camera:
                    timestamps.append(value)
                    rows.append(row)
        if not timestamps:
            raise ValueError("JD PTS缺少本镜头数据")
    except (OSError, ValueError, UnicodeError) as error:
        return [], [], str(error)
    return timestamps, rows, ""


def seconds_us(text):
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]+\.[0-9]{6}", text):
        raise ValueError("JD时间必须为秒及六位小数")
    seconds, fraction = text.split(".")
    value = int(seconds) * 1_000_000 + int(fraction)
    if value > 2**64 - 1:
        raise ValueError("JD时间超过uint64范围")
    return value


def fields(data):
    offset = 0

    def varint():
        nonlocal offset
        result = 0
        for shift in range(0, 64, 7):
            if offset >= len(data):
                raise ValueError("JD protobuf截断")
            byte = data[offset]
            offset += 1
            if shift == 63 and byte > 1:
                raise ValueError("JD protobuf整数溢出")
            result |= (byte & 127) << shift
            if byte < 128:
                return result
        raise ValueError("JD protobuf非法varint")

    result = {}
    while offset < len(data):
        tag = varint()
        field, wire = tag >> 3, tag & 7
        if not field or field in result:
            raise ValueError("JD protobuf字段非法或重复")
        if wire == 0:
            result[field] = varint()
            continue
        if wire == 2:
            size = varint()
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError("JD protobuf不支持的wire类型")
        if size > len(data) - offset:
            raise ValueError("JD protobuf载荷截断")
        result[field] = data[offset:offset + size]
        offset += size
    return result


def video(data, topic=None):
    values = fields(data)
    if (type(values.get(1)) is not int or values[1] <= 0
            or values.get(2) not in (1, 2, 3, 4)
            or not isinstance(values.get(7), bytes) or not values[7]
            or values.get(6) not in (b"h264", b"h265")):
        raise ValueError("JD压缩视频字段缺失或非法")
    if topic is not None and topic != CAMERA_TOPICS[values[2]]:
        raise ValueError("JD视频camera_id与topic不一致")
    return {"h264_data": values[7], "format": values[6].decode("ascii"),
            "timestamp_us": values[1]}


def imu_timestamp(data):
    values = fields(data)
    if type(values.get(1)) is not int or values[1] <= 0:
        raise ValueError("JD IMU时间戳缺失或非法")
    return values[1]
