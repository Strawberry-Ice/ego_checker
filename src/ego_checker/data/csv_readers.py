"""data.csv_readers 的实现。"""
import csv
import re
import time
import math
from array import array
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from ego_checker.domain.constants import FRAMES_REASON_COL, FRAMES_SUFFIX, FRAMES_TS_COL, TS_COLUMN_NAMES
from ego_checker.data.crypto import resolve_source


_SNIFF_DELIMS = [",", ";", "\t"]          # 支持的分隔符


_SNIFF_MAX_ROWS = 50                       # 嗅探时最多读取的数据行数


_SNIFF_MIN_PARSE_RATE = 0.9                # 列可解析率下限


_SNIFF_MIN_NONDEC = 0.9                    # 列单调(非递减)占比下限


_SNIFF_CACHE: Dict[tuple, "CsvSpec"] = {}  # {(路径, mtime_ns, size): CsvSpec}


_UNIT_RE = re.compile(r"[^a-z0-9µ]*(ns|us|µs|ms|s)\b", re.IGNORECASE)


_MAG_US_NS = 100_000_000_000.0             # 中位值 ≥ 此值判为 ns


_MAG_MS_US = 100_000_000.0                 # 中位值 ≥ 此值判为 ms


_MAG_S_MS = 1_000_000_000.0                # 中位值 ≥ 此值判为 s


def _ts_column_index(header: List[str]) -> int:
    for name in TS_COLUMN_NAMES:
        try:
            return header.index(name)
        except ValueError:
            continue
    # 无表头匹配时, 取第一个看起来像时间的数值列? 默认取第 0 列 (或第 1 列)
    return 0


@dataclass
class CsvSpec:
    """一个 CSV 文件的嗅探结果 (如何解析它 / 为何不可用)."""
    ok: bool = False
    reason: str = ""
    col: int = 0
    delim: str = ","
    scale: float = 1.0
    has_header: bool = True
    is_frames: bool = False


def _parse_num(s: str) -> Optional[float]:
    s = s.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def get_csv_spec(path: Path) -> CsvSpec:
    """取文件的嗅探结果 (按 路径+mtime+大小 缓存, 文件变更后自动重嗅探)."""
    p = resolve_source(Path(path))
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return CsvSpec(reason="无法访问文件")
    spec = _SNIFF_CACHE.get(key)
    if spec is None:
        if len(_SNIFF_CACHE) > 4096:
            _SNIFF_CACHE.clear()
        spec = sniff_csv(p)
        _SNIFF_CACHE[key] = spec
    return spec


