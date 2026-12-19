"""帧截取所需的相机时间轴：分段释放前暂存，截取时按 Part 回读.

分析阶段每段完成后、释放原始时间戳之前，把本段各路相机时间轴写入一次运行
独占的临时目录；截取阶段只回读被选中的 Part，常驻内存不再随分段数增长。
暂存只保存分析时实际使用的相机时间戳（已按分析口径归一化），不保存行号、
IMU 和音频，也不改写源数据。

暂存不可用（临时盘不可写、文件缺失或内容与结果不一致）时，按分析阶段记录的
相机来源重读源文件（方案 A），只作备选；重读结果必须与释放前固化的帧数及
首尾时间戳完全一致，否则拒绝截取该段，不猜测、不补齐。
"""
import json
import os
import shutil
import struct
import sys
import tempfile
from array import array
from pathlib import Path
from typing import Dict, List

from ego_checker.data.csv_readers import _read_frames_csv, normalize_ts, read_csv_timestamps
from ego_checker.domain.constants import PRESENTATION_COL


_MAGIC = b"EGOCAP01"
_HEADER_SIZE = struct.Struct("<I")
_TYPECODE = "q"


class CaptureTimelineError(OSError):
    """暂存或源文件回读不可用；调用方跳过该段截取并记录原因."""


def _write_values(stream, values: array) -> None:
    """按小端写入 int64 数组；大端平台先交换副本，不改变调用方数据."""
    if sys.byteorder == "big":
        values = array(values.typecode, values)
        values.byteswap()
    values.tofile(stream)


def _read_values(stream, count: int) -> array:
    values = array(_TYPECODE)
    if count:
        values.fromfile(stream, count)
        if sys.byteorder == "big":
            values.byteswap()
    return values


