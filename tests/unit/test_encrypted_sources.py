"""加密源兼容：同伴文件、会话密钥解包、临时解密、读取路径解析与 SEI 路径归属。"""
import os
from pathlib import Path
import csv
import hashlib
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ego_checker.data import crypto
from ego_checker.data.discovery import discover_parts
from ego_checker.data.mcap import _check_mcap_envelope, save_mcap_stream_timestamp_csv
from ego_checker.app.analyzer import run_analysis
from ego_checker.app.parallel import AnalysisWorkerError, _worker_main
from tests.fixtures.recording_fixture import create_recording_fixture

MCAP = b"\x89MCAP0\r\n" + b"\x00" * 32 + b"\x89MCAP0\r\n"


def reference_transform(data: bytes, key: bytes, iv: bytes, chunk: int = 1 << 20) -> bytes:
    """rsa_decrypt.py 的独立参考实现（测试 oracle）。"""
    out = bytearray()
    for offset in range(0, len(data), chunk):
        piece = data[offset:offset + chunk]
        counter = iv + (offset // 16).to_bytes(8, "big")
        dec = Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()
        skip = offset % 16
        if skip:
            dec.update(b"\x00" * skip)
        out += dec.update(piece)
    return bytes(out)


def write_key_enc(path: Path, public_key, key: bytes, iv: bytes) -> None:
    wrapped = public_key.encrypt(key + iv, padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(),
        label=None))
    path.write_bytes(crypto.KEY_MAGIC + len(wrapped).to_bytes(4, "big") + wrapped)


