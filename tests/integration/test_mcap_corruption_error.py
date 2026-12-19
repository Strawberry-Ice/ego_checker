"""MCAP 数据区损坏必须识别为容器损坏，并给出损坏块偏移与已读/声明计数."""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from mcap.writer import Writer, CompressionType
from ego_checker.data.mcap import extract_mcap_sensor_timestamps, mcap_read_error
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message, blob, number


BASE = 1_700_000_000_000_000


def _write_mcap(path, *, frames=6, chunk_size=1024, data_crcs=False):
    """无压缩多 chunk 夹具；默认不记录 chunk 数据 CRC（与问题文件一致）."""
    with path.open('wb') as stream:
        # 库以 enable_crcs 决定 chunk 的 uncompressed_crc；问题文件该值为 0。
        writer = Writer(stream, chunk_size=chunk_size,
                        compression=CompressionType.NONE,
                        enable_crcs=data_crcs)
        writer.start()
        schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
        camera = writer.register_channel('/camera/depth', 'protobuf', schema)
        imu_schema = writer.register_schema('sensors.Imu', 'protobuf', b'')
        accel = writer.register_channel('/imu/accel', 'protobuf', imu_schema)
        for i in range(frames):
            writer.add_message(camera, BASE + i * 16667,
                               raw_image_message(BASE + i * 16667), BASE + i * 16667)
            seconds, micros = divmod(BASE + i * 1000, 1_000_000)
            writer.add_message(accel, BASE + i * 1000,
                               blob(1, number(1, seconds) + number(2, micros * 1000)),
                               BASE + i * 1000)
        writer.finish()


def _chunk_offsets(data):
    pos = 8
    offsets = []
    while pos < len(data) - 8:
        op = data[pos]
        length = struct.unpack_from('<Q', data, pos + 1)[0]
        if op == 0x06:
            offsets.append(pos)
        pos += 9 + length
    return offsets


def _corrupt_chunk(path, chunk_index):
    """把指定 chunk 的数据区尾部填成坏块模式，保留顶层框架与 summary."""
    data = bytearray(path.read_bytes())
    offsets = _chunk_offsets(data)
    off = offsets[chunk_index]
    length = struct.unpack_from('<Q', data, off + 1)[0]
    body = off + 9
    comp_len = struct.unpack_from('<I', data, body + 28)[0]
    data_start = body + 32 + comp_len + 8
    data_end = body + length
    fill_from = data_start + (data_end - data_start) // 2
    pattern = b'\xbd\xe9'
    data[fill_from:data_end] = (pattern * ((data_end - fill_from) // 2 + 1))[:data_end - fill_from]
    path.write_bytes(data)
    return off


class McapCorruptionErrorTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'mcap_corruption_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'EGO_SN_part0001.mcap'

    def test_intact_file_reads_without_corruption_claim(self):
        _write_mcap(self.path)
        cams, imu, _grip = extract_mcap_sensor_timestamps(self.path)
        self.assertEqual(len(cams['depth']), 6)
        self.assertEqual(len(imu), 6)

    def test_uncompressed_corruption_identifies_chunk_and_counts(self):
        _write_mcap(self.path, frames=8)
        corrupted_offset = _corrupt_chunk(self.path, 1)
        with self.assertRaises(OSError) as ctx:
            extract_mcap_sensor_timestamps(self.path)
        message = str(ctx.exception)
        self.assertIn('数据区损坏', message)
        self.assertIn(f'文件偏移 {corrupted_offset}', message)
        self.assertIn('声明', message)
        self.assertIn('已读', message)

    def test_crc_recorded_corruption_identifies_chunk(self):
        _write_mcap(self.path, frames=8, data_crcs=True)
        corrupted_offset = _corrupt_chunk(self.path, 1)
        with self.assertRaises(OSError) as ctx:
            extract_mcap_sensor_timestamps(self.path)
        message = str(ctx.exception)
        self.assertIn('数据区损坏', message)
        self.assertIn(f'文件偏移 {corrupted_offset}', message)

    def test_unrelated_error_is_not_labelled_corruption(self):
        _write_mcap(self.path)
        detail = mcap_read_error(self.path, ValueError('相机身份冲突'))
        self.assertNotIn('数据区损坏', detail)
        self.assertIn('相机身份冲突', detail)

    def test_missing_file_error_is_not_labelled_corruption(self):
        detail = mcap_read_error(self.path, FileNotFoundError('不存在'))
        self.assertNotIn('数据区损坏', detail)


if __name__ == '__main__':
    unittest.main()