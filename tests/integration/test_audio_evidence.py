"""Fault injection through PCM readers, core aggregation and CSV/HTML presentation."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import csv
import hashlib
import json
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import ego_checker.app.audio as audio
import ego_checker.app.api as core
import ego_checker.reporting.outputs as report


class AudioEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def wav_csv(self, sizes=(1400, 520, 16, 32),
                timestamps=(100000, 114583, 120000, 120167)):
        path = self.root / "EGO_audio_part0001_pts.csv"
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp_us", "system_timestamp_us", "size_bytes"])
            writer.writerows((t, 1000000 + i * 23, n) for i, (t, n) in enumerate(zip(timestamps, sizes)))
        with wave.open(str(self.root / "EGO_audio_part0001.wav"), "wb") as w:
            w.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            w.writeframes(bytes(sum(sizes)))
        return path

    def extended_wav_csv(self, headers, rows, sizes):
        path = self.root / "EGO_audio_part0001_pts.csv"
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(rows)
        with wave.open(str(self.root / "EGO_audio_part0001.wav"), "wb") as w:
            w.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            w.writeframes(bytes(sum(sizes)))
        return path

    def long_wav_csv(self):
        return self.wav_csv(sizes=(1920000, 1920000, 1920000),
                            timestamps=(100000, 20100000, 40100000))

    def test_variable_payload_continuity_uses_each_packets_sample_count(self):
        e = audio.analyze_csv(self.wav_csv())
        self.assertEqual(e.status, "PASS")
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.integrity, "PASS")
        self.assertEqual(e.timestamps, [100000, 114583, 120000, 120167])
        self.assertEqual(e.sample_frames, 984)
        self.assertEqual(e.non_increasing, 0)
        self.assertEqual(e.continuity, "PASS")
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertEqual(audio.integrity_summary([e]),
                         "PASS 4包 984帧 48kHz/1ch/16bit")
        self.assertEqual(audio.continuity_summary([e]),
                         "PASS 方法timestamp_us+size_bytes 缺口0次 丢失0帧 "
                         "最大0.000ms 重叠0次 倒退0 重复0 时钟重锚0")
        self.assertNotIn(Path(e.source).name, audio.integrity_summary([e]))

    def test_new_packet_gap_and_backstep_fail_continuity(self):
        e = audio.analyze_csv(self.wav_csv(timestamps=(100000, 130000, 120000, 120167)))
        self.assertEqual(e.status, "FAIL")
        self.assertEqual(e.continuity, "FAIL")
        self.assertGreater(e.gap_count, 0)
        self.assertGreater(e.overlap_count, 0)
        self.assertEqual(e.backsteps, 1)
        title, headers, rows = report.detail_rows(("audio_continuity", [e]))
        self.assertEqual(title, "音频丢帧/时序异常详情")
        self.assertEqual(headers, [
            "CSV包位置", "当前时间戳", "下一包时间戳", "当前包采样帧数",
            "理论下一时间戳", "偏差(ms)", "缺失/重叠采样帧数", "异常类型",
        ])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], 1)
        self.assertEqual(rows[0][-1], "缺失")
        self.assertEqual(rows[1][-1], "时间戳倒退/重叠")

    def test_new_packet_allows_sub_millisecond_device_timestamp_jitter(self):
        e = audio.analyze_csv(self.wav_csv(
            sizes=(1920, 1920, 1920, 1920),
            timestamps=(100000, 120650, 140000, 160500),
        ))
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertEqual(e.timing_tolerance_max_us, 5000)
        self.assertEqual(e.max_timing_error_us, 650)

    def test_packet_timestamp_tolerance_tracks_quarter_packet_duration(self):
        e = audio.analyze_csv(self.wav_csv(
            sizes=(960, 960, 960, 960),
            timestamps=(100000, 111500, 121500, 131500),
        ))
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertEqual(e.timing_tolerance_max_us, 4000)
        self.assertEqual(e.max_timing_error_us, 1500)

    def test_adjacent_batched_packet_jitter_is_compensated(self):
        e = audio.analyze_csv(self.wav_csv(
            sizes=(512, 512, 512, 512),
            timestamps=(100000, 100020, 105353, 116000),
        ))
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertEqual(e.max_timing_error_us, 0)

    def test_uncompensated_packet_gap_is_suspected_without_sample_position(self):
        e = audio.analyze_csv(self.wav_csv(
            sizes=(960, 960, 960, 960),
            timestamps=(100000, 110000, 130000, 140000),
        ))
        self.assertEqual((e.status, e.continuity), ("SUSPECTED", "SUSPECTED"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.gap_count, 1)
        self.assertEqual(e.overlap_count, 0)
        self.assertIn("疑似时间线缺口1次", audio.packet_integrity_summary([e]))
        self.assertIn("估算缺失480采样帧", audio.drop_summary([e]))

    def test_pcm_start_sample_is_authoritative_over_submission_jitter(self):
        sizes = (960, 960, 960, 960)
        path = self.extended_wav_csv(
            ["packet_index", "timestamp_us", "system_timestamp_us",
             "size_bytes", "pcm_start_sample"],
            [
                (10, 100000, 1000000, 960, 0),
                (11, 112000, 1010000, 960, 480),
                (12, 118000, 1020000, 960, 960),
                (13, 130000, 1030000, 960, 1440),
            ],
            sizes,
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.continuity_method, "pcm_start_sample")
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertEqual(e.coverage_status, "PASS")

    def test_pcm_start_sample_reports_small_gap_but_passes_below_threshold(self):
        sizes = (960, 960, 960, 960)
        path = self.extended_wav_csv(
            ["packet_index", "timestamp_us", "size_bytes", "pcm_start_sample"],
            [
                (0, 100000, 960, 0),
                (1, 110000, 960, 480),
                (2, 120000, 960, 1440),
                (3, 130000, 960, 1920),
            ],
            sizes,
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.continuity_method, "pcm_start_sample")
        self.assertEqual(e.lost_sample_frames, 480)
        self.assertEqual((e.pcm_max_break_frames, e.pcm_total_break_frames), (480, 480))
        self.assertIn("低于24000/144000帧门槛，按规则PASS", e.reason)
        self.assertTrue(any(event.anomaly_type == "采样位置缺口"
                            for event in e.continuity_events))

    def test_pcm_start_sample_fails_at_single_and_cumulative_thresholds(self):
        cases = [
            (
                (960, 960, 960, 960),
                [(100000, 960, 0), (110000, 960, 480),
                 (120000, 960, 24960), (130000, 960, 25440)],
                (24000, 24000),
            ),
            (
                (2,) * 9,
                [(100000 + index, 2, index * 18001) for index in range(9)],
                (18000, 144000),
            ),
        ]
        for sizes, rows, expected in cases:
            with self.subTest(expected=expected):
                path = self.extended_wav_csv(
                    ["timestamp_us", "size_bytes", "pcm_start_sample"], rows, sizes)
                evidence = audio.analyze_csv(path)
                self.assertEqual("FAIL", evidence.continuity)
                self.assertEqual(expected, (evidence.pcm_max_break_frames,
                                            evidence.pcm_total_break_frames))
                self.assertIn("达到判定门槛", evidence.reason)

    def test_retired_sequence_column_does_not_check_missing_numbers(self):
        sizes = (960, 960, 960, 960)
        path = self.extended_wav_csv(
            ["packet_index", "timestamp_us", "size_bytes"],
            [
                (100, 100000, 960),
                (101, 110000, 960),
                (103, 120000, 960),
                (104, 130000, 960),
            ],
            sizes,
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertFalse(hasattr(e, "packet_indexes"))
        self.assertNotIn("packet_index", audio.packet_integrity_summary([e]))

    def test_system_timestamp_explains_device_clock_reanchor(self):
        sizes = (960, 960, 960, 960)
        path = self.extended_wav_csv(
            ["timestamp_us", "system_timestamp_us", "size_bytes", "pcm_start_sample"],
            [
                (1000000, 2000000, 960, 0),
                (1010000, 2010000, 960, 480),
                (500000, 2020000, 960, 960),
                (510000, 2030000, 960, 1440),
            ],
            sizes,
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("SUSPECTED", "SUSPECTED"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual((e.timestamp_quality, e.clock_reanchor_count), ("SUSPECTED", 1))
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertIn("时钟重锚1", audio.drop_summary([e]))

    def test_small_clock_reanchor_is_suspected_when_pcm_position_is_continuous(self):
        sizes = (512, 512, 512, 512)
        path = self.extended_wav_csv(
            ["timestamp_us", "system_timestamp_us", "size_bytes", "pcm_start_sample"],
            [
                (1_000_000, 2_000_000, 512, 0),
                (1_005_333, 2_005_333, 512, 256),
                (981_000, 2_012_333, 512, 512),
                (986_333, 2_017_666, 512, 768),
            ],
            sizes,
        )

        e = audio.analyze_csv(path)

        self.assertEqual((e.status, e.continuity), ("SUSPECTED", "SUSPECTED"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual((e.timestamp_quality, e.clock_reanchor_count),
                         ("SUSPECTED", 1))
        self.assertEqual((e.gap_count, e.overlap_count), (0, 0))
        self.assertTrue(any(event.anomaly_type == "时钟重锚（系统时钟连续）"
                            for event in e.continuity_events))

    def test_unexplained_pcm_timestamp_backstep_remains_failed_and_visible(self):
        sizes = (1024, 1024, 1024)
        path = self.extended_wav_csv(
            ["timestamp_us", "size_bytes", "pcm_start_sample"],
            [
                (1_000_000, 1024, 0),
                (1_005_333, 1024, 256),
                (990_000, 1024, 512),
            ],
            sizes,
        )

        e = audio.analyze_csv(path)

        self.assertEqual((e.status, e.continuity), ("FAIL", "FAIL"))
        self.assertEqual(e.timestamp_quality, "FAIL")
        self.assertTrue(any(event.anomaly_type == "时间戳倒退"
                            for event in e.continuity_events))

    def test_optional_audio_columns_must_be_complete_integers(self):
        path = self.extended_wav_csv(
            ["packet_index", "timestamp_us", "size_bytes", "pcm_start_sample"],
            [(0, 100000, 960, 0), (1, 110000, 960, "")],
            (960, 960),
        )
        e = audio.analyze_csv(path)
        self.assertEqual(e.status, "FAIL")
        self.assertIn("可选证据列", e.reason)

    def test_target_duration_requires_measured_ppm_for_a_verdict(self):
        path = self.wav_csv()
        path.write_text("timestamp_us\n100000\n120000\n")
        unverified = audio.analyze_csv(path, target_duration_s=0.03)
        self.assertEqual(unverified.target_duration_status, "UNVERIFIED")
        failed = audio.analyze_csv(path, target_duration_s=0.03, drift_ppm=100)
        self.assertEqual((failed.status, failed.target_duration_status), ("FAIL", "FAIL"))
        self.assertIn("目标", audio.duration_summary([failed]))

    def test_measured_ppm_without_target_is_rejected(self):
        e = audio.analyze_csv(self.wav_csv(), drift_ppm=100)
        self.assertEqual(e.status, "FAIL")
        self.assertIn("必须与目标时长同时提供", e.reason)

    def test_optional_sha256_fingerprints_are_reported(self):
        path = self.wav_csv()
        e = audio.analyze_csv(path, calculate_sha256=True)
        wav = path.with_name("EGO_audio_part0001.wav")
        self.assertEqual(e.csv_sha256, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(e.media_sha256, hashlib.sha256(wav.read_bytes()).hexdigest())
        text = audio.packet_integrity_summary([e])
        self.assertIn("SHA256(CSV)=", text)
        self.assertIn("SHA256(WAV)=", text)

    def test_bad_payload_fails_even_with_diagnostic_pts(self):
        e = audio.analyze_csv(self.wav_csv((1401, 519, 16, 32)))
        self.assertEqual(e.status, "FAIL")
        self.assertIn("完整采样帧", e.reason)

    def test_file_truncation_is_not_hidden_by_wav_header(self):
        path = self.wav_csv()
        wav = path.with_name("EGO_audio_part0001.wav")
        with wav.open("r+b") as f:
            f.truncate(wav.stat().st_size - 2)
        self.assertEqual(audio.analyze_csv(path).status, "FAIL")

    def test_csv_and_wav_difference_uses_144000_frame_threshold(self):
        path = self.long_wav_csv()
        path.write_text(path.read_text().replace(",1920000", ",1919998", 1))
        tolerated = audio.analyze_csv(path)
        self.assertEqual((tolerated.status, tolerated.payload_conservation),
                         ("PASS", "PASS"))
        self.assertEqual(-2, tolerated.payload_byte_difference)
        self.assertIn("低于144000采样帧门槛", tolerated.reason)

        path = self.long_wav_csv()
        path.write_text(path.read_text().replace(",1920000", ",1632000", 1))
        failed = audio.analyze_csv(path)
        self.assertEqual((failed.status, failed.payload_conservation), ("FAIL", "FAIL"))
        self.assertIn("差异达到144000采样帧门槛", failed.reason)

    def test_pc_column_never_used_as_fallback(self):
        path = self.wav_csv()
        path.write_text(path.read_text().replace("timestamp_us,", "bad_ts,", 1))
        e = audio.analyze_csv(path)
        self.assertEqual(e.status, "UNVERIFIED")
        self.assertFalse(e.timestamps)

    def test_unsupported_old_schema_does_not_invent_samples(self):
        path = self.root / "audio_part0001_pts.csv"
        path.write_text("timestamp_us\n100000\n99990\n")
        e = audio.analyze_csv(path)
        self.assertEqual(e.timestamps, [100000, 99990])
        self.assertEqual(e.status, "UNVERIFIED")

    def test_legacy_tf_csv_still_validates_wav_without_inventing_packet_sizes(self):
        path = self.wav_csv()
        path.write_text("timestamp_us\n100000\n120000\n")
        e = audio.analyze_csv(path)
        self.assertEqual(e.status, "PASS")
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.integrity, "PASS")
        self.assertEqual(e.sample_frames, 984)
        self.assertFalse(e.sizes)
        self.assertEqual(e.continuity, "PASS")
        self.assertEqual((e.interval_min_us, e.interval_max_us), (20000, 20000))
        self.assertEqual((e.cluster_count, e.short_interval_count), (1, 0))
        self.assertTrue(audio.packet_integrity_summary([e]).startswith("UNVERIFIED"))
        self.assertIn("缺少size_bytes", audio.packet_integrity_summary([e]))
        result = core.PartResult(
            "part0001", self.root, checks={"camera": True}, audio_evidence=[e]
        )
        self.assertEqual(report.compute_stats([result])["audio_unverified"], 1)

    def test_legacy_timestamp_backsteps_and_duplicates_fail(self):
        path = self.wav_csv()
        path.write_text(
            "timestamp_us\n100000\n110000\n120000\n130000\n130000\n129000\n"
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("FAIL", "FAIL"))
        self.assertEqual(e.continuity, "FAIL")
        self.assertEqual((e.backsteps, e.duplicate_timestamps), (1, 1))
        self.assertEqual(e.suspected_gap_count, 0)
        self.assertEqual(audio.aggregate([e]), "FAIL")
        self.assertIn("bdg fail", report._cell_html(audio.drop_summary([e])))
        result = core.PartResult(
            "part0001", self.root, checks={"camera": True}, audio_evidence=[e]
        )
        self.assertEqual(result.business_status, "FAIL")
        self.assertEqual(report.compute_stats([result])["audio_suspected"], 0)

    def test_legacy_clustering_suppresses_short_pulse_pairs(self):
        path = self.wav_csv()
        path.write_text(
            "timestamp_us\n100000\n102000\n120000\n140000\n160000\n"
        )
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("PASS", "PASS"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.short_interval_count, 1)
        self.assertEqual(e.cluster_count, 3)
        self.assertEqual(e.suspected_gap_count, 0)

    def test_legacy_duration_coverage_fails_outside_tolerance(self):
        path = self.wav_csv()
        path.write_text("timestamp_us\n0\n5000000\n")
        e = audio.analyze_csv(path)
        self.assertEqual((e.status, e.continuity), ("FAIL", "FAIL"))
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.duration_consistency, "FAIL")
        self.assertLess(e.duration_difference_us, -4_000_000)
        self.assertIn("时长一致性FAIL", audio.drop_summary([e]))

    def test_legacy_cluster_uses_strict_2_5x_threshold_plus_20ms_slack(self):
        path = self.wav_csv()
        # nominal=10ms; a 90ms cluster has baseline=20ms and deviation=70ms,
        # exactly 2.5*baseline+20ms, so the strict '>' boundary remains PASS.
        path.write_text(
            "timestamp_us\n0\n10000\n20000\n110000\n120000\n130000\n"
        )
        boundary = audio.analyze_csv(path)
        self.assertEqual((boundary.status, boundary.continuity), ("PASS", "PASS"))
        self.assertEqual(boundary.minimum_duration_status, "N/A")
        self.assertEqual(boundary.suspected_gap_count, 0)

        path.write_text(
            "timestamp_us\n0\n10000\n20000\n111000\n121000\n131000\n"
        )
        suspected = audio.analyze_csv(path)
        self.assertEqual((suspected.status, suspected.continuity),
                         ("SUSPECTED", "SUSPECTED"))
        self.assertEqual(suspected.minimum_duration_status, "N/A")
        self.assertEqual(suspected.suspected_gap_count, 1)
        self.assertGreater(suspected.suspected_lost_packets, 0)
        text = audio.summary([suspected])
        self.assertIn("聚簇=", text)
        self.assertIn("短间隔=", text)

    def test_expected_missing_and_disabled_are_distinct(self):
        p = self.root / "meta_EGO.json"
        # Current README: explicitly enabled-but-missing audio is FAIL, not unknown.
        for enabled, expected in ((True, "FAIL"), (False, "N/A")):
            p.write_text(json.dumps({"streams": {"audio": {"enabled": enabled}}}))
            part = {"path": self.root, "cameras": {"left": [self.root / "EGO_camera_left.csv"]}}
            self.assertEqual(audio.missing_audio(part).status, expected)

    def test_foreign_metadata_cannot_disable_target_audio(self):
        (self.root / "meta_OTHER.json").write_text(json.dumps({"streams": {"audio": {"enabled": False}}}))
        e = audio.analyze_csv(self.wav_csv())
        self.assertEqual((e.integrity, e.minimum_duration_status, e.status), ("PASS", "N/A", "PASS"))
        part = {"path": self.root, "cameras": {"left": [self.root / "EGO_camera_left.csv"]}}
        self.assertEqual(audio.missing_audio(part).status, "UNVERIFIED")

    def test_metadata_mismatch_fails(self):
        path = self.wav_csv()
        (self.root / "meta_EGO.json").write_text(json.dumps({"streams": {"audio": {"sample_rate": 16000}}}))
        self.assertEqual(audio.analyze_csv(path).status, "FAIL")

    def test_io_exception_is_error_not_fake_data_loss(self):
        with patch("ego_checker.app.audio.wav_info", side_effect=PermissionError("injected")):
            self.assertEqual(audio.analyze_csv(self.wav_csv()).status, "ERROR")

    def test_core_and_reports_do_not_let_audio_error_replace_imu(self):
        path = self.long_wav_csv()
        b = 1791981110000000
        (self.root / "EGO_camera_left_part0001_pts.csv").write_text(
            "timestamp_us\n" + "".join(f"{b+i*10000}\n" for i in range(10)))
        (self.root / "EGO_imu_part0001.csv").write_text(
            "timestamp_us\n" + "".join(f"{b+i*1000}\n" for i in range(100)))
        parts, error = core.discover_parts(self.root)
        self.assertFalse(error)
        result = core.analyze_part(parts[0])
        self.assertEqual(result.imu_error, "")
        self.assertEqual(result.business_status, "PASS")
        self.assertIsNone(result.audio_drop)
        path.write_text(path.read_text().replace(",1920000", ",1632000", 1))
        bad = core.analyze_part(parts[0])
        self.assertEqual(bad.business_status, "FAIL")
        self.assertEqual(bad.imu_sync, result.imu_sync)
        self.assertEqual(bad.frame_count, result.frame_count)
        for r in (result, bad):
            columns = report.ReportColumns([r])
            self.assertEqual(len(columns.headers()), len(columns.row_cells(r)))
            self.assertEqual(len(columns.headers()), len(columns.row_details(r)))
            self.assertEqual(columns.headers()[4:7], ["固件版本", "视频时长", "音频时长"])
            output = report.generate_html(
                [r], self.root / (r.business_status + ".html"), self.root
            ).read_text(encoding="utf-8")
            self.assertIn("<th>固件版本</th><th>视频时长</th><th>音频时长</th>", output)
            self.assertIn("<th>音频包完整性</th><th>音频丢帧结果</th>", output)
            expected = ("<span class='bdg pass'>PASS</span> 方法timestamp_us+size_bytes"
                        if r is result else "UNVERIFIED 方法timestamp_us")
            self.assertIn(expected, output)
            self.assertIn(str(path), output)
            self.assertIn("业务结论", output)

    def test_gui_worker_to_widgets_csv_html_agree_after_audio_faults(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            from PySide6.QtWidgets import QApplication
            from ego_checker.ui.window import AnalysisWorker, MainWindow
            from ego_checker.ui.application import _destroy_main_window
            app = QApplication.instance() or QApplication([])
            window = MainWindow()
            self.addCleanup(_destroy_main_window, window)
            self.addCleanup(window.close)
            b = 1791981110000000
            (self.root / "EGO_camera_left_part0001_pts.csv").write_text(
                "timestamp_us\n" + "".join(f"{b+i*10000}\n" for i in range(10)))
            (self.root / "EGO_imu_part0001.csv").write_text(
                "timestamp_us\n" + "".join(f"{b+i*1000}\n" for i in range(100)))
            for status in ("PASS", "FAIL", "UNVERIFIED"):
                path = self.long_wav_csv()
                if status == "FAIL":
                    path.write_text(path.read_text().replace(",1920000", ",1632000", 1))
                elif status == "UNVERIFIED":
                    path.with_name("EGO_audio_part0001.wav").rename(self.root / "unmatched.wav")
                output = self.root / ("output_" + status)
                worker = AnalysisWorker(str(self.root), str(output), {}, {})
                failures, done, logs = [], [], []
                worker.failed.connect(failures.append)
                worker.log.connect(logs.append)
                worker.done.connect(lambda *args: done.append(args))
                worker.done.connect(window._on_done)
                worker.run()
                app.processEvents()
                self.assertFalse(failures)
                self.assertEqual(len(done), 1)
                result = done[0][0][0]
                # README: audio UNVERIFIED remains diagnostic, unlike actual corruption.
                business = "PASS" if status == "UNVERIFIED" else status
                self.assertEqual(result.audio_evidence[0].status, status)
                self.assertEqual(result.business_status, business)
                self.assertEqual(result.imu_error, "")
                self.assertEqual(window.table.item(0, 1).text(), "通过" if business == "PASS" else "有异常")
                expected_unverified = 0 if status == "PASS" else 1
                self.assertIn(
                    f"音频证据未验证(诊断): <b>{expected_unverified}</b>",
                    window.lbl_summary.text(),
                )
                # Task logs show execution progress; data verdicts remain in widgets/HTML.
                self.assertTrue(any('[分段完成]' in line for line in logs))
                self.assertTrue(any('HTML 报告已保存:' in line for line in logs))
                self.assertFalse(any('→ ' in line or '音频: ' in line for line in logs))
                expected_continuity = "PASS" if status == "PASS" else "UNVERIFIED"
                rendered_continuity = (
                    "<span class='bdg pass'>PASS</span> 方法timestamp_us+size_bytes"
                    if expected_continuity == "PASS"
                    else "UNVERIFIED 方法timestamp_us"
                )
                self.assertIn(
                    rendered_continuity,
                    Path(done[0][2]).read_text(encoding="utf-8"),
                )
                self.assertEqual(3,len(done[0]))
                self.assertEqual([Path(done[0][2])],list(Path(done[0][1]).iterdir()))

    @staticmethod
    def raw_audio(t, size=16, fixed32=False):
        def vi(value):
            out = bytearray()
            while value > 127:
                out.append((value & 127) | 128)
                value >>= 7
            out.append(value)
            return bytes(out)
        timestamp = b"\x08" + vi(t // 1000000) + b"\x10" + vi(t % 1000000 * 1000)
        profile = (b"\x25" + struct.pack("<I", 48000) + b"\x2d" + struct.pack("<I", 1)
                   if fixed32 else b"\x20" + vi(48000) + b"\x28\x01")
        return (b"\x0a" + vi(len(timestamp)) + timestamp + b"\x12" + vi(size) + bytes(size)
                + b"\x1a\x07pcm-s16" + profile)

    @staticmethod
    def camera_video(t):
        def vi(value):
            out = bytearray()
            while value > 127:
                out.append((value & 127) | 128)
                value >>= 7
            out.append(value)
            return bytes(out)

        def blob(field, value):
            return vi(field << 3 | 2) + vi(len(value)) + value

        timestamp = b"\x08" + vi(t // 1_000_000) + b"\x10" + vi(t % 1_000_000 * 1000)
        sei = b"\x00\x00\x00\x01\x06timestamp_us=" + str(t).encode() + b"\x80"
        return (blob(1, timestamp) + blob(2, b"camera_left_optical_frame")
                + blob(3, sei) + blob(4, b"h264"))

    def mcap(self, corrupt=False):
        from mcap.writer import Writer, IndexType
        path = self.root / "audio.mcap"
        with path.open("wb") as f:
            w = Writer(f, index_types=IndexType.NONE, repeat_channels=False, repeat_schemas=False)
            w.start()
            schema = w.register_schema("foxglove.RawAudio", "protobuf", b"")
            c = w.register_channel("/audio", "protobuf", schema)
            for i, ts in enumerate((1000000, 1000167, 1000333)):
                payload = b"\x0a\xff" if corrupt else self.raw_audio(ts)
                w.add_message(c, 2000000000 + i, payload, 2000000000 + i)
            w.finish()
        return path

    def test_mcap_uses_payload_time_file_order_without_summary(self):
        e, = audio.analyze_mcap(self.mcap())
        self.assertEqual(e.status, "PASS")
        self.assertEqual(e.minimum_duration_status, "N/A")
        self.assertEqual(e.integrity, "PASS")
        self.assertEqual(e.timestamps, [1000000, 1000167, 1000333])
        self.assertEqual(e.sample_frames, 24)
        self.assertEqual(e.non_increasing, 0)
        self.assertEqual(e.continuity, "PASS")
        self.assertIn("audio.mcap#/audio[", audio.summary([e]))

    def test_mcap_decodes_schema_correct_fixed32_audio_profile(self):
        from mcap.writer import Writer
        path = self.root / "fixed32_audio.mcap"
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema("foxglove.RawAudio", "protobuf", b"")
            channel = writer.register_channel("/audio", "protobuf", schema)
            writer.add_message(channel, 1_000_000_000,
                               self.raw_audio(1_000_000, fixed32=True), 1_000_000_000)
            writer.finish()
        evidence, = audio.analyze_mcap(path)
        self.assertEqual((evidence.status, evidence.minimum_duration_status), ("PASS", "N/A"))
        self.assertEqual(evidence.integrity, "PASS")
        self.assertEqual((evidence.rate, evidence.channels, evidence.bits), (48000, 1, 16))

    def test_mcap_corrupt_payload_is_visible(self):
        evidence = audio.analyze_mcap(self.mcap(corrupt=True))
        self.assertEqual(audio.aggregate(evidence), "FAIL")

    def test_mcap_failed_channel_has_no_prefix_and_healthy_channel_continues(self):
        from mcap.writer import Writer
        from ego_checker.data.mcap import extract_mcap_sensor_timestamps
        path = self.root / "isolated_audio.mcap"
        for invalid in (b"\x0a\xff", self.raw_audio(1000167).replace(b"pcm-s16", b"invalid"),
                        self.raw_audio(1000167, size=3), self.raw_audio(1000167) + b"\x28\x01"):
            with self.subTest(payload=invalid):
                with path.open("wb") as stream:
                    writer = Writer(stream)
                    writer.start()
                    schema = writer.register_schema("foxglove.RawAudio", "protobuf", b"")
                    bad = writer.register_channel("/audio/bad", "protobuf", schema)
                    good = writer.register_channel("/audio/good", "protobuf", schema)
                    for i, ts in enumerate((1000000, 1000167, 1000333)):
                        writer.add_message(bad, ts * 1000,
                                           invalid if i == 1 else self.raw_audio(ts), ts * 1000)
                        writer.add_message(good, ts * 1000, self.raw_audio(ts), ts * 1000)
                    writer.finish()
                _, imu, _ = extract_mcap_sensor_timestamps(path)
                for preloaded in (None, imu.audio_streams):
                    evidence = audio.analyze_mcap(path, device="UMI[test]", preloaded_streams=preloaded)
                    self.assertEqual(len(evidence), 2)
                    failed, healthy = evidence
                    self.assertEqual(failed.device, "UMI[test]")
                    self.assertEqual(failed.status, "FAIL")
                    self.assertIn("数据读取异常", failed.reason)
                    self.assertIn("消息序号=2", failed.reason)
                    self.assertIn("/audio/bad", failed.reason)
                    self.assertEqual((failed.timestamps, failed.sizes, failed.data_bytes,
                                      failed.sample_frames, failed.continuity), ([], [], 0, 0, "UNVERIFIED"))
                    self.assertIn("数据读取异常", audio.duration_summary(evidence))
                    self.assertEqual(healthy.device, "UMI[test]")
                    self.assertEqual((healthy.status, healthy.minimum_duration_status), ("PASS", "N/A"))
                    self.assertEqual(healthy.integrity, "PASS")
                    self.assertEqual(healthy.timestamps, [1000000, 1000167, 1000333])

    def test_mcap_container_failure_discards_all_audio_prefixes(self):
        from contextlib import contextmanager
        original = audio.open_mcap_messages
        path = self.mcap()

        @contextmanager
        def fail_after_packet(source, **kwargs):
            with original(source, **kwargs) as messages:
                def incomplete():
                    yield next(iter(messages))
                    raise EOFError("injected container truncation")
                yield incomplete()

        with patch("ego_checker.app.audio.open_mcap_messages", fail_after_packet):
            evidence = audio.analyze_mcap(path, device="EGO")
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0].device, "EGO")
        self.assertEqual(evidence[0].status, "FAIL")
        self.assertEqual(evidence[0].timestamps, [])
        self.assertIn("数据读取异常", evidence[0].reason)

    def test_mcap_audio_summary_mismatch_rejects_partial_stream(self):
        from ego_checker.data import mcap
        path = self.mcap()
        original = mcap.iter_mcap_messages_file_order

        def omit_packet(*args, **kwargs):
            for index, entry in enumerate(original(*args, **kwargs)):
                if index != 1:
                    yield entry

        with patch.object(mcap, "iter_mcap_messages_file_order", omit_packet):
            evidence, = audio.analyze_mcap(path, device="EGO")
        self.assertIn(evidence.status, ("FAIL", "ERROR"))
        self.assertEqual(evidence.timestamps, [])
        self.assertIn("MCAP消息读取不完整", evidence.reason)
        self.assertIn("总数声明3/读取2", evidence.reason)

    def test_mcap_metadata_profile_error_isolates_only_invalid_channel(self):
        from mcap.writer import Writer
        path = self.root / "EGO_part0001.mcap"
        (self.root / "meta_EGO.json").write_text(json.dumps({
            "streams": {"audio": {"sample_rate": 48000, "channels": 1}}}))
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema("foxglove.RawAudio", "protobuf", b"")
            bad = writer.register_channel("/audio/stereo", "protobuf", schema)
            good = writer.register_channel("/audio/mono", "protobuf", schema)
            for ts in (1000000, 1000167):
                stereo = self.raw_audio(ts).replace(b"\x28\x01", b"\x28\x02")
                writer.add_message(bad, ts * 1000, stereo, ts * 1000)
                writer.add_message(good, ts * 1000, self.raw_audio(ts), ts * 1000)
            writer.finish()
        failed, healthy = audio.analyze_mcap(path, device="EGO")
        self.assertEqual(failed.status, "FAIL")
        self.assertEqual((failed.timestamps, failed.sample_frames), ([], 0))
        self.assertIn("元数据不符", failed.reason)
        self.assertEqual((healthy.status, healthy.minimum_duration_status), ("PASS", "N/A"))
        self.assertEqual(healthy.integrity, "PASS")
        self.assertEqual(len(healthy.timestamps), 2)

    def test_pure_and_mixed_mcap_audio_fault_preserves_camera_and_imu(self):
        from mcap.writer import Writer, IndexType
        base = 1791981110000000
        for mixed in (False, True):
            root = self.root / ("mixed" if mixed else "pure")
            ego = root / "EGO"
            part = ego / "part0001"
            part.mkdir(parents=True)
            (ego / "meta_EGO.json").write_text(json.dumps({
                "device": {"name": "EGO"},
                "streams": {"imu": {
                    "accel_enabled": True, "accel_sample_rate_hz": 1000,
                    "gyro_enabled": True, "gyro_sample_rate_hz": 1000,
                }},
            }))
            if mixed:
                wrist = root / "Wrist"
                wrist_part = wrist / "part0001"
                wrist_part.mkdir(parents=True)
                (wrist / "meta_WRIST.json").write_text(json.dumps({
                    "device": {"name": "WristCam-L"},
                    "streams": {
                        "audio": {"enabled": False},
                        "imu": {
                            "accel_enabled": True, "accel_sample_rate_hz": 1000,
                            "gyro_enabled": True, "gyro_sample_rate_hz": 1000,
                        },
                    },
                }))
                (wrist_part / "WRIST_camera_wrist_left_part0001_pts.csv").write_text(
                    "timestamp_us\n" + "".join(f"{base+i*10000}\n" for i in range(10)))
                (wrist_part / "WRIST_imu_part0001.csv").write_text(
                    "timestamp_us\n" + "".join(f"{base+i*1000}\n" for i in range(100)))
            for corrupt in (False, True):
                with (part / "EGO_part0001.mcap").open("wb") as stream:
                    writer = Writer(stream, index_types=IndexType.NONE,
                                    repeat_channels=False, repeat_schemas=False)
                    writer.start()
                    video_schema = writer.register_schema("foxglove.CompressedVideo", "protobuf", b"")
                    audio_schema = writer.register_schema("foxglove.RawAudio", "protobuf", b"")
                    imu_schema = writer.register_schema("Imu", "jsonschema", b"{}")
                    video = writer.register_channel("/camera/left", "protobuf", video_schema)
                    pcm = writer.register_channel("/audio", "protobuf", audio_schema)
                    imu = writer.register_channel("/imu", "json", imu_schema)
                    for i in range(100):
                        ts = base + i * 1000
                        writer.add_message(imu, ts*1000, json.dumps({"timestamp_us": ts}).encode(), ts*1000)
                        if i % 10 == 0:
                            writer.add_message(
                                video, ts*1000, self.camera_video(ts), ts*1000)
                            size = 960 if i < 90 else 5751360
                            payload = b"\x0a\xff" if corrupt and i == 10 else self.raw_audio(ts, size=size)
                            writer.add_message(pcm, ts*1000, payload, ts*1000)
                    writer.finish()
                with patch("ego_checker.app.audio.open_mcap_messages",
                           side_effect=AssertionError(
                               "组合MCAP分析不应为音频再次扫描源文件")):
                    results, error = core.run_analysis(
                        root, {"input_mode": "multi" if mixed else "single",
                               "stream_release": False})
                self.assertFalse(error)
                self.assertEqual(len(results), 1)
                result = results[0]
                # 末包 5,751,360B 使音频末端远超视频尾帧。整次录制音频包裹
                # 单独出结论，不改变 Part 传感器业务判定。
                self.assertEqual(result.business_status,
                                 "FAIL" if corrupt else "PASS",
                                 (mixed, corrupt, result.checks, result.error,
                                  audio.summary(result.audio_evidence)))
                self.assertEqual(1, len(result.recording_cover_checks))
                self.assertEqual("UNVERIFIED" if corrupt else "PASS",
                                 result.recording_cover_checks[0].status)
                if not corrupt:
                    active = [e for e in result.audio_evidence
                              if e.status != "N/A"]
                    self.assertTrue(active)
                    self.assertTrue(all(e.integrity == "PASS"
                                        and e.continuity == "PASS"
                                        for e in active),
                                    [(e.integrity, e.continuity, e.status, e.reason)
                                     for e in active])
                self.assertEqual(result.imu_error, "")
                if mixed:
                    # 多设备会话同步检查按设备隔离；保留模式另存合并展示列表。
                    self.assertTrue(all(result.imu_by_device.values()))
                    self.assertEqual(len(result.imu_by_device), 2)
                    self.assertEqual(len(result.imu), 200)
                else:
                    self.assertTrue(result.imu)
                self.assertTrue(all(c.count == 10 for c in result.cameras.values()))
                self.assertEqual(len(result.cameras), 2 if mixed else 1)
                self.assertTrue(all(r.passed for r in result.imu_sync.values()))
                self.assertIn(result.business_status, report.ReportColumns([result]).row_cells(result))
                ego_audio = [e for e in result.audio_evidence if e.status != "N/A"]
                self.assertEqual(len(ego_audio), 1)
                self.assertTrue(ego_audio[0].device)
                if corrupt:
                    self.assertIsNone(result.audio)
                    self.assertEqual(ego_audio[0].timestamps, [])
                    self.assertIn("消息序号=2", ego_audio[0].reason)
                    # Preserve any existing sidecar; failure must not overwrite
                    # it with the partial prefix from this run.
                    sidecar = part / "EGO_part0001_audio_field1.csv"
                    self.assertEqual(len(sidecar.read_text().splitlines()), 11)

    def test_mcap_imu_order_is_checked_per_channel_not_global_arrival(self):
        from mcap.writer import Writer
        from ego_checker.media.video import extract_mcap_timestamps
        path = self.root / "imu.mcap"
        with path.open("wb") as f:
            writer = Writer(f)
            writer.start()
            schema = writer.register_schema("Imu", "jsonschema", b"{}")
            accel = writer.register_channel("/imu/accel", "json", schema)
            gyro = writer.register_channel("/imu/gyro", "json", schema)
            for channel, ts in ((accel, 1791981110100000), (gyro, 1791981110090000),
                                (accel, 1791981110110000), (gyro, 1791981110100000)):
                writer.add_message(channel, ts*1000, json.dumps({"timestamp_us": ts}).encode(), ts*1000)
            writer.finish()
        _, timestamps = extract_mcap_timestamps(path)
        self.assertTrue(timestamps.order_valid)
        self.assertGreater(timestamps[0], timestamps[1])

    def test_rf64(self):
        path = self.root / "rf64.wav"
        fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 48000, 96000, 2, 16)
        data = bytes(16)
        total = 12 + 36 + len(fmt) + 8 + len(data)
        path.write_bytes(struct.pack("<4sI4s", b"RF64", 0xffffffff, b"WAVE")
                         + struct.pack("<4sIQQQI", b"ds64", 28, total-8, 16, 8, 0)
                         + fmt + struct.pack("<4sI", b"data", 0xffffffff) + data)
        self.assertEqual(audio.wav_info(path), (48000, 1, 16, 16))


if __name__ == "__main__":
    unittest.main()
