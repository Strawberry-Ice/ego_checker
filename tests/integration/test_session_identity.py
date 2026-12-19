"""Session evidence must survive conflicting clocks and reporting failures."""
import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ego_checker.data.discovery import discover_parts
from ego_checker.app.analyzer import analyze_part, run_analysis
from ego_checker.app.cli import run_cli
from ego_checker.app.workflow import AnalysisTask
from ego_checker.reporting.outputs import generate_html


class SessionIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def device(self, role, serial, stamp, start, uuid="shared", refs=None):
        directory = self.root / f"{role}_{serial}_{stamp}"
        directory.mkdir()
        meta = directory / "meta_device.json"
        meta.write_text(json.dumps({
            "device": {"name": role, "serial_number": serial},
            "recording": {"uuid": uuid, "start_time": start,
                          "sn": dict({"self_serial_number": serial}, **(refs or {}))},
        }), encoding="utf-8")
        part = directory / "part0001"
        part.mkdir()
        camera = "left" if role.startswith("EGO") else "rgb"
        (part / f"{role}_{serial}_camera_{camera}_part0001_pts.csv").write_text(
            "frame_index,timestamp_us\n0,1793190658238754\n1,1793190658255421\n",
            encoding="utf-8")
        return meta

    def pair(self, reciprocal=True, stamp_a="20261028_203053", stamp_b="20261028_203054",
             uuid_b="shared", start_a="2026-10-28T20:30:58.235",
             start_b="2026-10-28T20:30:58.235"):
        # 默认开始时间保持一致，满足「同 uuid 且偏差 < 10s」的合并前提；
        # 需要验证超阈值行为时由调用方显式传入不同时间。
        main = self.device("EGO-4B", "AZL001", stamp_a, start_a,
                           refs={"slave_left_sn": "BM2001"})
        aux = self.device("WristCam-L", "BM2001", stamp_b, start_b,
                          uuid=uuid_b, refs={"master_sn": "AZL001"} if reciprocal else {})
        return main, aux

    def parts(self):
        parts, error = discover_parts(self.root, input_mode="multi")
        self.assertEqual(error, "")
        return parts

    def test_same_uuid_within_threshold_pairs_and_reports_sources(self):
        main, aux = self.pair()
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        info = parts[0]["session_info"]
        self.assertEqual(info["basis"], "用户选择多设备；uuid=shared")
        evidence = " ".join(info["evidence"])
        for value in (str(main), str(aux), "20:30:58.235", "slave_left_sn"):
            self.assertIn(value, evidence)

    def test_same_uuid_beyond_threshold_splits_into_separate_sessions(self):
        # 新规则：uuid 相同但开始时间偏差超出 10s 阈值时不合并。
        self.pair(start_a="2026-10-28T16:03:10.013",
                  start_b="2026-10-28T20:30:58.235")
        parts = self.parts()
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not part.get("_multi_device") for part in parts))

    def test_explicit_shared_uuid_within_threshold_pairs_silently(self):
        # 同一 uuid 且开始时间一致：正常合并，不产生时间冲突告警。
        self.pair(reciprocal=False)
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertNotIn("开始时间冲突", str(parts[0]["session_info"]["warnings"]))

    def test_different_uuids_split_same_named_time_into_separate_batches(self):
        self.pair(stamp_b="20261028_203053", uuid_b="other")
        self.assertEqual(len(self.parts()), 2)

    def test_explicit_uuid_does_not_use_name_time_fallback(self):
        self.pair(reciprocal=False, stamp_a="20261028_203053_001",
                  stamp_b="20261028_203054_000")
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["session_info"]["basis"], "用户选择多设备；uuid=shared")
        self.assertNotIn("开始时间冲突", str(parts[0]["session_info"]["warnings"]))

    def test_same_second_names_accepted_without_reciprocal_links(self):
        self.pair(reciprocal=False, stamp_b="20261028_203053")
        self.assertEqual(len(self.parts()), 1)

    def test_explicit_uuid_does_not_require_date_formatted_directory(self):
        self.pair(reciprocal=False, stamp_a="20260230_203053", stamp_b="20260230_203053")
        self.assertEqual(len(self.parts()), 1)

    def test_conflicting_device_and_recording_serials_are_errors(self):
        main, aux = self.pair()
        data = json.loads(aux.read_text(encoding="utf-8"))
        data["recording"]["sn"]["self_serial_number"] = "AZL001"
        aux.write_text(json.dumps(data), encoding="utf-8")
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertEqual(analyze_part(parts[0]).business_status, "ERROR")
        self.assertIn("serial元数据冲突", parts[0]["session_error"])

    def test_different_group_ids_split_same_named_time_into_separate_batches(self):
        main, aux = self.pair(stamp_b="20261028_203053")
        for index, path in enumerate((main, aux)):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["recording"]["recording_group_id"] = str(index)
            path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.parts()), 2)

    def _device_scoped_pair(self, start_a="2026-11-12T09:28:29.352",
                            start_b="2026-11-12T09:28:29.564"):
        # 录制栈把每台设备自己的录制标识写进 recording.uuid（等于目录名/session_id）。
        stamp = "20261112_092829"
        ego = f"EGO-4B_AZL001_{stamp}"
        wrist = f"WristCam-L_BM2001_{stamp}"
        main = self.device("EGO-4B", "AZL001", stamp, start_a, uuid=ego)
        aux = self.device("WristCam-L", "BM2001", stamp, start_b, uuid=wrist)
        for path, sid in ((main, ego), (aux, wrist)):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["session"] = {"session_id": sid, "recording_id": sid}
            path.write_text(json.dumps(data), encoding="utf-8")
        return main, aux

    def test_device_scoped_uuid_merges_by_parent_and_time(self):
        self._device_scoped_pair()
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertNotIn("uuid冲突", str(parts[0].get("session_error", "")))
        self.assertNotIn("部分设备缺少会话标识", str(parts[0].get("session_error", "")))

    def test_device_scoped_uuid_beyond_threshold_splits(self):
        self._device_scoped_pair(start_a="2026-11-12T09:28:29.352",
                                 start_b="2026-11-12T09:31:29.564")
        parts = self.parts()
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not p.get("_multi_device") for p in parts))

    def test_shared_uuid_conflict_still_splits_within_time_cluster(self):
        # 真正共享且互不相同的会话 uuid（非设备级）即使时间接近也应拆分。
        self.pair(stamp_b="20261028_203053", uuid_b="other")
        self.assertEqual(len(self.parts()), 2)

    def test_declared_master_reference_must_point_to_a_session_member(self):
        main, _ = self.pair()
        data = json.loads(main.read_text(encoding="utf-8"))
        data["recording"]["sn"]["slave_right_sn"] = "BM1001"
        main.write_text(json.dumps(data), encoding="utf-8")
        right = self.device("WristCam-R", "BM1001", "20261028_203054",
                            "2026-10-28T20:30:58.235", refs={"master_sn": "AZL001"})
        self.assertEqual(len(self.parts()), 1)
        data = json.loads(right.read_text(encoding="utf-8"))
        data["recording"]["sn"]["master_sn"] = "wrong"
        right.write_text(json.dumps(data), encoding="utf-8")
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertEqual(analyze_part(parts[0]).business_status, "ERROR")
        self.assertIn("主设备引用", parts[0]["session_error"])

    def test_explicit_uuid_with_wide_start_spread_splits_sessions(self):
        # 新规则：uuid 相同但开始时间偏差超出阈值时拆分为独立会话。
        self.device("EGO-4B", "AZL001", "20261028_203053_000",
                    "2026-10-28T20:30:58.235", refs={"slave_left_sn": "BM2001"})
        self.device("WristCam-L", "BM2001", "20261028_203053_600",
                    "2026-10-28T20:31:20.000", uuid="shared", refs={"master_sn": "AZL001"})
        parts = self.parts()
        self.assertEqual(len(parts), 2)

    def test_repeated_role_devices_are_distinguished_by_serial(self):
        self.pair(reciprocal=False, stamp_b="20261028_203053")
        self.device("WristCam-L", "BM2002", "20261028_203053",
                    "2026-10-28T20:30:58.235")
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertEqual(len(set(parts[0]["device_name_by_source"].values())), 3)

    def test_analysis_exception_retains_session_evidence(self):
        self.pair()
        with patch("ego_checker.app.analyzer.analyze_part", side_effect=RuntimeError("injected")):
            results, error = run_analysis(self.root, {"input_mode": "multi"})
        self.assertFalse(error)
        self.assertEqual(len(results), 1)
        self.assertIn("injected", results[0].error)
        self.assertTrue(results[0].multi_device)
        self.assertTrue(results[0].session_info["evidence"])

    def test_cli_logs_conflict_and_writes_html_only(self):
        self.pair()
        output = io.StringIO()
        report_dir = self.root / "output"
        with redirect_stdout(output):
            run_cli([str(self.root), "--input-mode", "multi", "--out", str(report_dir)])
        self.assertIn("HTML 报告", output.getvalue())
        files = list(report_dir.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].suffix, ".html")
        self.assertIn("Ego同步帧测试报告", files[0].read_text(encoding="utf-8"))

    def test_gui_exception_and_cancellation_preserve_report_warning(self):
        self.pair()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                report_dir = self.root / ("cancel_output" if cancel else "error_output")
                failed, completed, stopped, logs = [], [], [], []
                task = AnalysisTask(self.root, report_dir, {"input_mode": "multi"}, {}, log=logs.append,
                                    progress=lambda *args: None, done=lambda *args: completed.append(args),
                                    failed=failed.append, stopped=lambda: stopped.append(True))
                if cancel:
                    # Known session evidence survives a stop after discovery.
                    task._emit_progress = lambda name, *_: task.stop() if name.startswith('分析 ') else None
                with patch("ego_checker.app.api.analyze_part", side_effect=RuntimeError("injected")):
                    task.run()
                self.assertEqual(failed, [])
                self.assertEqual(bool(stopped), cancel)
                # 取消也通过 done 发布部分报告，随后触发 stopped。
                self.assertEqual(len(completed), 1)
                reports = list(report_dir.glob("*.html"))
                self.assertEqual(len(reports), 1)
                html = reports[0].read_text(encoding="utf-8")
                # 会话识别依据与元数据证据在异常/取消后仍写入报告。
                self.assertIn("识别依据", html)
                self.assertIn("slave_left_sn", html)
                self.assertIn("用户停止，未执行分析" if cancel else "injected", html)
                if not cancel:
                    # 会话识别阶段在日志中留下可追溯依据。
                    self.assertIn("发现 1 个 part", " ".join(logs))

    def test_report_escapes_metadata(self):
        main, aux = self.pair()
        for path in (main, aux):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["recording"]["uuid"] = "<script>alert(1)</script>"
            path.write_text(json.dumps(data), encoding="utf-8")
        result = analyze_part(self.parts()[0], {})
        report = self.root / "report.html"
        generate_html([result], report, self.root, {"input_mode": "multi"})
        html = report.read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_sd_package_names_work_without_metadata(self):
        paths = self.pair(reciprocal=False, stamp_b="20261028_203053")
        for path in paths:
            path.unlink()  # 仅删除本用例生成的临时夹具。
        parts = self.parts()
        self.assertEqual(len(parts), 1)
        self.assertIn("directory=", parts[0]["session_info"]["basis"])
        self.assertIn("未完全验证", " ".join(parts[0]["session_info"]["warnings"]))

    def test_source_bytes_unchanged_and_repeat_discovery_stable(self):
        self.pair()
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        parts = self.parts()
        analyze_part(parts[0], {})
        self.assertEqual(parts, self.parts())
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})


if __name__ == "__main__":
    unittest.main()