def sniff_csv(path: Path, max_bytes: int = 4096) -> CsvSpec:
    """嗅探 CSV 是否为可解析的时间戳数据文件, 返回 CsvSpec.

    判为非时间戳数据的典型文件: 标定/参数导出 (列值非单调)、日志、
    空文件、二进制伪装文件、全文本 CSV。
    表头明确含时间戳列名但无数据行的文件仍判 ok (合法格式空数据,
    保留原"相机无数据"报错语义, 避免掩盖真实采集失败)。
    """
    path = resolve_source(Path(path))
    spec = CsvSpec()
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes)
    except OSError as e:
        spec.reason = f"读取失败: {e}"
        return spec
    if not raw:
        spec.reason = "空文件"
        return spec
    if b"\x00" in raw[:4096]:
        spec.reason = "二进制文件, 非 CSV 文本"
        return spec
    text = raw.decode("utf-8-sig", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        spec.reason = "无有效内容"
        return spec

    # frames CSV (Ego/iPhone): 必须有 device_timestamp_us 列
    if str(path).lower().endswith(FRAMES_SUFFIX):
        header = [h.strip() for h in lines[0].split(",")]
        if ("device_timestamp_us" in header) or (len(header) > FRAMES_TS_COL):
            spec.ok = True
            spec.is_frames = True
            return spec
        spec.reason = "frames CSV 缺少 device_timestamp_us 列"
        return spec

    # 探测分隔符: 各分隔符切分后列数应稳定 (最多/最少列数差 <= 1 且 >= 2 列)
    best_fields = 1
    for d in _SNIFF_DELIMS:
        counts = [len(ln.split(d)) for ln in lines[:10]]
        if min(counts) < 2:
            continue
        if max(counts) - min(counts) <= 1 and counts[0] > best_fields:
            best_fields = counts[0]
            spec.delim = d

    rows = [ln.split(spec.delim) for ln in lines[:_SNIFF_MAX_ROWS + 1]]
    ncols = max((len(r) for r in rows), default=1)

    # 表头判定: 首行存在非数值单元格
    spec.has_header = any(
        (_parse_num(c) is None) and c.strip() for c in rows[0])
    data_rows = rows[1:] if spec.has_header else rows

    def _col_stats(ci: int) -> Optional[Dict]:
        vals: List[float] = []
        frac = 0
        tried = 0
        for r in data_rows[:_SNIFF_MAX_ROWS]:
            if ci >= len(r):
                continue
            tried += 1
            v = _parse_num(r[ci])
            if v is None:
                continue
            vals.append(v)
            if v != int(v):
                frac += 1
        if tried == 0:
            return None
        n = len(vals)
        if n >= 2:
            nondec = sum(1 for i in range(1, n) if vals[i] >= vals[i - 1]) / (n - 1)
            steps = [vals[i] - vals[i - 1] for i in range(1, min(n, 51))]
            step_med = sorted(steps)[len(steps) // 2]
        else:
            nondec, step_med = 0.0, 0.0
        med = sorted(vals)[n // 2] if n else 0.0
        return {
            "rate": len(vals) / tried,
            "nondec": nondec,
            "med": med,
            "n": n,
            "frac_rate": n / max(1, len(vals)),
            "seq": step_med == 1 and bool(vals) and vals[0] <= 1,
        }

    # 候选列: 表头名匹配优先, 否则所有列
    cand: List[Tuple[int, int]] = []
    if header := ([h.strip() for h in rows[0]] if spec.has_header else []):
        hn = [re.sub(r"[^a-z0-9µ]", "", h.lower()) for h in header]
        for name in TS_COLUMN_NAMES:
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if key in hn:
                cand.append((0, hn.index(key)))
        for i, h in enumerate(hn):
            if "timestamp" in h:
                cand.append((1, i))
            elif "pts" in h:
                cand.append((2, i))
            elif "time" in h and not any(
                    k in h for k in ("exposure", "interval", "duration", "timeout", "elapsed")):
                cand.append((3, i))
    name_matched = bool(cand)
    if not cand:
        cand = [(9, ci) for ci in range(ncols)]

    # 选最佳列: 解析率高 + 单调 + 非序号列
    best = None
    best_stats = None
    for _prio, ci in sorted(cand):
        st = _col_stats(ci)
        if st is None:
            if name_matched:
                best, best_stats = ci, None
                break
            continue
        if st["n"] < 2:
            if name_matched and st["rate"] >= _SNIFF_MIN_PARSE_RATE:
                best, best_stats = ci, st
                break
            continue
        if st["rate"] < _SNIFF_MIN_PARSE_RATE or st["nondec"] < _SNIFF_MIN_NONDEC or st["seq"]:
            continue
        best, best_stats = ci, st
        break
    if best is None:
        spec.reason = "未找到单调递增的时间戳列 (非时间戳数据文件)"
        return spec
    spec.ok = True
    spec.col = best

    # 单位倍率: 表头单位 -> 否则按中位量级推断
    scale = None
    if spec.has_header:
        m = _UNIT_RE.search(header[best].strip())
        if m:
            scale = {"ns": 0.001, "us": 1.0, "µs": 1.0, "ms": 1000.0}[m.group(1).lower()]
        elif re.search(r"(?:^|[_\\W])s(ec|econds)?$", header[best].strip(), re.IGNORECASE):
            scale = 1000000.0
    if scale is None and best_stats and best_stats["n"] >= 2:
        med = best_stats["med"]
        if med >= _MAG_US_NS:
            scale = 0.001
        elif med >= _MAG_MS_US:
            scale = 1.0
        elif med >= _MAG_S_MS:
            scale = 1000.0
        elif best_stats["frac_rate"] >= 0.9 and 0 < med < 100_000_000_000.0:
            scale = 1000000.0
        else:
            scale = 1.0
    spec.scale = scale if scale is not None else 1.0
    return spec


def read_csv_timestamps(path: Path, spec: Optional[CsvSpec] = None,
                        drop_negative_col: Optional[str] = None, *, checkpoint=None) -> Tuple[List[int], List[int], str]:
    failures = []
    for attempt in range(1, 4):
        if checkpoint:
            checkpoint()
        timestamps, rows, error = _read_csv_timestamps_once(path, spec, drop_negative_col,
                                                          checkpoint=checkpoint)
        if not error:
            return timestamps, rows, ''
        failures.append(f'第{attempt}次：{error}')
        if attempt < 3:
            time.sleep(.05)
    return [], [], 'CSV读取失败（已尝试3次）：' + '；'.join(failures)


def _read_csv_timestamps_once(path: Path, spec: Optional[CsvSpec] = None,
                              drop_negative_col: Optional[str] = None, *, checkpoint=None):
    """读取 CSV, 返回 (timestamps_us, data_rows, error).

    data_rows 为 0 基数据行下标, 对应的 CSV 物理行号 = data_row + 2 (首行为表头;
    无表头文件显示行号会偏 1, 仅影响展示不影响计算)。
    解析方式 (分隔符 / 时间戳列 / 单位倍率) 由 sniff_csv 嗅探决定, 兼容:
    逗号/分号/制表符分隔、任意列名与列位、s/ms/µs/ns 单位 (统一归一 µs)。
    drop_negative_col: 若表头存在该列名, 则其值 < 0 的数据行直接剔除 (如 presentation_time_us)。
    手动按分隔符切分 + int 快路径解析, 比 csv.reader 快约 3.5x (IMU 大文件收益明显).
    """
    if spec is None:
        spec = get_csv_spec(Path(path))
    if not spec.ok:
        return [], [], spec.reason or "非时间戳数据文件"
    col = spec.col
    delim = spec.delim
    scale = spec.scale
    has_header = spec.has_header
    # 读取走解密副本；来源仍记录原始路径，报告可回溯到采集文件。
    source_path = Path(path)
    read_path = resolve_source(source_path)
    ts = SensorSequence(source=source_path)
    rows: List[int] = []
    try:
        before = read_path.stat()
        audit_error = '' if has_header else '无表头，无法确认边界物理行契约'
        with open(read_path, "r", encoding="utf-8-sig", errors="replace") as f:
            header = f.readline()
            if not header:
                return [], [], "CSV 无表头"
            # 需要剔除负值行的列索引 (表头匹配 drop_negative_col)
            drop_col = -1
            hdr = [h.strip() for h in header.split(delim)]
            if len(hdr) != len(set(hdr)):
                audit_error = '表头列名重复'
            if drop_negative_col:
                hdr = [h.strip() for h in header.split(delim)]
                try:
                    drop_col = hdr.index(drop_negative_col)
                except ValueError:
                    drop_col = -1
            r_i = -1 if has_header else 0
            for line in f:
                if checkpoint and (r_i + 1) % 4096 == 0:
                    checkpoint()
                parts = None
                if not audit_error and (line.count(delim) + 1 != len(hdr)
                                        or '"' in line or '\ufffd' in line):
                    audit_error = f'CSV第{r_i + 3}物理行结构无法完整确认'
                if col == 0:
                    val = line.split(delim, 1)[0]
                else:
                    parts = line.split(delim)
                    if col >= len(parts):
                        r_i += 1
                        continue
                    val = parts[col]
                r_i += 1
                # 剔除指定列值 < 0 的行 (如 presentation_time_us = -1 的无效帧)
                if drop_col >= 0:
                    if parts is None:
                        parts = line.split(delim)
                    if drop_col < len(parts):
                        dv = parts[drop_col].strip()
                        if dv:
                            try:
                                if float(dv) < 0:
                                    continue
                            except ValueError:
                                pass
                val = val.strip()
                if not val:
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳为空'
                    continue
                try:
                    t = int(val)
                    if scale != 1.0:
                        t = int(t * scale)
                except ValueError:
                    try:
                        t = int(float(val) * scale)
                    except (ValueError, OverflowError):
                        audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳无效'
                        continue
                if t < 0:
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳为负'
                    continue
                ts.append(t)
                rows.append(r_i)
        _record_read_audit(ts, path, before, audit_error)
    except OSError as e:
        return [], [], f"读取失败: {e}"
    ts.source_rows = rows
    return ts, rows, ""


IMU_READ_ATTEMPTS = 3
IMU_READ_RETRY_DELAY_S = 0.05


class SensorSequence(list):
    """Raw records with explicit file/type and zero-based physical data rows."""
    def __init__(self, values=(), *, source='', sensor_type='', source_rows=()):
        super().__init__(values)
        self.source = str(source)
        self.sensor_type = sensor_type
        self.source_rows = list(source_rows)
        self.source_sequences = []


def _record_read_audit(timestamps, path, before, error=''):
    after = Path(path).stat()
    signature = (before.st_size, before.st_mtime_ns)
    if signature != (after.st_size, after.st_mtime_ns):
        error = '文件在读取期间发生变化'
    timestamps.read_audit = {'signature': signature, 'error': error}


def imu_source_sequences(timestamps):
    """Return read-only analysis references; copy only when units change."""
    sources = getattr(timestamps, 'source_sequences', None) or [timestamps]
    result = []
    for source in sources:
        if not source:
            continue
        normalized = normalize_ts(source)
        if normalized is source and isinstance(source, SensorSequence):
            result.append(source)
        else:
            result.append(SensorSequence(normalized,
                source=getattr(source, 'source', ''),
                sensor_type=getattr(source, 'sensor_type', ''),
                source_rows=getattr(source, 'source_rows', ())))
    return result


@dataclass(init=False)
class SourceRowIndex:
    """Compact lookup retaining every timestamp/physical-row pair, including duplicates.

    Stable lookup order is independent of the original record sequence. Equal
    timestamps resolve to the first source record, as in the previous row lookup.
    No records are removed and this index is never used as the matching pool.
    """
    timestamps: Sequence[int]
    rows: Sequence[int]

    def __init__(self, timestamps, rows):
        timestamps = normalize_ts(timestamps)
        count = min(len(timestamps), len(rows))
        order = range(count)
        if any(timestamps[i] < timestamps[i - 1] for i in range(1, count)):
            order = sorted(order, key=timestamps.__getitem__)
        def compact(values):
            try:
                return array('q', values())
            except OverflowError:
                # Preserve Python's integer range for unusual input values.
                return tuple(values())
        self.timestamps = compact(lambda: (timestamps[i] for i in order))
        self.rows = compact(lambda: (rows[i] for i in order))

    def get(self, timestamp, default=None):
        index = bisect_left(self.timestamps, timestamp)
        if index < len(self.timestamps) and self.timestamps[index] == timestamp:
            return self.rows[index]
        return default


def read_imu_timestamps(path: Path, *, checkpoint: Optional[Callable[[], None]] = None
                        ) -> Tuple[List[int], List[int], str]:
    """Retry whole-file reads; a failed attempt must never publish a prefix."""
    failures = []
    for attempt in range(1, IMU_READ_ATTEMPTS + 1):
        if checkpoint:
            checkpoint()
        timestamps, rows, error = _read_imu_timestamps_once(path, checkpoint=checkpoint)
        if not error and timestamps:
            return timestamps, rows, ""
        failures.append(f"第{attempt}次：{error or 'IMU CSV 无有效数据'}")
        if attempt < IMU_READ_ATTEMPTS:
            time.sleep(IMU_READ_RETRY_DELAY_S)
    return [], [], f"IMU读取失败（已尝试{IMU_READ_ATTEMPTS}次）：" + "；".join(failures)


def _read_imu_timestamps_once(path: Path, *, checkpoint=None) -> Tuple[List[int], List[int], str]:
    """Use the device column and preserve every original record and row."""
    source_path = Path(path)
    read_path = resolve_source(source_path)
    ts, rows = SensorSequence(source=source_path), []
    by_type = {}
    line_number = 1
    try:
        before = read_path.stat()
        audit_error = ''
        with read_path.open(encoding="utf-8-sig", newline="") as stream:
            header = stream.readline().strip()
            if (Path(path).name.endswith("_imu.csv") and len(header.split(",")) == 7
                    and re.fullmatch(r"[0-9]+\.[0-9]{6}", header.split(",")[0])):
                from .jd import seconds_us
                stream.seek(0)
                for row, values in enumerate(csv.reader(stream, strict=True)):
                    if checkpoint and row and row % 4096 == 0:
                        checkpoint()
                    line_number = row + 1
                    if len(values) != 7 or any(not math.isfinite(float(v)) for v in values[1:]):
                        raise ValueError("JD IMU必须为七列有限数值")
                    value = seconds_us(values[0])
                    if ts and value < ts[-1]:
                        ts.order_valid = False
                    ts.append(value)
                    rows.append(row)
                ts.source_rows = rows
                ts.source_sequences = []
                return ts, rows, "" if ts else "JD IMU CSV无有效数据"
            choices = [d for d in (",", ";", "\t") if "timestamp_us" in header.split(d)]
            if not choices:
                return _read_csv_timestamps_once(path, checkpoint=checkpoint)
            delimiter = choices[0]
            names = header.split(delimiter)
            if len(names) != len(set(names)):
                audit_error = 'IMU表头列名重复'
            if names.count("timestamp_us") != 1:
                return [], [], "IMU timestamp_us 列重复"
            column = names.index("timestamp_us")
            type_column = names.index('type') if 'type' in names else None
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            next_line_number = 2
            for values in reader:
                if checkpoint and reader.line_num % 4096 == 0:
                    checkpoint()
                line_number = next_line_number
                next_line_number = reader.line_num + 2
                row = line_number - 2
                if not values:
                    continue
                if len(values) != len(names):
                    reason = '列数据不完整' if len(values) < len(names) else '列数超出表头'
                    return [], [], (f"IMU CSV 第{line_number}行{reason}"
                                    f"（应有{len(names)}列，实际{len(values)}列）")
                value = int(values[column])
                if value < 0:
                    return [], [], f"IMU CSV 第{line_number}行时间戳为负"
                ts.append(value)
                rows.append(row)
                sensor_type = values[type_column].strip() if type_column is not None else ''
                if type_column is not None and not sensor_type:
                    audit_error = audit_error or f'CSV第{line_number}物理行IMU类型为空'
                sequence = by_type.get(sensor_type)
                if sequence is None:
                    sequence = SensorSequence(source=path, sensor_type=sensor_type)
                    by_type[sensor_type] = sequence
                sequence.append(value)
                sequence.source_rows.append(row)
        _record_read_audit(ts, path, before, audit_error)
    except (OSError, ValueError, csv.Error) as exc:
        return [], [], f"IMU CSV 读取失败（最近处理行{line_number}）: {exc}"
    ts.source_rows = rows
    ts.source_sequences = list(by_type.values())
    return ts, rows, "" if ts else "IMU CSV 无有效数据"


def _read_frames_csv(path: Path, *, checkpoint=None) -> Tuple[List[int], List[int], str]:
    failures = []
    for attempt in range(1, 4):
        if checkpoint:
            checkpoint()
        timestamps, rows, error = _read_frames_csv_once(path, checkpoint=checkpoint)
        if not error:
            return timestamps, rows, ''
        failures.append(f'第{attempt}次：{error}')
        if attempt < 3:
            time.sleep(.05)
    return [], [], 'frames CSV读取失败（已尝试3次）：' + '；'.join(failures)


def _read_frames_csv_once(path: Path, *, checkpoint=None):
    """读取 Ego/iPhone 采集的 *_frames.csv, 时间戳取第 8 列 device_timestamp_us.

    若数据行 drop_reason 含 FAILED 标志 (WRITE_FAILED / WRITER_FAILED),
    视为写失败帧, 该行数据不使用, 不参与任何测试项的计算。
    返回 (timestamps, data_rows, error); data_rows 0 基, CSV 物理行号 = data_row + 2.
    """
    source_path = Path(path)
    read_path = resolve_source(source_path)
    ts = SensorSequence(source=source_path)
    rows: List[int] = []
    try:
        before = read_path.stat()
        audit_error = ''
        with open(read_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                return [], [], "CSV 无表头"
            h = [x.strip() for x in header]
            if len(h) != len(set(h)):
                audit_error = '表头列名重复'
            presentation_col = h.index('presentation_time_us') if 'presentation_time_us' in h else None
            try:
                col = h.index("device_timestamp_us")
            except ValueError:
                col = FRAMES_TS_COL      # 兜底: 第 8 列 (0 基第 7)
            try:
                reason_col = h.index(FRAMES_REASON_COL)
            except ValueError:
                reason_col = -1
            next_line = reader.line_num + 1
            for row in reader:
                r_i = next_line - 2
                next_line = reader.line_num + 1
                if checkpoint and r_i and r_i % 4096 == 0:
                    checkpoint()
                if not row or col >= len(row):
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行结构不完整'
                    continue
                if len(row) != len(h):
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行列数不符'
                if presentation_col is not None and presentation_col < len(row):
                    value = row[presentation_col].strip()
                    if value:
                        try:
                            if float(value) < 0:
                                continue
                        except ValueError:
                            audit_error = audit_error or f'CSV第{r_i + 2}物理行presentation_time_us无效'
                # 写失败行: 不参与任何计算分析
                if reason_col >= 0 and reason_col < len(row):
                    reason = row[reason_col].strip()
                    if "FAILED" in reason.upper():
                        continue
                val = row[col].strip()
                if not val:
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳为空'
                    continue
                try:
                    t = int(val) if re.fullmatch(r'[+-]?\d+', val) else int(float(val))
                except (ValueError, OverflowError):
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳无效'
                    continue
                if t < 0:
                    audit_error = audit_error or f'CSV第{r_i + 2}物理行时间戳为负'
                    continue
                ts.append(t)
                rows.append(r_i)
        _record_read_audit(ts, path, before, audit_error)
    except OSError as e:
        return [], [], f"读取失败: {e}"
    return ts, rows, ""


def normalize_ts(ts: List[int]) -> List[int]:
    """纳秒→微秒归一化 (中位数 > 10^16 则除 1000)."""
    if not ts:
        return ts
    if max(ts) <= 10_000_000_000_000_000:
        return ts
    med = sorted(ts)[len(ts) // 2]
    if med > 10_000_000_000_000_000:
        return [t // 1000 for t in ts]
    return ts
