"""截帧范围参数与 Part 选择回归测试。"""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest


_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / "src"), str(_REPOSITORY)]

from ego_checker.app.options import select_capture_part_indexes


class CapturePartSelectionTests(unittest.TestCase):
    def test_default_random_picker_keeps_ends_and_prefers_unsynced_middle(self):
        passing = SimpleNamespace(over_count=0, abnormal=[])
        failing = SimpleNamespace(over_count=1, abnormal=[object()])
        results = [
            SimpleNamespace(error="", cam_sync={"left": passing}),
            SimpleNamespace(error="", cam_sync={"left": passing}),
            SimpleNamespace(error="", cam_sync={"left": failing}),
            SimpleNamespace(error="", cam_sync={"left": passing}),
            SimpleNamespace(error="", cam_sync={"left": passing}),
        ]

        selected = select_capture_part_indexes(results, 3)

        self.assertEqual(selected, [0, 2, 4])


if __name__ == "__main__":
    unittest.main()
