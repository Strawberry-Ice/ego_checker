"""不同步帧分组：同一锚点时间戳的跨相机记录只生成一组."""
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / "src"), str(_REPOSITORY)]

from ego_checker.analysis.timing import check_cam_sync, _cam_sync_by_pairs
from ego_checker.domain.models import AbnormalFrame, CameraData
from ego_checker.media.video import make_oos_groups, _role_index_groups


def _camera(role, timestamps):
    return CameraData(
        role=role,
        label=role,
        file=Path(f"{role}.csv"),
        timestamps=list(timestamps),
        rows=list(range(len(timestamps))),
        n_rows=len(timestamps),
    )


def _timelines(cams):
    return {role: camera.timestamps for role, camera in cams.items()}


def _frames(group, role):
    values = group["frames"].get(role)
    if isinstance(values, int):
        return [values]
    return list(values or [])


class OosGroupDedupeTests(unittest.TestCase):
    def test_mirrored_base_records_become_one_group(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 10_000, 30_000, 40_000])),
            ("right_rgb", _camera("right_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
        ])
        sync = check_cam_sync(cams, threshold_us=1_000)

        groups = make_oos_groups(sync, _timelines(cams))

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["timestamp_us"], 20_000)
        self.assertEqual(_frames(group, "left_rgb"), [2])
        self.assertEqual(_frames(group, "right_rgb"), [2])
        self.assertEqual(group["base_role"], "right_rgb")

    def test_three_camera_same_moment_becomes_one_group(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 10_000, 30_000, 40_000])),
            ("right_rgb", _camera("right_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
            ("up_rgb", _camera("up_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
        ])
        sync = check_cam_sync(cams, threshold_us=1_000)

        groups = make_oos_groups(sync, _timelines(cams))

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["timestamp_us"], 20_000)
        self.assertEqual(_frames(group, "left_rgb"), [2])
        self.assertEqual(_frames(group, "right_rgb"), [2])
        self.assertEqual(_frames(group, "up_rgb"), [2])

    def test_pair_mode_event_recorded_on_peers_becomes_one_group(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 10_000, 30_000, 40_000])),
            ("right_rgb", _camera("right_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
            ("up_rgb", _camera("up_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
        ])
        sync = _cam_sync_by_pairs(cams, [
            ("left_rgb", "right_rgb", 1_000),
            ("left_rgb", "up_rgb", 1_000),
            ("right_rgb", "up_rgb", 1_000),
        ])
        self.assertEqual(len(sync["left_rgb"].abnormal), 0)
        self.assertTrue(sync["right_rgb"].abnormal)
        self.assertTrue(sync["up_rgb"].abnormal)

        groups = make_oos_groups(sync, _timelines(cams))

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["timestamp_us"], 20_000)
        self.assertEqual(_frames(group, "left_rgb"), [2])
        self.assertEqual(_frames(group, "right_rgb"), [2])
        self.assertEqual(_frames(group, "up_rgb"), [2])

    def test_group_limit_counts_deduped_events(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 10_000, 30_000, 40_000])),
            ("right_rgb", _camera("right_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
            ("up_rgb", _camera("up_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
        ])
        sync = check_cam_sync(cams, threshold_us=1_000)

        groups = make_oos_groups(sync, _timelines(cams), max_groups=2)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["timestamp_us"], 20_000)

    def test_context_peer_falls_back_to_base_timestamp(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 40_000])),
            ("right_rgb", _camera("right_rgb", [21_000])),
        ])
        sync = _cam_sync_by_pairs(
            cams,
            [("left_rgb", "right_rgb", 1_000)],
            ctx_pool={"left_rgb": [20_000]},
            directed=False,
        )
        self.assertIsNone(sync["right_rgb"].abnormal[0].b_row_index)

        groups = make_oos_groups(sync, _timelines(cams))

        self.assertEqual([group["timestamp_us"] for group in groups], [0, 21_000])
        self.assertNotIn(20_000, [group["timestamp_us"] for group in groups])

    def test_duplicate_timestamps_keep_all_frames_in_one_group(self):
        records = [
            AbnormalFrame(
                csv_line=2, row_index=0, value_us=1_000, threshold_us=1_000,
                ts_a=10_000, ts_b=10_000,
                b_role="right_rgb", b_row_index=0,
            ),
            AbnormalFrame(
                csv_line=3, row_index=1, value_us=1_000, threshold_us=1_000,
                ts_a=10_000, ts_b=10_000,
                b_role="right_rgb", b_row_index=0,
            ),
        ]
        sync = {"left_rgb": SimpleNamespace(abnormal=records)}
        timelines = {"left_rgb": [10_000, 10_000], "right_rgb": [10_000]}

        groups = make_oos_groups(sync, timelines)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["timestamp_us"], 10_000)
        self.assertEqual(_frames(groups[0], "left_rgb"), [0, 1])
        self.assertEqual(_frames(groups[0], "right_rgb"), [0])

    def test_groups_are_ordered_by_anchor(self):
        cams = OrderedDict([
            ("left_rgb", _camera("left_rgb", [0, 10_000, 20_000, 30_000, 40_000])),
            ("right_rgb", _camera("right_rgb", [0, 10_000, 25_000, 30_000, 40_000])),
        ])
        sync = check_cam_sync(cams, threshold_us=1_000)

        groups = make_oos_groups(sync, _timelines(cams))

        self.assertEqual([group["timestamp_us"] for group in groups], [20_000, 25_000])

    def test_identical_frame_sets_merge_to_earliest_anchor(self):
        records = [
            AbnormalFrame(
                csv_line=2, row_index=0, value_us=30, threshold_us=1_000,
                ts_a=1_030, ts_b=1_000,
                b_role="left_rgb", b_row_index=0,
            ),
            AbnormalFrame(
                csv_line=2, row_index=0, value_us=5, threshold_us=1_000,
                ts_a=1_030, ts_b=1_025,
                b_role="right_rgb", b_row_index=0,
            ),
            AbnormalFrame(
                csv_line=2, row_index=0, value_us=30, threshold_us=1_000,
                ts_a=1_000, ts_b=1_030,
                b_role="color_rgb", b_row_index=0,
            ),
            AbnormalFrame(
                csv_line=2, row_index=0, value_us=5, threshold_us=1_000,
                ts_a=1_025, ts_b=1_030,
                b_role="color_rgb", b_row_index=0,
            ),
        ]
        sync = {
            "color_rgb": SimpleNamespace(abnormal=records[:2]),
            "left_rgb": SimpleNamespace(abnormal=[records[2]]),
            "right_rgb": SimpleNamespace(abnormal=[records[3]]),
        }
        timelines = {
            "color_rgb": [1_030],
            "left_rgb": [1_000],
            "right_rgb": [1_025],
        }

        groups = make_oos_groups(sync, timelines)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["timestamp_us"], 1_000)
        for role in timelines:
            self.assertEqual(_frames(groups[0], role), [0])

    def test_role_index_groups_accepts_int_and_frame_lists(self):
        groups = [
            {"name": "g1", "frames": {"left_rgb": [1, 2]}},
            {"name": "g2", "frames": {"left_rgb": 2}},
            {"name": "g2", "frames": {"left_rgb": [2]}},
        ]

        self.assertEqual(
            _role_index_groups(groups, "left_rgb"),
            {1: ["g1"], 2: ["g1", "g2"]},
        )


if __name__ == "__main__":
    unittest.main()