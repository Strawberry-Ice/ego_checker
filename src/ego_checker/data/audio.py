"""data.audio 的实现。"""
from contextlib import contextmanager
import csv
import collections
import hashlib
import json
import struct
from decimal import Decimal, InvalidOperation
from pathlib import Path
from ego_checker.domain.audio import AudioEvidence, CorruptAudio
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.data.crypto import open_source, resolve_source


def wav_for_csv(path: Path) -> Path:
    """Use the recorder's exact *_pts.csv and *.wav pairing."""
    return path.with_name(path.name[:-8] + ".wav")


def sha256_file(path, *, checkpoint=None):
    digest = hashlib.sha256()
    with open_source(Path(path)) as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if checkpoint:
                checkpoint()
            digest.update(block)
    return digest.hexdigest()


def _exact(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise CorruptAudio("音频结构截断")
    return data


def wav_info(path, *, details=None):
    """Validate RIFF/RF64 chunk extents; do not load an hours-long WAV into RAM."""
    path = resolve_source(Path(path))
    with Path(path).open("rb") as f:
        extent = f.seek(0, 2)
        f.seek(0)
        kind, declared, wave = struct.unpack("<4sI4s", _exact(f, 12))
        if kind not in (b"RIFF", b"RF64") or wave != b"WAVE":
            raise CorruptAudio("不是 RIFF/RF64 WAVE")
        end = declared + 8 if kind == b"RIFF" else extent
        if end != extent:
            raise CorruptAudio("WAV 声明大小与实际文件长度不符")
        fmt = None
        pcm_bytes = None
        rf_data = None
        rf_samples = None
        while f.tell() < end:
            tag, size = struct.unpack("<4sI", _exact(f, 8))
            start = f.tell()
            if tag == b"ds64" and kind == b"RF64":
                if size < 28 or rf_data is not None:
                    raise CorruptAudio("无效 RF64 ds64")
                total, rf_data, rf_samples, table_size = struct.unpack("<QQQI", _exact(f, 28))
                if total + 8 != extent or size < 28 + 12 * table_size:
                    raise CorruptAudio("RF64 长度不符")
            if size == 0xFFFFFFFF:
                if tag != b"data" or rf_data is None:
                    raise CorruptAudio("不支持或缺少 RF64 扩展长度")
                size = rf_data
            if start + size + (size & 1) > end:
                raise CorruptAudio("WAV chunk 超出实际文件边界")
            if tag == b"fmt ":
                if size < 16 or fmt is not None:
                    raise CorruptAudio("无效或重复 WAV fmt")
                codec, channels, rate, byte_rate, align, bits = struct.unpack("<HHIIHH", _exact(f, 16))
                if codec not in (1, 3):
                    raise NotImplementedError("暂不支持此 WAV 编码")
                if (not channels or not rate or bits not in (8, 16, 24, 32, 64)
                        or (codec == 3 and bits not in (32, 64))
                        or align != channels * bits // 8 or byte_rate != rate * align):
                    raise CorruptAudio("WAV 采样格式不合法")
                fmt = rate, channels, bits
            elif tag == b"data":
                if pcm_bytes is not None:
                    raise NotImplementedError("多 data chunk 尚未支持")
                pcm_bytes = size
                data_offset = start
            f.seek(start + size + (size & 1))
        if fmt is None or pcm_bytes is None or (kind == b"RF64" and rf_data is None):
            raise CorruptAudio("WAV 必要 chunk 缺失")
        align = fmt[1] * fmt[2] // 8
        if not pcm_bytes or pcm_bytes % align or (rf_samples is not None and rf_samples != pcm_bytes // align):
            raise CorruptAudio("WAV PCM 长度/采样帧数无效")
        if details is not None:
            details.update(codec=codec, data_offset=data_offset, data_bytes=pcm_bytes,
                           rate=fmt[0], channels=fmt[1], bits=fmt[2])
        return (*fmt, pcm_bytes)


def scan_wav_waveform(path, details, *, checkpoint=None):
    from ego_checker.analysis.waveform import PcmWaveform
    path = resolve_source(Path(path))
    analyzer = PcmWaveform(details['rate'], details['channels'], details['bits'],
                           details['codec'], checkpoint=checkpoint)
    with Path(path).open('rb') as stream:
        stream.seek(details['data_offset'])
        remaining = details['data_bytes']
        while remaining:
            if checkpoint:
                checkpoint()
            block = _exact(stream, min(remaining, analyzer.block_bytes))
            analyzer.feed(block)
            remaining -= len(block)
    return analyzer.finish(data_offset=details['data_offset'])


def metadata_for(source):
    """Read unambiguous local metadata, including MCAP-embedded JSON."""
    source = Path(source)
    for directory in (source.parent, source.parent.parent):
        files = sorted(directory.glob("meta_*.json"))
        matched = [p for p in files if source.name.startswith(p.stem[len("meta_"):] + "_")]
        # A lone foreign metadata file is not proof of this stream's settings.
        # In particular, it must not turn missing audio into "disabled".
        if len(matched) > 1:
            raise ValueError("设备元数据不唯一")
        if matched:
            with matched[0].open(encoding="utf-8-sig") as f:
                return json.load(f)
    if source.suffix.lower() == ".mcap":
        from ego_checker.data.mcap_metadata import read_mcap_metadata
        return read_mcap_metadata(source)[0]
    return {}


def _varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise CorruptAudio("protobuf varint 截断")
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise CorruptAudio("protobuf varint 溢出")
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
    raise CorruptAudio("protobuf varint 溢出")


def _fields(data):
    pos, fields = 0, {}
    while pos < len(data):
        tag, pos = _varint(data, pos)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise CorruptAudio("protobuf field 0")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire in (1, 2, 5):
            length = 8 if wire == 1 else 4
            if wire == 2:
                length, pos = _varint(data, pos)
            if pos + length > len(data):
                raise CorruptAudio("protobuf field 截断")
            raw = data[pos:pos + length]
            pos += length
            if wire == 1:
                value = struct.unpack("<Q", raw)[0]
            elif wire == 5:
                value = struct.unpack("<I", raw)[0]
            else:
                value = raw
        else:
            raise CorruptAudio("不支持的 protobuf wire type")
        if number in fields:
            raise CorruptAudio("音频 protobuf 字段重复")
        fields[number] = value
    return fields


class McapAudioStreams(dict):
    """RawAudio packets collected during the shared MCAP streaming pass."""

    def __init__(self, path, *, checkpoint=None):
        super().__init__()
        self.path = Path(path)
        self.error = None
        self.errors = {}
        self.message_counts = collections.Counter()
        self.waveforms = {}
        self.checkpoint = checkpoint

    def consume(self, schema, channel, message):
        if not (schema and schema.name == "foxglove.RawAudio") \
                and "audio" not in channel.topic.lower():
            return
        key = channel.id
        self.message_counts[key] += 1
        if key in self.errors:
            return
        try:
            evidence = self.setdefault(
                key, AudioEvidence(
                    f"{self.path}#{channel.topic}[{key}]"))
            if (not schema or schema.name != "foxglove.RawAudio"
                    or channel.message_encoding != "protobuf"):
                raise CorruptAudio("未支持的音频 schema/编码")
            values = _fields(message.data)
            if not isinstance(values.get(1), bytes) or not isinstance(values.get(2), bytes):
                raise CorruptAudio("RawAudio 时间/载荷缺失")
            timestamp = _fields(values[1])
            seconds, nanos = timestamp.get(1, 0), timestamp.get(2, 0)
            if (not isinstance(seconds, int) or not isinstance(nanos, int)
                    or not 0 <= nanos < 10**9):
                raise CorruptAudio("RawAudio 时间非法")
            if values.get(3) != b"pcm-s16":
                raise CorruptAudio("未支持的 RawAudio PCM 格式")
            profile = (values.get(4), values.get(5), 16)
            if not all(isinstance(value, int) and value > 0 for value in profile):
                raise CorruptAudio("RawAudio 采样参数缺失")
            if evidence.rate and profile != (
                    evidence.rate, evidence.channels, evidence.bits):
                raise CorruptAudio("同一音频通道内采样格式改变")
            if not values[2] or len(values[2]) % (profile[1] * 2):
                raise CorruptAudio("RawAudio PCM 载荷为空或采样帧字节不完整")
            evidence.rate, evidence.channels, evidence.bits = profile
            evidence.timestamps.append(seconds * 1_000_000 + nanos // 1000)
            evidence.sizes.append(len(values[2]))
            evidence.data_bytes += len(values[2])
            evidence.source_rows.append(self.message_counts[key])
            from ego_checker.analysis.waveform import PcmWaveform
            if key not in self.waveforms:
                self.waveforms[key] = PcmWaveform(*profile, checkpoint=self.checkpoint)
            self.waveforms[key].feed(values[2], source_record=self.message_counts[key])
        except AnalysisStopped:
            raise
        except Exception as exc:  # Preserve sensor extraction; audio reports its own failure.
            reason = (f"数据读取异常：{self.path} topic={channel.topic} channel={key} "
                      f"消息序号={self.message_counts[key]}: {type(exc).__name__}: {exc}")
            self.errors[key] = reason
            if self.error is None:
                self.error = exc
            # Reject this whole stream's analytical input, not just the bad packet.
            # The acquisition file remains the source of all original records.
            self[key] = AudioEvidence(
                f"{self.path}#{channel.topic}[{key}]", status="FAIL", integrity="FAIL",
                reason=reason)
            self.waveforms.pop(key, None)



def read_csv_packets(path, e, *, checkpoint=None):
    path = resolve_source(Path(path))
    with path.open(encoding="utf-8-sig", newline="") as f:
        first = f.readline()
        delimiters = [d for d in (",", ";", "\t")
                      if "timestamp_us" in [value.strip().lower()
                                            for value in first.split(d)]]
        # Strip end-of-line only, not arbitrary numeric data.
        if not delimiters:
            delimiters = [d for d in (",", ";", "\t") if "timestamp_us" in first.strip().split(d)]
        delimiter = delimiters[0] if delimiters else ","
        f.seek(0)
        reader = csv.reader(f, delimiter=delimiter)
        try:
            raw_fields = next(reader)
        except StopIteration as exc:
            raise CorruptAudio("音频 CSV 为空") from exc
        fields = [field.strip().lstrip("\ufeff").lower() for field in raw_fields]
        if fields.count("timestamp_us") != 1:
            raise NotImplementedError("缺少明确的 timestamp_us 设备时间列；不回退到 PC 时钟")
        if any(not field for field in fields):
            raise CorruptAudio("音频 CSV 表头包含空字段")
        if len(set(fields)) != len(fields):
            raise CorruptAudio("音频 CSV 表头重复")
        e.csv_fields = list(fields)
        has_size = "size_bytes" in fields
        has_kind = "kind" in fields
        optional = ("system_timestamp_us", "pcm_start_sample")
        if "pcm_start_sample" in fields and not has_size:
            raise CorruptAudio("pcm_start_sample 缺少配套 size_bytes")

        def exact_integer(row, field, *, required=True):
            raw = row[field].strip()
            if not raw and not required:
                return None
            unsigned = raw[1:] if raw[:1] in ('+', '-') else raw
            if unsigned and unsigned.isascii() and unsigned.isdecimal():
                # Very long integers still use Decimal's existing conversion
                # and error behavior rather than Python's string digit limit.
                if len(unsigned) < 640:
                    return int(raw)
            try:
                number = Decimal(raw)
            except (InvalidOperation, ValueError) as exc:
                raise CorruptAudio(f"音频 CSV 数值无效：{field}={raw!r}") from exc
            if not number.is_finite() or number != number.to_integral_value():
                raise CorruptAudio(
                    f"音频 CSV 数值必须精确表示整数：{field}={raw!r}")
            return int(number)

        last_record_line = None
        for values in reader:
            if checkpoint and reader.line_num % 4096 == 0:
                checkpoint()
            if not values or all(not value.strip() for value in values):
                continue
            if len(values) != len(fields):
                raise CorruptAudio("音频 CSV 列数不符")
            row = dict(zip(fields, values))
            kind = row.get("kind", "data").strip().lower() if has_kind else "data"
            record = {
                "physical_line": reader.line_num,
                "kind": kind,
                "raw_values": tuple(values),
                "included_in_pcm": kind == "data",
                "exclusion_reason": "part_end 为零载荷分段标记" if kind == "part_end" else "",
            }
            e.csv_records.append(record)
            if kind not in ("data", "part_end"):
                record["included_in_pcm"] = False
                record["exclusion_reason"] = "不支持的 kind"
                raise CorruptAudio(f"音频 CSV kind 无效：{kind or '<空>'}")
            t = exact_integer(row, "timestamp_us")
            size = exact_integer(row, "size_bytes") if has_size else None
            if t < 0 or (kind == "data" and size is not None and size <= 0):
                raise CorruptAudio("音频 CSV 时间或载荷长度无效")
            if kind == "part_end" and (size is None or size != 0):
                raise CorruptAudio(
                    f"音频 CSV part_end 必须为零载荷：物理行{reader.line_num}")
            parsed_optional = {}
            for field in optional:
                if field not in fields:
                    continue
                try:
                    value = exact_integer(row, field, required=kind == "data")
                except CorruptAudio as exc:
                    raise CorruptAudio(
                        f"音频 CSV 可选证据列 {field} 必须精确表示完整整数") from exc
                if value is not None and value < 0:
                    raise CorruptAudio(f"音频 CSV 可选证据列 {field} 不能为负数")
                parsed_optional[field] = value
            if kind == "part_end":
                e.marker_rows.append({
                    "physical_line": reader.line_num,
                    "kind": kind,
                    "timestamp_us": t,
                    "size_bytes": size,
                    "pcm_start_sample": parsed_optional.get("pcm_start_sample"),
                })
                continue
            e.timestamps.append(t)
            e.source_rows.append(reader.line_num)
            last_record_line = reader.line_num
            if size is not None:
                e.sizes.append(size)
            for field, value in parsed_optional.items():
                target = {
                    "system_timestamp_us": e.system_timestamps,
                    "pcm_start_sample": e.pcm_start_samples,
                }[field]
                target.append(value)
        # No terminal newline alone is legal. Diagnose only a shortened decimal
        # prefix of the preceding timestamp, at the physical end of the file.
        # A numeric clock reset cannot be distinguished with certainty: say so.
        if len(e.timestamps) >= 2 and last_record_line == reader.line_num:
            previous, last = map(str, e.timestamps[-2:])
            if len(last) + 3 <= len(previous) and previous.startswith(last):
                with path.open('rb') as raw:
                    raw.seek(-1, 2)
                    unterminated = raw.read(1) not in (b'\r', b'\n')
                if unterminated:
                    e.timestamp_error = (
                        f'音频末尾不完整时间戳（疑似截断）：{path} 第{reader.line_num}行'
                        f'值为{last}，前一条为{previous}，末行无换行；无法仅凭CSV排除时钟复位')
    return has_size


@contextmanager
def open_mcap_messages(path, *, checkpoint=None):
    from ego_checker.data.mcap import (
        iter_mcap_messages_file_order, _check_mcap_envelope,
        _mcap_summary_contract, _validate_mcap_message_counts,
    )
    path = Path(path)
    _check_mcap_envelope(path)
    _, _, expected_counts, expected_total = _mcap_summary_contract(path)
    with open_source(path) as stream:
        def validated_messages():
            observed = collections.Counter()
            for schema, channel, message in iter_mcap_messages_file_order(
                    stream, validate_crcs=True, checkpoint=checkpoint):
                observed[channel.id] += 1
                yield schema, channel, message
            _validate_mcap_message_counts(expected_counts, expected_total, observed)
        yield validated_messages()
