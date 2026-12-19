"""Audio acceptance uses real generated PCM, not mocked verdicts."""
from pathlib import Path
import csv
import hashlib
import struct
import sys
import tempfile
import unittest
import wave
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.audio import analyze_csv, analyze_mcap
from ego_checker.analysis.waveform import PcmWaveform
from ego_checker.domain.models import PartResult
from ego_checker.reporting.audio import duration_summary, packet_integrity_summary, diagnostic_rows
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import generate_html
from ego_checker.runtime.control import AnalysisStopped


class AudioAcceptanceTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'audio_acceptance_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def recording(self, *, frames=60000, rate=1000, positions=True, timestamps=None,
                  sample_offset=0, sequence=None):
        path = self.root / 'audio_pts.csv'
        sizes = [frames // 3, frames // 3, frames - 2 * (frames // 3)]
        starts = [0, sizes[0], sizes[0] + sizes[1]]
        times = timestamps if timestamps is not None else [1_000_000 + s * 1_000_000 // rate for s in starts]
        headers = ['timestamp_us', 'size_bytes']
        if positions:
            headers += ['pcm_start_sample']
        if sequence is not None:
            headers += ['packet_index']
        with path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            for index, (start, size, timestamp) in enumerate(zip(starts, sizes, times)):
                row = [timestamp, size * 2]
                if positions:
                    row.append(start + sample_offset)
                if sequence is not None:
                    row.append(sequence[index])
                writer.writerow(row)
        with wave.open(str(self.root / 'audio.wav'), 'wb') as stream:
            stream.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
            stream.writeframes(bytes(frames * 2))
        return path

    def test_minimum_duration_no_longer_gates_status(self):
        # 手动录制允许音频短于 59.998 秒：最短时长仅记录，不参与判定。
        for frames in (59997, 59998, 59999):
            with self.subTest(frames=frames):
                evidence = analyze_csv(self.recording(frames=frames))
                self.assertEqual('N/A', evidence.minimum_duration_status)
                self.assertEqual('PASS', evidence.status)
                self.assertEqual('PASS', evidence.continuity)
                self.assertNotIn('最短59.998秒', duration_summary([evidence]))

    def test_minimum_duration_no_longer_gates_status_at_48khz(self):
        # 采样帧不足不再导致 FAIL；状态由连续性与载荷守恒决定。
        for frames in (2879903, 2879904):
            with self.subTest(frames=frames):
                evidence = analyze_csv(self.recording(frames=frames, rate=48000))
                self.assertEqual('N/A', evidence.minimum_duration_status)
                self.assertEqual('PASS', evidence.status)

    def test_old_csv_rollback_duplicate_and_duration_coverage_fail(self):
        for timestamps, diagnostic in (([1_000_000, 2_000_000, 1_999_999], 'FAIL'),
                                        ([1_000_000, 2_000_000, 2_000_000], 'FAIL'),
                                        ([0, 30_000_000, 63_000_000], 'PASS')):
            with self.subTest(timestamps=timestamps):
                path = self.recording()
                path.write_text('timestamp_us\n' + ''.join(f'{t}\n' for t in timestamps),
                                encoding='utf-8')
                evidence = analyze_csv(path)
                self.assertEqual('N/A', evidence.minimum_duration_status)
                self.assertEqual('FAIL', evidence.status)
                self.assertEqual('FAIL', evidence.continuity)
                self.assertEqual(diagnostic, evidence.timestamp_quality)
                self.assertIn('旧 CSV 存在时间戳倒退、重复或覆盖时长异常', evidence.reason)
                self.assertNotIn('节拍未见异常', evidence.reason)
                self.assertIn(evidence.reason, packet_integrity_summary([evidence]))
                report = generate_html([PartResult('part', self.root, audio_evidence=[evidence])],
                                       self.root / 'legacy_failure.html', self.root)
                self.assertIn(evidence.reason, report.read_text(encoding='utf-8'))
                self.assertEqual('FAIL', PartResult('part', self.root,
                    audio_evidence=[evidence], checks={'other': True}).business_status)

    def test_old_csv_normal_and_duration_tolerance_boundary(self):
        for span, expected in ((60000000, 'PASS'), (61000000, 'PASS'), (61001000, 'FAIL')):
            with self.subTest(span=span):
                path = self.recording()
                path.write_text(f'timestamp_us\n0\n{span // 2}\n{span}\n', encoding='utf-8')
                evidence = analyze_csv(path)
                self.assertEqual('N/A', evidence.minimum_duration_status)
                self.assertEqual(expected, evidence.duration_consistency)
                self.assertEqual(expected, evidence.status)
                self.assertEqual(expected, evidence.continuity)
                self.assertEqual(expected, PartResult(
                    'part', self.root, audio_evidence=[evidence],
                    checks={'other': True}).business_status)
                if expected == 'PASS':
                    self.assertIn('节拍未见异常', evidence.reason)
                else:
                    self.assertNotIn('节拍未见异常', evidence.reason)

    def test_retired_sequence_column_is_not_parsed_or_reported(self):
        for values in ([0, 2, 1], ['', 'bad', '-3'], [1, 1, 1]):
            with self.subTest(values=values):
                evidence = analyze_csv(self.recording(sequence=values))
                self.assertEqual('PASS', evidence.status)
                self.assertFalse(hasattr(evidence, 'packet_indexes'))
                self.assertNotIn('packet_index', packet_integrity_summary([evidence]))

    def test_first_and_last_sample_coverage_are_checked_without_renormalizing(self):
        path = self.recording(sample_offset=10)
        originals = {p: p.read_bytes() for p in (path, self.root / 'audio.wav')}
        evidence = analyze_csv(path)
        self.assertEqual('FAIL', evidence.status)
        self.assertEqual('FAIL', evidence.coverage_status)
        self.assertEqual((10, 60010), (evidence.coverage_first_sample, evidence.coverage_end_sample))
        self.assertEqual([2, 3, 4], evidence.source_rows)
        self.assertIn('CSV物理行2 / 4', str(diagnostic_rows([evidence])))
        self.assertTrue(all(p.read_bytes() == original for p, original in originals.items()))

    def test_coverage_diagnostics_use_physical_csv_lines_with_blank_lines(self):
        path = self.recording()
        lines = path.read_text(encoding='utf-8').splitlines()
        path.write_text('\n'.join([lines[0], '', lines[1], '', lines[2], lines[3]]) + '\n', encoding='utf-8')
        evidence = analyze_csv(path)
        self.assertEqual('PASS', evidence.status)
        self.assertEqual([3, 5, 6], evidence.source_rows)
        self.assertIn('CSV物理行3 / 6', str(diagnostic_rows([evidence])))

    def test_part_end_is_retained_in_source_order_but_excluded_from_pcm_math(self):
        path = self.recording()
        lines = path.read_text(encoding='utf-8').splitlines()
        path.write_text(
            lines[0] + ',kind\n'
            + lines[1] + ',data\n\n'
            + lines[2] + ',data\n'
            + lines[3] + ',data\n\n'
            + '61000000,0,0,part_end\n',
            encoding='utf-8')
        evidence = analyze_csv(path)
        self.assertEqual(('PASS', 'PASS'), (evidence.status, evidence.continuity))
        self.assertEqual([2, 4, 5], evidence.source_rows)
        self.assertEqual([2, 4, 5, 7],
                         [record['physical_line'] for record in evidence.csv_records])
        self.assertEqual([True, True, True, False],
                         [record['included_in_pcm'] for record in evidence.csv_records])
        self.assertEqual(7, evidence.marker_rows[0]['physical_line'])
        self.assertEqual(3, len(evidence.timestamps))
        self.assertEqual(120000, sum(evidence.sizes))
        summary = packet_integrity_summary([evidence])
        # 包完整性摘要只保留判定结果；part_end 处理细节转入诊断明细。
        self.assertNotIn('part_end标记', summary)
        self.assertIn('CSV标记行', str(diagnostic_rows([evidence])))

    def test_part_end_nonzero_payload_fails_without_discarding_raw_record(self):
        path = self.recording()
        lines = path.read_text(encoding='utf-8').splitlines()
        path.write_text(lines[0] + ',kind\n'
                        + '\n'.join(line + ',data' for line in lines[1:])
                        + '\n61000000,2,0,part_end\n', encoding='utf-8')
        evidence = analyze_csv(path)
        self.assertEqual('FAIL', evidence.status)
        self.assertIn('part_end 必须为零载荷', evidence.reason)
        self.assertEqual('part_end', evidence.csv_records[-1]['kind'])
        self.assertEqual(('61000000', '2', '0', 'part_end'),
                         evidence.csv_records[-1]['raw_values'])

    def test_exact_decimal_and_scientific_integer_forms_are_accepted(self):
        path = self.recording()
        lines = path.read_text(encoding='utf-8').splitlines()
        fields = lines[1].split(',')
        lines[1] = f'{fields[0]}.0,{fields[1]}e0,{fields[2]}.000'
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        evidence = analyze_csv(path)
        self.assertEqual('PASS', evidence.status)
        self.assertEqual(('1000000.0', '40000e0', '0.000'),
                         evidence.csv_records[0]['raw_values'])
        path.write_text(path.read_text(encoding='utf-8').replace(
            '1000000.0', '1000000.5', 1), encoding='utf-8')
        invalid = analyze_csv(path)
        self.assertEqual('FAIL', invalid.status)
        self.assertIn('必须精确表示整数', invalid.reason)

    def test_single_payload_still_checks_tail(self):
        path = self.recording()
        path.write_text('timestamp_us,size_bytes,pcm_start_sample\n1000000,120000,1\n', encoding='utf-8')
        evidence = analyze_csv(path)
        self.assertEqual('FAIL', evidence.coverage_status)
        self.assertEqual('FAIL', evidence.continuity)

    def test_no_sample_positions_does_not_claim_verified_endpoints(self):
        evidence = analyze_csv(self.recording(positions=False))
        self.assertEqual('PASS', evidence.status)
        self.assertEqual('UNVERIFIED', evidence.coverage_status)

    def test_waveform_reads_real_data_offset_and_reports_true_zero_location(self):
        path = self.recording()
        pcm = struct.pack('<h', 1000) * 1000 + bytes(2000 * 2) + struct.pack('<h', -2000) * 57000
        fmt = struct.pack('<HHIIHH', 1, 1, 1000, 2000, 2, 16)
        chunks = b'fmt ' + struct.pack('<I', len(fmt)) + fmt
        chunks += b'JUNK' + struct.pack('<I', 6) + b'abcdef'
        chunks += b'data' + struct.pack('<I', len(pcm)) + pcm
        wav = self.root / 'audio.wav'
        wav.write_bytes(b'RIFF' + struct.pack('<I', len(chunks) + 4) + b'WAVE' + chunks)
        original = hashlib.sha256(wav.read_bytes()).hexdigest()
        evidence = analyze_csv(path)
        stats = evidence.waveform
        self.assertEqual('PASS', evidence.status)
        self.assertEqual(58, stats['data_offset'])
        self.assertEqual(2000, stats['zero_frames'])
        self.assertEqual(1, stats['zero_run_count'])
        self.assertEqual((1000, 3000), (stats['zero_runs'][0]['start_frame'], stats['zero_runs'][0]['end_frame']))
        self.assertAlmostEqual(2000 / 32768, stats['peak'])
        self.assertIn('文件字节[2058,6058)', str(diagnostic_rows([evidence])))
        self.assertEqual(original, hashlib.sha256(wav.read_bytes()).hexdigest())

    def test_multichannel_zero_run_requires_all_channels_silent(self):
        analyzer = PcmWaveform(1000, 2, 16)
        analyzer.feed(struct.pack('<hh', 0, 1000) * 3000)
        analyzer.feed(bytes(2 * 2 * 2000))
        stats = analyzer.finish()
        self.assertEqual(2000, stats['zero_frames'])
        self.assertEqual((3000, 5000), (stats['zero_runs'][0]['start_frame'], stats['zero_runs'][0]['end_frame']))

    def test_waveform_formats_and_signed_float_zero(self):
        for bits, codec, data in ((8, 1, b'\x80' * 2000),
                                  (24, 1, bytes(6000)),
                                  (32, 3, struct.pack('<ff', 0.0, -0.0) * 1000),
                                  (64, 3, struct.pack('<dd', 0.0, -0.0) * 1000)):
            with self.subTest(bits=bits, codec=codec):
                analyzer = PcmWaveform(1000, 1, bits, codec)
                analyzer.feed(data)
                stats = analyzer.finish()
                self.assertEqual(2000, stats['zero_frames'])
                self.assertEqual(1, stats['zero_run_count'])

    def test_waveform_can_cancel_mid_scan(self):
        calls = 0
        def checkpoint():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise AnalysisStopped()
        analyzer = PcmWaveform(48000, 1, 16, checkpoint=checkpoint)
        with self.assertRaises(AnalysisStopped):
            analyzer.feed(bytes(analyzer.BLOCK_FRAMES * 4))
        self.assertEqual(analyzer.BLOCK_FRAMES, analyzer.frames)

    def test_vectorized_waveform_preserves_cross_record_run_state(self):
        analyzer = PcmWaveform(2, 2, 16)
        analyzer.feed(bytes(3 * 2 * 2), source_record=10)
        analyzer.feed(bytes(3 * 2 * 2) + struct.pack('<hh', 1, 0),
                      source_record=11)
        analyzer.feed(struct.pack('<hh', 1, 0) * 5, source_record=12)
        stats = analyzer.finish()
        self.assertEqual((12, 6), (stats['frames'], stats['zero_frames']))
        self.assertEqual((6, 6),
                         (stats['max_zero_frames'], stats['max_constant_frames']))
        self.assertEqual(1, stats['zero_run_count'])
        self.assertEqual(
            dict(start_frame=0, end_frame=6, first_record=10, last_record=11),
            stats['zero_runs'][0])

    def test_vectorized_waveform_handles_many_transitions_in_one_block(self):
        analyzer = PcmWaveform(1, 1, 16)
        samples = [value for _ in range(101) for value in (0, 0, 1)]
        analyzer.feed(struct.pack('<' + 'h' * len(samples), *samples))
        stats = analyzer.finish()
        self.assertEqual(202, stats['zero_frames'])
        self.assertEqual(101, stats['zero_run_count'])
        self.assertEqual(100, len(stats['zero_runs']))
        self.assertEqual(1, stats['zero_runs_omitted'])

    def test_long_zero_run_details_are_bounded_but_counts_are_complete(self):
        analyzer = PcmWaveform(1, 1, 16)
        analyzer.feed((bytes(4) + b'\x01\x00') * 101)
        stats = analyzer.finish()
        self.assertEqual(101, stats['zero_run_count'])
        self.assertEqual(100, len(stats['zero_runs']))
        self.assertEqual(1, stats['zero_runs_omitted'])

    def test_signed_24bit_and_nonfinite_float_diagnostics(self):
        analyzer = PcmWaveform(1000, 1, 24)
        analyzer.feed(b'\x00\x00\x80\xff\xff\x7f\x00\x00\x00')
        stats = analyzer.finish()
        self.assertEqual(3, stats['frames'])
        self.assertEqual(1.0, stats['peak'])
        self.assertEqual(2, stats['clipped_samples'])
        analyzer = PcmWaveform(1000, 1, 32, codec=3)
        analyzer.feed(struct.pack('<ffff', float('nan'), float('inf'), 1.0, -1.0))
        stats = analyzer.finish()
        self.assertEqual(2, stats['invalid_samples'])
        self.assertEqual(2, stats['clipped_samples'])
        self.assertEqual(1.0, stats['rms'])

    def test_waveform_read_error_is_error_and_does_not_publish_prefix_as_complete(self):
        from ego_checker.data import audio as reader
        path = self.recording()
        original = reader._exact
        def failing_read(stream, length):
            if length >= 32768 and stream.tell() >= 44 + 32768:
                raise OSError('injected PCM read failure')
            return original(stream, length)
        with patch.object(reader, '_exact', failing_read):
            evidence = analyze_csv(path)
        self.assertEqual('ERROR', evidence.status)
        self.assertIn('injected PCM read failure', evidence.reason)
        self.assertFalse(evidence.waveform)

    def mcap(self, *, frames_per_packet=20000, corrupt=False):
        from mcap.writer import Writer
        from tests.fixtures.raw_image_fixture import blob, number
        path = self.root / 'audio.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema('foxglove.RawAudio', 'protobuf', b'')
            channel = writer.register_channel('/audio', 'protobuf', schema)
            for index in range(3):
                seconds, micros = divmod(1_000_000 + index * frames_per_packet * 1000, 1_000_000)
                payload = (blob(1, number(1, seconds) + number(2, micros * 1000))
                           + blob(2, bytes(frames_per_packet * 4)) + blob(3, b'pcm-s16')
                           + number(4, 1000) + number(5, 2))
                writer.add_message(channel, index + 1,
                                   b'\x0a\xff' if corrupt and index == 2 else payload, index + 1)
            writer.finish()
        return path

    def test_mcap_single_pass_waveform_and_minimum_duration_match_direct_entry(self):
        from ego_checker.data.mcap import extract_mcap_sensor_timestamps
        path = self.mcap()
        original = hashlib.sha256(path.read_bytes()).hexdigest()
        direct, = analyze_mcap(path)
        _, imu, _ = extract_mcap_sensor_timestamps(path)
        with patch('ego_checker.app.audio.open_mcap_messages', side_effect=AssertionError('unexpected rescan')):
            shared, = analyze_mcap(path, preloaded_streams=imu.audio_streams)
        for evidence in (direct, shared):
            self.assertEqual('PASS', evidence.status)
            self.assertEqual('N/A', evidence.minimum_duration_status)
            self.assertEqual('UNVERIFIED', evidence.coverage_status)
            self.assertEqual(60000, evidence.waveform['frames'])
            self.assertEqual((1, 3), (evidence.waveform['zero_runs'][0]['first_record'],
                                     evidence.waveform['zero_runs'][0]['last_record']))
            self.assertIn('MCAP本通道消息1～3', str(diagnostic_rows([evidence])))
        self.assertEqual(original, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_mcap_short_audio_passes_and_late_corruption_discards_waveform(self):
        # 时长不足不再判 FAIL；波形与连续性结论保持独立。
        evidence, = analyze_mcap(self.mcap(frames_per_packet=19999))
        self.assertEqual('N/A', evidence.minimum_duration_status)
        self.assertEqual('PASS', evidence.continuity)
        self.assertEqual('PASS', evidence.status)
        evidence, = analyze_mcap(self.mcap(corrupt=True))
        self.assertEqual('FAIL', evidence.status)
        self.assertFalse(evidence.timestamps)
        self.assertFalse(evidence.waveform)

    def test_mcap_waveform_cancellation_propagates(self):
        from mcap.reader import make_reader
        from ego_checker.data.audio import McapAudioStreams
        calls = 0
        def checkpoint():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise AnalysisStopped()
        path = self.mcap()
        streams = McapAudioStreams(path, checkpoint=checkpoint)
        with path.open('rb') as stream:
            schema, channel, message = next(make_reader(stream).iter_messages(log_time_order=False))
            with self.assertRaises(AnalysisStopped):
                streams.consume(schema, channel, message)
        self.assertEqual(2, calls)

    def test_shared_mcap_waveform_can_stop_inside_packet_and_restart_cleanly(self):
        from ego_checker.data.mcap import extract_mcap_sensor_timestamps
        path = self.mcap(frames_per_packet=PcmWaveform.BLOCK_FRAMES * 2)
        original = path.read_bytes()
        calls = 0

        def checkpoint():
            nonlocal calls
            calls += 1
            # After the extraction/iterator checks, stop at the second PCM block
            # of the first packet, before the next message is read.
            if calls == 4:
                raise AnalysisStopped()

        with patch('time.sleep') as retry_delay:
            with self.assertRaises(AnalysisStopped):
                extract_mcap_sensor_timestamps(path, checkpoint=checkpoint)
        self.assertEqual(4, calls)
        retry_delay.assert_not_called()
        # Renaming this generated fixture on Windows detects leaked read handles.
        moved = path.with_name('cancelled_audio.mcap')
        path.rename(moved)
        moved.rename(path)
        _, imu, _ = extract_mcap_sensor_timestamps(path, checkpoint=lambda: None)
        shared, = analyze_mcap(path, preloaded_streams=imu.audio_streams)
        direct, = analyze_mcap(path)
        self.assertEqual('PASS', shared.status)
        self.assertEqual(PcmWaveform.BLOCK_FRAMES * 6, shared.waveform['frames'])
        self.assertEqual(direct.waveform, shared.waveform)
        self.assertEqual(original, path.read_bytes())

    def test_diagnostics_reach_html_and_gui_detail_contract(self):
        evidence = analyze_csv(self.recording())
        result = PartResult('part', self.root, audio_evidence=[evidence], checks={'other': True})
        columns = ReportColumns([result])
        details = columns.row_details(result)
        self.assertEqual('audio_diagnostics', details[6][0])
        self.assertEqual(len(columns.headers()), len(details))
        path = generate_html([result], self.root / 'report.html', self.root)
        content = path.read_text(encoding='utf-8')
        self.assertIn('音频首尾覆盖/波形/时长诊断', content)
        self.assertIn('长全零段', content)
        self.assertNotIn('packet_index', content)


if __name__ == '__main__':
    unittest.main()