def make_rsa_pair(directory: Path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = directory / 'recording_rsa_private.pem'
    priv.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return key, priv


def exit_after_decryption(connection, paused, stopped, diagnostic_path):
    transform = crypto.transform

    def exit_after_write(*args, **kwargs):
        transform(*args, **kwargs)
        os._exit(23)

    with patch.object(crypto, 'transform', side_effect=exit_after_write):
        _worker_main(connection, paused, stopped, diagnostic_path)


class TransformTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_matches_reference_for_aligned_and_unaligned_sizes(self):
        key, iv = bytes(range(32)), bytes(range(8, 16))
        session = crypto.SessionKey(Path('k'), key, iv, 'fp')
        for size in (1, 15, 16, 17, 4097, (1 << 20) + 3):
            with self.subTest(size=size):
                plain = hashlib.sha256(str(size).encode()).digest() * (size // 32) + b'x' * (size % 32)
                src = self.root / f'p{size}.bin'
                enc = self.root / f'c{size}.bin'
                dec = self.root / f'd{size}.bin'
                src.write_bytes(plain)
                crypto.transform(src, enc, session)
                self.assertEqual(enc.read_bytes(), reference_transform(plain, key, iv))
                crypto.transform(enc, dec, session)
                self.assertEqual(dec.read_bytes(), plain)


class SessionKeyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_unwrap_roundtrip(self):
        key, priv = make_rsa_pair(self.root)
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        key_enc = self.root / 'key.enc'
        write_key_enc(key_enc, key.public_key(), key_bytes, iv)
        session = crypto.load_session_key(key_enc, priv)
        self.assertEqual((session.key, session.iv), (key_bytes, iv))
        self.assertEqual(len(session.fingerprint), 64)

    def test_magic_and_length_rejected(self):
        key, priv = make_rsa_pair(self.root)
        bad = self.root / 'bad.enc'
        bad.write_bytes(b'NOPEKEY1\0' + (256).to_bytes(4, 'big') + b'x' * 256)
        with self.assertRaises(crypto.CryptoError):
            crypto.load_session_key(bad, priv)
        short = self.root / 'short.enc'
        short.write_bytes(crypto.KEY_MAGIC + (256).to_bytes(4, 'big') + b'x' * 10)
        with self.assertRaises(crypto.CryptoError):
            crypto.load_session_key(short, priv)

    def test_wrong_private_key_rejected(self):
        key, _priv = make_rsa_pair(self.root)
        other_dir = self.root / 'other'
        other_dir.mkdir()
        _other, other_priv = make_rsa_pair(other_dir)
        key_enc = self.root / 'key.enc'
        write_key_enc(key_enc, key.public_key(), bytes(32), bytes(8))
        with self.assertRaises(crypto.CryptoError):
            crypto.load_session_key(key_enc, other_priv)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        crypto.cleanup_cache()
        self.addCleanup(crypto.cleanup_cache)

    def test_key_file_nearest_ancestor(self):
        session = self.root / 'session'
        part = session / 'part0001'
        part.mkdir(parents=True)
        (session / 'key.enc').write_bytes(b'x')
        (self.root / 'key.enc').write_bytes(b'y')
        self.assertEqual(crypto.find_key_file(part / 'a.mcap'), session / 'key.enc')

    def test_private_key_order(self):
        root = self.root / 'dataset'
        (root / 'part0001').mkdir(parents=True)
        miss, reason = crypto.find_private_key(root)
        self.assertIsNone(miss)
        self.assertIn('私钥', reason)
        func = root / '加密功能'
        func.mkdir()
        (func / 'recording_rsa_private.pem').write_text('pem')
        found, _ = crypto.find_private_key(root)
        self.assertEqual(found, func / 'recording_rsa_private.pem')
        explicit = self.root / 'explicit.pem'
        explicit.write_text('pem')
        found, _ = crypto.find_private_key(root, str(explicit))
        self.assertEqual(found, explicit)

    def test_container_magic(self):
        mcap = self.root / 'a.mcap'
        mcap.write_bytes(MCAP)
        self.assertTrue(crypto.container_magic_ok(mcap))
        self.assertFalse(crypto.looks_encrypted(mcap))
        enc = self.root / 'b.mcap'
        enc.write_bytes(b'\x01\x02' * 20)
        self.assertTrue(crypto.looks_encrypted(enc))
        wav = self.root / 'c.wav'
        wav.write_bytes(b'RIFF' + b'\x00' * 4 + b'WAVE' + b'\x00' * 8)
        self.assertTrue(crypto.container_magic_ok(wav))
        csv = self.root / 'd.csv'
        csv.write_text('timestamp_us\n1\n', encoding='utf-8')
        self.assertTrue(crypto.container_magic_ok(csv))
        csv_bin = self.root / 'e.csv'
        csv_bin.write_bytes(bytes(range(256)))
        self.assertTrue(crypto.looks_encrypted(csv_bin))

    def test_mcap_sibling_registered_and_envelope_reads_plaintext(self):
        part_dir = self.root / 'part0001'
        part_dir.mkdir()
        primary = part_dir / 'x_part0001.mcap'
        primary.write_bytes(b'\x99' * 64)
        sibling = part_dir / 'x_part0001.mcap.dec'
        sibling.write_bytes(MCAP)
        parts = [{'name': 'part0001', 'path': part_dir, 'cameras': {}, 'imu': [],
                  'mcap': primary, 'extra': {}}]
        crypto.prepare_part_sources(parts, self.root)
        self.assertEqual(crypto.resolve_source(primary), sibling)
        self.assertIn('解密同伴文件', ' '.join(parts[0]['notices']))
        _check_mcap_envelope(primary)  # 经解析层读取同伴文件，密文主文件不再报错
        out = save_mcap_stream_timestamp_csv(primary, 'imu', [1, 2, 3])
        self.assertEqual(out.parent.resolve(), part_dir.resolve())
        self.assertEqual(out.name, 'x_part0001_imu_field1.csv')

    def test_encrypted_mcap_decrypted_and_original_untouched(self):
        dataset = self.root / 'dataset'
        part_dir = dataset / 'part0001'
        part_dir.mkdir(parents=True)
        (dataset / '加密功能').mkdir()
        rsa_key, priv = make_rsa_pair(dataset / '加密功能')
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        write_key_enc(dataset / 'key.enc', rsa_key.public_key(), key_bytes, iv)
        cipher = reference_transform(MCAP, key_bytes, iv)
        primary = part_dir / 'y_part0001.mcap'
        primary.write_bytes(cipher)
        before = primary.read_bytes()
        parts = [{'name': 'part0001', 'path': part_dir, 'cameras': {}, 'imu': [],
                  'mcap': primary, 'extra': {}}]
        crypto.prepare_part_sources(parts, dataset)
        readable = crypto.resolve_source(primary)
        self.assertNotEqual(readable, primary)
        self.assertTrue(crypto.container_magic_ok(readable))
        self.assertEqual(readable.read_bytes(), MCAP)
        self.assertEqual(primary.read_bytes(), before)
        first_mtime = readable.stat().st_mtime_ns
        crypto.prepare_part_sources(parts, dataset)
        self.assertEqual(crypto.resolve_source(primary).stat().st_mtime_ns, first_mtime)

    def test_wrong_key_is_not_registered(self):
        dataset = self.root / 'dataset'
        part_dir = dataset / 'part0001'
        part_dir.mkdir(parents=True)
        rsa_key, _priv = make_rsa_pair(dataset)
        write_key_enc(dataset / 'key.enc', rsa_key.public_key(), bytes(32), bytes(8))
        primary = part_dir / 'z_part0001.mcap'
        primary.write_bytes(reference_transform(MCAP, bytes([1] * 32), bytes(8)))
        parts = [{'name': 'part0001', 'path': part_dir, 'cameras': {}, 'imu': [],
                  'mcap': primary, 'extra': {}}]
        crypto.prepare_part_sources(parts, dataset)
        with self.assertRaises(crypto.CryptoError):
            crypto.resolve_source(primary)
        self.assertIn('解密失败', ' '.join(parts[0]['notices']))

    def test_missing_key_and_private_key_notices(self):
        part_dir = self.root / 'part0001'
        part_dir.mkdir()
        primary = part_dir / 'w_part0001.mcap'
        primary.write_bytes(b'\x77' * 64)
        parts = [{'name': 'part0001', 'path': part_dir, 'cameras': {}, 'imu': [],
                  'mcap': primary, 'extra': {}}]
        crypto.prepare_part_sources(parts, self.root)
        self.assertIn('key.enc', ' '.join(parts[0]['notices']))

    def test_discover_parts_auto_decrypts_with_key_and_private_key(self):
        dataset = self.root / 'dataset'
        part_dir = dataset / 'part0001'
        part_dir.mkdir(parents=True)
        (dataset / '加密功能').mkdir()
        rsa_key, _priv = make_rsa_pair(dataset / '加密功能')
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        write_key_enc(dataset / 'key.enc', rsa_key.public_key(), key_bytes, iv)
        primary = part_dir / 'EGO2612_SN001_20261124_203109_part0001.mcap'
        primary.write_bytes(reference_transform(MCAP, key_bytes, iv))
        parts, error = discover_parts(dataset, input_mode='single')
        self.assertEqual(error, '')
        self.assertEqual(len(parts), 1)
        readable = crypto.resolve_source(parts[0]['mcap'])
        self.assertTrue(crypto.container_magic_ok(readable))
        self.assertEqual(readable.read_bytes(), MCAP)

    def test_spawned_analysis_reads_encrypted_csv_and_paired_media(self):
        root = create_recording_fixture(self.root / 'dataset', include_drops=False)
        output_dir = self.root / 'report'
        self.addCleanup(crypto.cleanup_cache)
        self.addCleanup(crypto.reset_registry)
        rsa_key, private_key = make_rsa_pair(self.root)
        key, iv = bytes(range(32)), bytes(range(8))
        write_key_enc(root / 'key.enc', rsa_key.public_key(), key, iv)
        sources = sorted(root.glob('*/part*_camera_left.csv'))
        self.assertEqual(2, len(sources))
        for csv_path in list(sources):
            with csv_path.open(encoding='utf-8', newline='') as stream:
                timestamps = [row['timestamp_us'] for row in csv.DictReader(stream)]
            sei = b'\x00' + b''.join(f'timestamp_us={ts}\x00'.encode() for ts in timestamps)
            mvhd = struct.pack('>I4s5I', 28, b'mvhd', 0, 0, 0, 30, len(timestamps))
            video_path = csv_path.with_suffix('.mp4')
            video_path.write_bytes(struct.pack('>I4s', len(mvhd) + 8, b'moov') + mvhd
                                   + struct.pack('>I4s', len(sei) + 8, b'mdat') + sei)
            audio_path = csv_path.with_name(f'{csv_path.parent.name}_audio.wav')
            pts_path = audio_path.with_name(f'{audio_path.stem}_pts.csv')
            pts_path.write_text(f'timestamp_us,size_bytes\n{timestamps[0]},9600\n',
                                encoding='utf-8')
            with wave.open(str(audio_path), 'wb') as audio:
                audio.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                audio.writeframes(bytes(9600))
            sources.extend((video_path, audio_path))

        def run(workers):
            log = []
            sei_root = root / f'sei_extracted_{workers}'
            with patch('ego_checker.app.parallel.available_memory', return_value=8 << 30), \
                    patch('ego_checker.app.parallel.available_commit_memory', return_value=8 << 30), \
                    patch('ego_checker.app.parallel.os.cpu_count', return_value=2):
                results, error = run_analysis(
                    root, {'analysis_workers': workers, 'private_key': str(private_key),
                           '_output_dir': str(output_dir), '_sei_output_root': str(sei_root)},
                    log=log.append)
            self.assertFalse(error)
            self.assertTrue(any(f'实际进程数={workers}' in line for line in log))
            self.assertFalse((output_dir / crypto.CACHE_DIR_NAME).exists())
            self.assertEqual(2, len(results))
            self.assertTrue(all(not item.error for item in results))
            self.assertTrue(all(item.checks['sei_align'] for item in results),
                            '\n'.join(line for line in log if '[SEI]' in line))
            self.assertTrue(all(item.audio_evidence[0].data_bytes == 9600 for item in results))
            return [(item.checks, item.cameras['left_rgb'].count, item.video_duration_by_role,
                     (sei_root / item.name / 'left_rgb_sei.csv').read_bytes())
                    for item in results]

        baseline = run(1)
        encrypted = {}
        for source in sources:
            encrypted[source] = reference_transform(source.read_bytes(), key, iv)
            source.write_bytes(encrypted[source])
        self.assertEqual(6, len(encrypted))
        self.assertEqual(baseline, run(2))
        for source, contents in encrypted.items():
            self.assertEqual(contents, source.read_bytes())

        log = []
        with patch('ego_checker.app.parallel.available_memory', return_value=8 << 30), \
                patch('ego_checker.app.parallel.available_commit_memory', return_value=8 << 30), \
                patch('ego_checker.app.parallel.os.cpu_count', return_value=2), \
                patch('ego_checker.app.parallel._worker_main', exit_after_decryption):
            with self.assertRaises(AnalysisWorkerError):
                run_analysis(root, {'analysis_workers': 2, 'private_key': str(private_key),
                                    '_output_dir': str(output_dir)}, log=log.append)
        self.assertTrue(any('"exitcode": 23' in line or '"exitcode":23' in line for line in log))
        self.assertFalse((output_dir / crypto.CACHE_DIR_NAME).exists())
        for source, contents in encrypted.items():
            self.assertEqual(contents, source.read_bytes())


class CacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        crypto.cleanup_cache()
        self.addCleanup(crypto.cleanup_cache)

    def _dataset(self, names=('a_part0001.mcap',), size_pad=0):
        dataset = self.root / 'dataset'
        part_dir = dataset / 'part0001'
        part_dir.mkdir(parents=True)
        (dataset / '加密功能').mkdir()
        rsa_key, _priv = make_rsa_pair(dataset / '加密功能')
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        write_key_enc(dataset / 'key.enc', rsa_key.public_key(), key_bytes, iv)
        plain = MCAP + b'\x00' * size_pad
        parts = []
        for name in names:
            primary = part_dir / name
            primary.write_bytes(reference_transform(plain, key_bytes, iv))
            parts.append({'name': Path(name).stem.split('_part')[0] or 'part0001',
                          'path': part_dir, 'cameras': {}, 'imu': [],
                          'mcap': primary, 'extra': {}})
        crypto.prepare_part_sources(parts, dataset)
        return dataset, parts, plain

    def test_prepare_is_lazy_and_cache_lives_under_output_dir(self):
        out = self.root / 'out'
        out.mkdir()
        crypto.configure_cache(out)
        _dataset, parts, plain = self._dataset()
        primary = parts[0]['mcap']
        self.assertIsNone(crypto.cache_root())
        readable = crypto.resolve_source(primary)
        self.assertEqual(readable.read_bytes(), plain)
        self.assertTrue(readable.resolve().is_relative_to(
            (out / crypto.CACHE_DIR_NAME).resolve()))

    def test_release_removes_copy_and_next_read_decrypts_again(self):
        out = self.root / 'out'
        out.mkdir()
        crypto.configure_cache(out)
        _dataset, parts, plain = self._dataset()
        primary = parts[0]['mcap']
        first = crypto.resolve_source(primary)
        self.assertTrue(first.is_file())
        crypto.release_part_sources(parts[0])
        self.assertFalse(first.exists())
        second = crypto.resolve_source(primary)
        self.assertTrue(second.is_file())
        self.assertEqual(second.read_bytes(), plain)

    def test_budget_evicts_least_recently_used_copy(self):
        out = self.root / 'out'
        out.mkdir()
        crypto.configure_cache(out, budget=1)
        _dataset, parts, plain = self._dataset(('a_part0001.mcap', 'b_part0001.mcap'))
        first = crypto.resolve_source(parts[0]['mcap'])
        second = crypto.resolve_source(parts[1]['mcap'])
        self.assertFalse(first.exists())
        self.assertTrue(second.is_file())
        self.assertEqual(second.read_bytes(), plain)

    def test_cleanup_removes_run_cache_directory(self):
        out = self.root / 'out'
        out.mkdir()
        crypto.configure_cache(out)
        _dataset, parts, _plain = self._dataset()
        crypto.resolve_source(parts[0]['mcap'])
        cache_root = crypto.cache_root()
        self.assertTrue(cache_root.is_dir())
        crypto.cleanup_cache()
        self.assertFalse(cache_root.exists())
        self.assertFalse((out / crypto.CACHE_DIR_NAME).exists())

    def test_source_head_decrypts_prefix_without_whole_copy(self):
        _dataset, parts, _plain = self._dataset()
        head = crypto.source_head(parts[0]['mcap'], len(crypto.MCAP_MAGIC))
        self.assertEqual(head, crypto.MCAP_MAGIC)
        self.assertIsNone(crypto.cache_root())

    def test_missing_key_raises_with_reason(self):
        part_dir = self.root / 'part0001'
        part_dir.mkdir()
        primary = part_dir / 'w_part0001.mcap'
        primary.write_bytes(b'\x77' * 64)
        parts = [{'name': 'part0001', 'path': part_dir, 'cameras': {}, 'imu': [],
                  'mcap': primary, 'extra': {}}]
        crypto.prepare_part_sources(parts, self.root)
        with self.assertRaises(crypto.CryptoError) as caught:
            crypto.resolve_source(primary)
        self.assertIn('key.enc', str(caught.exception))


class AnalysisCacheIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        crypto.cleanup_cache()
        self.addCleanup(crypto.cleanup_cache)

    def _prepare(self, with_session_key=True):
        dataset = self.root / 'dataset'
        part_dir = dataset / 'part0001'
        part_dir.mkdir(parents=True)
        (dataset / '加密功能').mkdir()
        rsa_key, priv = make_rsa_pair(dataset / '加密功能')
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        if with_session_key:
            write_key_enc(dataset / 'key.enc', rsa_key.public_key(), key_bytes, iv)
        primary = part_dir / 'x_part0001.mcap'
        plain = b'\x89MCAP0\r\n' + b'\x00' * 200
        primary.write_bytes(reference_transform(plain, key_bytes, iv))
        out = self.root / 'out'
        out.mkdir()
        return dataset, priv, primary, out

    def test_run_analysis_streams_mcap_without_whole_copy(self):
        from unittest.mock import patch
        dataset, priv, primary, out = self._prepare()
        before = primary.read_bytes()
        with patch.object(crypto, '_decrypt',
                          side_effect=AssertionError('unexpected whole-file decrypt')):
            results, error = run_analysis(dataset, {
                'input_mode': 'single', 'layout_mode': 'separate',
                'pairing_level': 'meta', 'meta_check': False,
                'private_key': str(priv), '_output_dir': str(out),
            }, log=lambda _message: None)
        self.assertEqual(error, '')
        self.assertTrue(results)
        # 明文不是完整 MCAP：报容器收尾问题，证明确实读到了解密后的数据。
        self.assertIn('未完整收尾', results[0].error)
        self.assertIn('流式解密读取', ' '.join(results[0].notices))
        self.assertFalse((out / crypto.CACHE_DIR_NAME).exists())
        self.assertEqual(primary.read_bytes(), before)

    def test_run_analysis_reports_missing_key_instead_of_container_error(self):
        dataset, priv, primary, out = self._prepare(with_session_key=False)
        results, _error = run_analysis(dataset, {
            'input_mode': 'single', 'layout_mode': 'separate',
            'pairing_level': 'meta', 'meta_check': False,
            'private_key': str(priv), '_output_dir': str(out),
        }, log=lambda _message: None)
        self.assertTrue(results)
        self.assertIn('未找到会话密钥', results[0].error)
        self.assertNotIn('起始标记无效', results[0].error)
        self.assertFalse((out / crypto.CACHE_DIR_NAME).exists())


class StreamingReaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        crypto.cleanup_cache()
        self.addCleanup(crypto.cleanup_cache)

    def _write_encrypted(self, plain: bytes, name: str = 'stream.mcap'):
        dataset = self.root / 'dataset'
        part = dataset / 'part0001'
        part.mkdir(parents=True)
        (dataset / '加密功能').mkdir()
        rsa_key, _priv = make_rsa_pair(dataset / '加密功能')
        key_bytes, iv = bytes(range(32)), bytes(range(8))
        write_key_enc(dataset / 'key.enc', rsa_key.public_key(), key_bytes, iv)
        source = part / name
        source.write_bytes(reference_transform(plain, key_bytes, iv))
        parts = [{'name': 'part0001', 'path': part, 'cameras': {}, 'imu': [],
                  'mcap': source, 'extra': {}}]
        crypto.prepare_part_sources(parts, dataset)
        return source, parts

    def _write_mcap(self, path: Path):
        from mcap.writer import IndexType, Writer
        from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message
        with path.open('wb') as stream:
            writer = Writer(stream, use_statistics=True, use_summary_offsets=True,
                            repeat_channels=True, repeat_schemas=True,
                            index_types=IndexType.ALL)
            writer.start()
            schema = writer.register_schema(
                'foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            camera = writer.register_channel('/camera/left', 'protobuf', schema)
            for index, timestamp in enumerate((1_000_000, 1_033_333, 1_066_666)):
                writer.add_message(camera, timestamp, raw_image_message(timestamp),
                                   timestamp, sequence=index)
            imu_schema = writer.register_schema('sensors.imu', 'protobuf', b'schema')
            imu = writer.register_channel('/imu', 'protobuf', imu_schema)
            writer.add_message(imu, 1, bytes((10, 4, 8, 1, 16, 0)), 1, sequence=0)
            writer.add_attachment(10, 10, 'meta_record.json', 'application/json',
                                  b'{"device": {}}')
            writer.finish()

    def test_stream_read_matches_plaintext_without_materializing(self):
        from unittest.mock import patch
        plain = bytes((index * 37) % 251 for index in range(9 * (1 << 20) + 13))
        source, parts = self._write_encrypted(plain)
        with patch.object(crypto, '_decrypt',
                          side_effect=AssertionError('unexpected whole-file decrypt')):
            with crypto.open_source(source) as stream:
                self.assertEqual(stream.read(10), plain[:10])
                self.assertEqual(stream.read(4 << 20), plain[10:10 + (4 << 20)])
                stream.seek(-100, 2)
                self.assertEqual(stream.read(), plain[-100:])
                stream.seek((5 << 20) + 7)
                self.assertEqual(stream.read(1000), plain[(5 << 20) + 7:(5 << 20) + 7 + 1000])
                self.assertEqual(stream.tell(), (5 << 20) + 7 + 1000)
        self.assertIsNone(crypto.cache_root())
        self.assertIn('流式解密读取', ' '.join(parts[0]['notices']))
        self.assertIn('不生成整文件副本', ' '.join(parts[0]['notices']))

    def test_read_progress_callback_reports_without_cache(self):
        plain = os.urandom(5 << 20)
        source, _parts = self._write_encrypted(plain)
        messages = []
        crypto.set_read_progress(messages.append)
        with crypto.open_source(source) as stream:
            stream.read((4 << 20) + 1)
        self.assertTrue(any('读取进度' in message for message in messages))
        self.assertIsNone(crypto.cache_root())

    def test_extract_mcap_streams_encrypted_source(self):
        from unittest.mock import patch
        from ego_checker.data.mcap import extract_mcap_sensor_timestamps
        from ego_checker.data.mcap_metadata import read_mcap_metadata
        plain_path = self.root / 'plain.mcap'
        self._write_mcap(plain_path)
        plain_cams, plain_imu, _plain_grip = extract_mcap_sensor_timestamps(plain_path)
        source, parts = self._write_encrypted(plain_path.read_bytes())
        with patch.object(crypto, '_decrypt',
                          side_effect=AssertionError('unexpected whole-file decrypt')):
            cams, imu, _grip = extract_mcap_sensor_timestamps(source)
            metadata, provenance = read_mcap_metadata(source)
        self.assertEqual(cams, plain_cams)
        self.assertEqual(list(imu), list(plain_imu))
        self.assertEqual(metadata, {'device': {}})
        self.assertTrue(provenance.endswith('#attachment:meta_record.json'))
        self.assertIsNone(crypto.cache_root())
        self.assertIn('流式解密读取', ' '.join(parts[0]['notices']))

    def test_analyze_part_streams_encrypted_mcap(self):
        from unittest.mock import patch
        from ego_checker.app.analyzer import analyze_part
        plain_path = self.root / 'plain.mcap'
        self._write_mcap(plain_path)
        source, parts = self._write_encrypted(plain_path.read_bytes())
        with patch.object(crypto, '_decrypt',
                          side_effect=AssertionError('unexpected whole-file decrypt')):
            result = analyze_part(parts[0], {
                'input_mode': 'single', 'layout_mode': 'separate',
                'pairing_level': 'meta', 'meta_check': False, 'audio': False,
            })
        self.assertEqual(result.error, '')
        self.assertEqual(len(result.cameras['left_rgb'].timestamps), 3)
        self.assertEqual(len(result.imu), 1)
        self.assertIsNone(crypto.cache_root())


if __name__ == '__main__':
    unittest.main()