class CaptureTimelineSpool:
    """一次运行独占的相机时间轴暂存目录；写入、回读、清理都不触碰源数据."""

    def __init__(self, root: Path):
        self.root = Path(root)

    @classmethod
    def create(cls) -> "CaptureTimelineSpool":
        return cls(Path(tempfile.mkdtemp(prefix="egocheck_capture_")))

    def path_for(self, index: int) -> Path:
        return self.root / f"part_{int(index):06d}.bin"

    def store(self, index: int, result) -> None:
        """保存本段相机时间轴；失败抛出，不留下半成品文件."""
        roles = []
        arrays = []
        for role, camera in result.cameras.items():
            values = array(_TYPECODE, camera.timestamps)
            roles.append({
                "role": role,
                "count": len(values),
                "first": values[0] if values else None,
                "last": values[-1] if values else None,
            })
            arrays.append(values)
        header = json.dumps({"part": result.name, "roles": roles},
                            ensure_ascii=False).encode("utf-8")
        target = self.path_for(index)
        temporary = target.with_suffix(".tmp")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(temporary, "wb") as stream:
                stream.write(_MAGIC)
                stream.write(_HEADER_SIZE.pack(len(header)))
                stream.write(header)
                for values in arrays:
                    _write_values(stream, values)
            os.replace(temporary, target)
        except (OSError, OverflowError, ValueError) as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise CaptureTimelineError(
                f"相机时间轴暂存失败({result.name}): {exc}") from exc

    def load(self, index: int, result) -> Dict[str, array]:
        """回读并校验本段相机时间轴；任一角色不一致即拒绝整段."""
        target = self.path_for(index)
        try:
            with open(target, "rb") as stream:
                if stream.read(len(_MAGIC)) != _MAGIC:
                    raise CaptureTimelineError(
                        f"暂存文件格式不匹配({target.name})")
                raw = stream.read(_HEADER_SIZE.size)
                if len(raw) != _HEADER_SIZE.size:
                    raise CaptureTimelineError(f"暂存文件头不完整({target.name})")
                (size,) = _HEADER_SIZE.unpack(raw)
                header = json.loads(stream.read(size).decode("utf-8"))
                stored = {item["role"]: item for item in header.get("roles", [])}
                if set(stored) != set(result.cameras):
                    raise CaptureTimelineError(
                        f"暂存角色与分析结果不一致({result.name})")
                timelines = {}
                for role, item in stored.items():
                    values = _read_values(stream, int(item.get("count", 0)))
                    self._verify(role, values, item, result)
                    timelines[role] = values
        except FileNotFoundError as exc:
            raise CaptureTimelineError(
                f"缺少暂存文件({target.name})") from exc
        except (CaptureTimelineError, OSError, EOFError, ValueError) as exc:
            if isinstance(exc, CaptureTimelineError):
                raise
            raise CaptureTimelineError(
                f"读取暂存失败({target.name}): {exc}") from exc
        return timelines

    @staticmethod
    def _verify(role: str, values: array, item: Dict, result) -> None:
        camera = result.cameras[role]
        expected = camera.count
        first = values[0] if values else None
        last = values[-1] if values else None
        problems = []
        if len(values) != int(item.get("count", -1)) or len(values) != expected:
            problems.append(f"帧数{len(values)}，分析记录{expected}")
        if item.get("first") != first or item.get("last") != last:
            problems.append("首尾与暂存头不一致")
        if camera.retained_first is not None and first != camera.retained_first:
            problems.append("首帧与分析记录不一致")
        if camera.retained_last is not None and last != camera.retained_last:
            problems.append("尾帧与分析记录不一致")
        if problems:
            raise CaptureTimelineError(
                f"暂存校验失败({result.name}/{role}): {'；'.join(problems)}")

    def discard(self, index: int) -> None:
        try:
            self.path_for(index).unlink()
        except OSError:
            pass

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> "CaptureTimelineSpool":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def reload_camera_timelines(result, *, checkpoint=None) -> Dict[str, array]:
    """方案 A 备选：按分析阶段记录的来源与读取方式重读本段相机时间轴.

    只读取结果声明的同一批源文件，按分析顺序拼接并采用同一单位归一化；
    重读必须与释放前固化的帧数和首尾时间戳一致，否则抛出异常由调用方跳过。
    """
    read_options = {"checkpoint": checkpoint} if checkpoint else {}
    if not result.capture_sources:
        raise CaptureTimelineError("缺少相机来源记录，无法重读")
    timelines: Dict[str, array] = {}
    for role, entries in result.capture_sources.items():
        values: List[int] = []
        for entry in entries:
            kind = entry.get("kind")
            path = Path(str(entry.get("path", "")))
            if kind == "csv":
                timestamps, _rows, error = read_csv_timestamps(
                    path, drop_negative_col=PRESENTATION_COL, **read_options)
            elif kind == "frames_csv":
                timestamps, _rows, error = _read_frames_csv(path, **read_options)
            elif kind == "jd_pts":
                from ego_checker.data.jd import read_camera_pts
                timestamps, _rows, error = read_camera_pts(path)
            elif kind == "depth_mcap":
                from ego_checker.data.mcap import extract_depth_timestamps
                timestamps, _rows, error = extract_depth_timestamps(path, **read_options)
            elif kind == "mcap_sensor":
                from ego_checker.data.mcap import extract_mcap_sensor_timestamps
                cameras, _imu, _grip = extract_mcap_sensor_timestamps(
                    path, isolate_camera_errors=True, **read_options)
                raw_role = str(entry.get("role", ""))
                timestamps = list(cameras.get(raw_role) or [])
                error = "" if timestamps else f"MCAP 未提取到 {raw_role} 相机时间戳"
            else:
                raise CaptureTimelineError(f"未知相机来源方式({role}): {kind}")
            if error:
                raise CaptureTimelineError(
                    f"重读相机失败({role}:{path.name}): {error}")
            values.extend(timestamps)
        values = list(normalize_ts(values))
        camera = result.cameras.get(role)
        if camera is None:
            raise CaptureTimelineError(f"分析结果缺少相机角色({role})")
        if len(values) != camera.count:
            raise CaptureTimelineError(
                f"源文件重读与分析记录不一致({role}): "
                f"重读{len(values)}帧，分析记录{camera.count}帧")
        if values and camera.retained_first is not None and values[0] != camera.retained_first:
            raise CaptureTimelineError(f"源文件重读首帧与分析记录不一致({role})")
        if values and camera.retained_last is not None and values[-1] != camera.retained_last:
            raise CaptureTimelineError(f"源文件重读尾帧与分析记录不一致({role})")
        timelines[role] = array(_TYPECODE, values)
    missing = set(result.cameras) - set(timelines)
    if missing:
        raise CaptureTimelineError(
            "缺少相机来源记录：" + "、".join(sorted(missing)))
    if not timelines:
        raise CaptureTimelineError("缺少可回读的相机时间轴")
    return timelines