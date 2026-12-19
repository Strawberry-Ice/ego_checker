"""Report parameter-card regressions for per-device IMU drop thresholds."""
from pathlib import Path
import sys
import tempfile
import unittest


_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / "src"), str(_REPOSITORY)]

from ego_checker.domain.models import DropResult, PartResult
from ego_checker.reporting.outputs import generate_html


class ReportImuDropThresholdTests(unittest.TestCase):
    def _render(self, result):
        with tempfile.TemporaryDirectory(prefix="imu-threshold-report-") as temporary:
            root = Path(temporary)
            path = generate_html(
                [result], root / "report.html", root,
                {"imu_drop_mult": 1.5},
            )
            return path.read_text(encoding="utf-8")

    def test_equal_device_thresholds_use_actual_drop_results_not_merged_timeline(self):
        result = PartResult(
            name="part0001",
            path=Path("session"),
            multi_device=True,
            # Three interleaved 1 kHz streams look like a faster merged stream.
            imu=[0, 500, 1000, 1500],
            imu_drop_by_device={
                "WristCam-L": DropResult(threshold_us=1500, passed=True),
                "WristCam-R": DropResult(threshold_us=1500, passed=True),
                "EGO": DropResult(threshold_us=1500, passed=True),
            },
        )

        html = self._render(result)

        self.assertIn("1.500 ms（各设备）", html)
        self.assertNotIn("0.750 ms", html)

    def test_different_device_thresholds_are_labeled_separately(self):
        result = PartResult(
            name="part0001",
            path=Path("session"),
            multi_device=True,
            imu=[0, 500, 1000],
            imu_drop_by_device={
                "EGO": DropResult(threshold_us=1500, passed=True),
                "WristCam-L": DropResult(threshold_us=3000, passed=True),
            },
        )

        html = self._render(result)

        self.assertIn("EGO 1.500 ms；WristCam-L 3.000 ms", html)
        self.assertNotIn("0.750 ms", html)

    def test_grip_drop_threshold_uses_per_device_actual_results(self):
        result = PartResult(
            name="part0001",
            path=Path("session"),
            multi_device=True,
            grip_drop_by_device={
                "UMI-F-3-L": DropResult(threshold_us=60000, passed=True),
                "UMI-F-3-R": DropResult(threshold_us=60000, passed=True),
            },
            grip_drop=DropResult(threshold_us=50000, passed=True),
        )

        html = self._render(result)

        self.assertIn("夹爪丢帧阈值</div><div class='v'>60.000 ms（各设备）", html)
        self.assertNotIn("夹爪丢帧阈值</div><div class='v'>50.000 ms", html)

    def test_grip_drop_threshold_uses_combined_result_without_devices(self):
        result = PartResult(
            name="part0001",
            path=Path("session"),
            grip_drop=DropResult(threshold_us=30000, passed=True),
        )

        html = self._render(result)

        self.assertIn("夹爪丢帧阈值</div><div class='v'>30.000 ms", html)


if __name__ == "__main__":
    unittest.main()
