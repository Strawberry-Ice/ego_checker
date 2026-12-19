"""Effective synchronization thresholds and source-based, one-based display rows."""
from pathlib import Path
import html
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from ego_checker.app.analyzer import _run_checks
from ego_checker.domain.models import (AbnormalFrame, CameraData, DropResult,
                                       IntervalResult, PartResult, RowAlignResult,
                                       SyncResult)
from ego_checker.analysis.timing import check_imu_sync
from ego_checker.reporting.columns import ReportColumns, _video_duration_summary
from ego_checker.reporting.outputs import detail_rows, generate_html, _render_detail


class ReportSyncContractTests(unittest.TestCase):
    def render_parameter(self, label, results, params=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = generate_html(results, Path(tmp) / "report.html", Path(tmp), params)
            content = path.read_text(encoding="utf-8")
        return re.search(
            re.escape(label) + r"</div><div class='v'>(.*?)</div>", content
        ).group(1)

    def render_card(self, results, params=None):
        return self.render_parameter("IMU时间戳同步阈值", results, params)

    def test_frequency_card_shows_final_rate_and_period_without_source(self):
        result = PartResult(
            name="part", path=Path("part"), multi_device=True,
            imu_frequency_hz_by_device={"EGO": 1000, "WristCam-R": 1000},
            imu_frequency_source_by_device={
                "EGO": "C:/recording/meta_EGO.json",
                "WristCam-R": "timestamps median interval=985us",
            },
        )
        card = self.render_parameter("IMU理论频率/周期", [result])
        self.assertEqual("1000 Hz / 1.000 ms（各设备）", card)
        self.assertNotIn("meta_EGO", card)
        self.assertNotIn("timestamps", card)

    def test_frequency_card_splits_different_device_results(self):
        result = PartResult(
            name="part", path=Path("part"), multi_device=True,
            imu_frequency_hz_by_device={"EGO": 500, "WristCam-R": 1000},
        )
        card = self.render_parameter("IMU理论频率/周期", [result])
        self.assertIn("EGO: 500 Hz / 2.000 ms", card)
        self.assertIn("WristCam-R: 1000 Hz / 1.000 ms", card)

    def test_grip_parameter_cards_keep_three_decimals(self):
        result = PartResult(
            name="part", path=Path("part"), multi_device=True,
            grip_frequency_hz_by_device={"UMI-F-3-L": 200, "UMI-F-3-R": 200},
            grip_frequency_source_by_device={
                "UMI-F-3-L": "meta_UMI-F-3-L.json",
                "UMI-F-3-R": "meta_UMI-F-3-R.json",
            },
            grip_sync={"left_rgb": SyncResult(threshold_us=5000.0)},
        )
        threshold_card = html.unescape(
            self.render_parameter("夹爪与所属相机同步阈值", [result]))
        frequency_card = html.unescape(
            self.render_parameter("夹爪JSON频率/周期", [result]))
        self.assertEqual("< 5.000 ms", threshold_card)
        self.assertEqual("UMI-F-3-L: 200 Hz / 5.000 ms；UMI-F-3-R: 200 Hz / 5.000 ms",
                         frequency_card)
        self.assertNotIn("5.000000000", threshold_card + frequency_card)

    def test_adaptive_threshold_comes_from_final_result(self):
        base = 1793156449100000
        camera = CameraData("left_rgb", "left", Path("camera.csv"),
                            [base + 1250, base + 3750], [0, 1], 2)
        result = PartResult(name="part0001", path=Path("session"),
                            cameras={"left_rgb": camera},
                            imu=[base + i * 2500 for i in range(20)],
                            imu_frequency_hz=400,
                            imu_frequency_source="meta_device.json")
        _run_checks(result, {"adaptive_thresholds": True, "imu_sync_ms": 1})
        self.assertTrue(result.imu_sync["left_rgb"].passed)
        self.assertEqual(2500, result.imu_sync["left_rgb"].threshold_us)
        self.assertIn("2.500 ms", self.render_card([result], {"imu_sync_ms": 1}))

    def test_mixed_devices_and_parts_keep_all_effective_thresholds(self):
        results = []
        for part, threshold in (("part0001", 2501), ("part0002", 2502)):
            results.append(PartResult(name=part, path=Path(part),
                camera_device_by_role={"left_rgb": "EGO", "wrist": "WristCam-R"},
                imu_sync={"left_rgb": SyncResult(threshold_us=2505),
                          "wrist": SyncResult(threshold_us=threshold)}))
        card = self.render_card(results)
        for value in ("EGO", "WristCam-R", "2.505 ms", "2.501 ms", "2.502 ms"):
            self.assertIn(value, card)

    def test_failed_or_missing_results_do_not_claim_an_effective_threshold(self):
        failed = PartResult(name="bad", path=Path("bad"), imu_error="read failed",
                            imu_sync={"left_rgb": SyncResult(threshold_us=999000)})
        self.assertEqual("未执行", self.render_card([failed], {"imu_sync_ms": 1}))
        self.assertEqual("未执行", self.render_card([]))

    def test_fixed_threshold_comes_from_result_even_if_params_differ(self):
        result = PartResult(name="part", path=Path("part"),
                            imu_sync={"left_rgb": SyncResult(threshold_us=750)})
        self.assertIn("0.750 ms", self.render_card([result], {"imu_sync_ms": 1}))

    def test_multi_device_video_duration_shows_each_device_only_once(self):
        result = PartResult(
            name="part", path=Path("part"), multi_device=True,
            cameras={
                "ego_left": CameraData("ego_left", "EGO 左目", Path("ego.csv")),
                "umi_rgb": CameraData(
                    "umi_rgb", "UMI[BF7M96000AK] RGB", Path("rgb.csv")),
                "umi_left": CameraData(
                    "umi_left", "UMI[BF7M96000AK] 左目", Path("left.csv")),
                "umi_right": CameraData(
                    "umi_right", "UMI[BF7M96000AK] 右目", Path("right.csv")),
            },
            camera_device_by_role={
                "ego_left": "EGO",
                "umi_rgb": "UMI[BF7M96000AK]",
                "umi_left": "UMI[BF7M96000AK]",
                "umi_right": "UMI[BF7M96000AK]",
            },
            video_duration_by_role={
                "ego_left": 59.99,
                "umi_rgb": 59.99,
                "umi_left": 59.99,
                "umi_right": 59.99,
            },
        )

        summary = _video_duration_summary(result)

        self.assertEqual(
            "EGO[左目:59.99秒]；"
            "UMI[BF7M96000AK][RGB:59.99秒/左目:59.99秒/右目:59.99秒]",
            summary,
        )
        self.assertEqual(1, summary.count("UMI[BF7M96000AK]"))

    def test_multi_device_camera_drop_groups_device_once_and_uses_camera_name(self):
        result = PartResult(
            name="part", path=Path("part"), multi_device=True,
            cameras={
                "ego_left": CameraData("ego_left", "EGO 左目", Path("ego.csv")),
                "umi_rgb": CameraData(
                    "umi_rgb", "UMI[BF7M96000AK] RGB", Path("rgb.csv")),
                "umi_left": CameraData(
                    "umi_left", "UMI[BF7M96000AK] 左目", Path("left.csv")),
                "umi_right": CameraData(
                    "umi_right", "UMI[BF7M96000AK] 右目", Path("right.csv")),
            },
            camera_device_by_role={
                "ego_left": "EGO",
                "umi_rgb": "UMI[BF7M96000AK]",
                "umi_left": "UMI[BF7M96000AK]",
                "umi_right": "UMI[BF7M96000AK]",
            },
            rgb_drop={
                "ego_left": DropResult(label="EGO 左目", passed=True),
                "umi_rgb": DropResult(label="UMI[BF7M96000AK] RGB", passed=True),
                "umi_left": DropResult(
                    label="UMI[BF7M96000AK] 左目", total_lost_frames=1,
                    backstep_count=1, passed=False),
                "umi_right": DropResult(
                    label="UMI[BF7M96000AK] 右目", duplicate_count=1, passed=False),
            },
        )
        columns = ReportColumns([result])
        cells = dict(zip(columns.headers(), columns.row_cells(result)))

        self.assertNotIn("RGB丢帧", cells)
        self.assertEqual(
            "FAIL EGO[左目0]；"
            "UMI[BF7M96000AK][RGB0/左目1 倒退1/右目0 重复1]",
            cells["相机丢帧"],
        )
        self.assertEqual(1, cells["相机丢帧"].count("UMI[BF7M96000AK]"))
        self.assertTrue(self.render_parameter("相机丢帧阈值", [result]))

    def test_first_camera_record_and_real_imu_record_are_one_based(self):
        abnormal = AbnormalFrame(csv_line=2, row_index=0, value_us=4000,
                                 threshold_us=2500, ts_a=10000, ts_b=6000,
                                 b_row_index=130, b_csv_line=132)
        sync = SyncResult(total_frames=1, over_count=1, abnormal=[abnormal])
        for kind in ("imu_sync", "cam_sync", "grip_sync"):
            with self.subTest(kind=kind):
                _, headers, rows = detail_rows((kind, (sync, "left_rgb")))
                self.assertEqual(1, rows[0][0])
                peer_column = 5 if kind == "cam_sync" else 3
                self.assertEqual(131, rows[0][peer_column])
                content = _render_detail(kind, (sync, "left_rgb"))
                self.assertIn("<td>1</td>", content)
                self.assertIn("<td>131</td>", content)
        self.assertEqual(0, abnormal.row_index)
        self.assertEqual(132, abnormal.b_csv_line)

    def test_skipped_source_rows_are_not_renumbered(self):
        abnormal = AbnormalFrame(csv_line=8, row_index=6, value_us=4000,
                                 threshold_us=2500, ts_a=10000, ts_b=6000)
        _, _, rows = detail_rows([abnormal])
        self.assertEqual(7, rows[0][0])
        self.assertIn("<td>7</td>", _render_detail(None, [abnormal]))
        sync = SyncResult(abnormal=[abnormal])
        self.assertEqual("-", detail_rows(("imu_sync", (sync, "left_rgb")))[2][0][3])

    def test_other_details_use_the_same_source_row_convention(self):
        abnormal = AbnormalFrame(csv_line=8, row_index=6, value_us=4000,
                                 threshold_us=2500, ts_a=10000, ts_b=14000,
                                 lost=1, anomaly_type="丢帧", cam="left_rgb")
        drop = DropResult(abnormal=[abnormal])
        interval = IntervalResult(expected_us=2500, abnormal=[abnormal])
        alignment = RowAlignResult(abnormal=[abnormal])
        cases = [("interval", (interval, "left_rgb"), 0),
                 ("rgb_drop", [("left_rgb", drop)], 1),
                 ("imu_drop", drop, 0),
                 ("imu_drop_devices", [("EGO", drop)], 1),
                 ("grip_drop", drop, 0),
                 ("grip_drop_devices", [("EGO", drop)], 1),
                 ("row_align", (alignment, ["left_rgb"]), 0),
                 ("sei", [abnormal], 1)]
        for kind, payload, column in cases:
            with self.subTest(kind=kind):
                _, headers, rows = detail_rows((kind, payload))
                self.assertEqual(len(headers), len(rows[0]))
                self.assertEqual(7, rows[0][column])
                self.assertIn("<td>7</td>", _render_detail(kind, payload))

    def test_unknown_imu_provenance_does_not_fall_back_to_matching_index(self):
        camera = CameraData("left_rgb", "left", Path("camera.csv"), [10000], [0], 1)
        sync = check_imu_sync({"left_rgb": camera}, [6000, 6000], threshold_us=1000)["left_rgb"]
        self.assertEqual(1, sync.over_count)
        self.assertIsNone(sync.abnormal[0].b_csv_line)
        self.assertEqual("-", detail_rows(("imu_sync", (sync, "left_rgb")))[2][0][3])


if __name__ == "__main__":
    unittest.main()
