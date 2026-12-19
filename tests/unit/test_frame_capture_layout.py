"""Frame-capture output layout regressions."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / "src"), str(_REPOSITORY)]

import ego_checker.media.video as video


class FrameCaptureLayoutTests(unittest.TestCase):
    def test_mp4_groups_are_nested_below_kind_then_part(self):
        with tempfile.TemporaryDirectory(prefix="frame-layout-") as temporary:
            root = Path(temporary)
            calls = []

            def capture(_source, index_groups, out_dir, prefix, log=None, timeout=600):
                calls.append((index_groups, out_dir, prefix))
                return len(index_groups)

            with patch.object(video, "_capture_role_frames", side_effect=capture):
                result = video.capture_part_frames(
                    root / "source",
                    root / "frame_dumps",
                    {},
                    [{"wrist_left": 7}],
                    oos_groups=[{
                        "name": "OOS_base_wrist_left_001",
                        "base_role": "wrist_left",
                        "timestamp_us": 123,
                        "frames": {"wrist_left": 3},
                    }],
                    video_by_role={"wrist_left": [root / "left.mp4"]},
                    part_name="part0001",
                )

            self.assertEqual(result, {
                "oos": {"wrist_left": 1},
                "synced": {"wrist_left": 1},
            })
            self.assertEqual(
                {(out_dir, tuple(sorted(index_groups)))
                 for index_groups, out_dir, _prefix in calls},
                {
                    (root / "frame_dumps" / "out_of_sync" / "part0001", (3,)),
                    (root / "frame_dumps" / "synced" / "part0001", (7,)),
                },
            )

    def test_part_name_is_a_single_safe_directory_component(self):
        root = Path("frame_dumps")
        self.assertEqual(
            video._capture_output_dir(root, "synced", "../part:0001"),
            root / "synced" / "part_0001",
        )

    def test_mcap_uses_the_same_kind_then_part_layout(self):
        with tempfile.TemporaryDirectory(prefix="mcap-frame-layout-") as temporary:
            root = Path(temporary)
            source = root / "wrist.mcap"
            source.write_bytes(b"mcap")
            calls = []

            def decode(_stream, position_groups, out_dir, prefix, log=None, timeout=600):
                calls.append((position_groups, out_dir, prefix))
                return len(position_groups)

            message = SimpleNamespace(data=b"video", log_time=100_000)
            channel = SimpleNamespace(topic="/camera/left")
            with patch.object(video, "iter_mcap_messages_file_order",
                              return_value=iter([(None, channel, message)])), \
                    patch.object(video, "parse_compressed_video",
                                 return_value={"h264_data": b"\x00\x00\x00\x01frame",
                                               "timestamp_us": 100}), \
                    patch.object(video, "extract_sei_mcap", return_value=100), \
                    patch.object(video, "_decode_mcap_positions", side_effect=decode):
                result = video.capture_mcap_frames(
                    source,
                    {"wrist_left": [100]},
                    {},
                    [{"wrist_left": 0}],
                    root / "frame_dumps",
                    oos_groups=[{
                        "name": "OOS_base_wrist_left_001",
                        "base_role": "wrist_left",
                        "timestamp_us": 100,
                        "frames": {"wrist_left": 0},
                    }],
                    role_aliases={"left_rgb": "wrist_left"},
                    part_name="part0001",
                )

            self.assertEqual(result, {
                "oos": {"wrist_left": 1},
                "synced": {"wrist_left": 1},
            })
            self.assertEqual(
                {(out_dir, tuple(sorted(position_groups)))
                 for position_groups, out_dir, _prefix in calls},
                {
                    (root / "frame_dumps" / "out_of_sync" / "part0001", (0,)),
                    (root / "frame_dumps" / "synced" / "part0001", (0,)),
                },
            )

    def test_mcap_duplicate_timestamps_keep_distinct_source_frame_positions(self):
        from array import array
        from mcap.writer import Writer

        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)

        def timestamp_field(timestamp):
            seconds, micros = divmod(timestamp, 1_000_000)
            nested = b"\x08" + varint(seconds) + b"\x10" + varint(micros * 1000)
            return b"\x0a" + varint(len(nested)) + nested

        with tempfile.TemporaryDirectory(prefix="mcap-frame-positions-") as temporary:
            root = Path(temporary)
            source = root / "source.mcap"
            for raw, timeline, expected in (
                    ([100, 100, 101], [100, 100, 101], [0, 1, 2]),
                    ([100, 99, 100], [100, 99, 100], [0, 1, 2]),
                    # 流式释放后回读的时间轴是紧凑数组，必须与列表逐元素等价。
                    ([100, 100, 101], array("q", [100, 100, 101]), [0, 1, 2]),
                    ([100, 100, 101], [100, 101, 101], None)):
                with self.subTest(raw=raw):
                    with source.open("wb") as stream:
                        writer = Writer(stream)
                        writer.start()
                        schema = writer.register_schema("foxglove.CompressedVideo", "protobuf", b"synthetic-schema")
                        channel = writer.register_channel("/camera/left", "protobuf", schema)
                        for timestamp in raw:
                            nal = (b"\0\0\0\1\x06timestamp_us="
                                   + str(timestamp).encode() + b"\x80")
                            # Real container/parser; only the image decoder is
                            # substituted. Synthetic NALs test source positions.
                            frame_id = b"camera_left_optical_frame"
                            payload = (timestamp_field(timestamp)
                                       + bytes([18, len(frame_id)]) + frame_id
                                       + bytes([26, len(nal)]) + nal + b"\x22\x04h264")
                            writer.add_message(channel, 42, payload, 42)
                        writer.finish()
                    original = source.read_bytes()
                    calls = []

                    def decode(_stream, positions, out_dir, prefix, log=None, timeout=600):
                        calls.append((out_dir.name, dict(positions)))
                        return len(positions)

                    with patch.object(video, "_decode_mcap_positions", side_effect=decode):
                        result = video.capture_mcap_frames(
                            source, {"left_rgb": timeline}, {"left_rgb": [1]},
                            [{"left_rgb": index} for index in range(len(timeline))], root / "derived")
                    if expected is None:
                        self.assertEqual(result, {"oos": {}, "synced": {}})
                        self.assertFalse(calls)
                    else:
                        self.assertEqual(result, {"oos": {"left_rgb": 1}, "synced": {"left_rgb": 3}})
                        self.assertIn(("left_rgb", {expected[1]: None}), calls)
                        self.assertIn(("synced", {position: [f"Group{index + 1}"]
                                                  for index, position in enumerate(expected)}), calls)
                    self.assertEqual(source.read_bytes(), original)

    def test_timeline_equality_accepts_compact_array_but_not_reordered(self):
        from array import array
        self.assertTrue(video._same_timeline([1, 1, 2], array("q", [1, 1, 2])))
        self.assertFalse(video._same_timeline([1, 1, 2], array("q", [1, 2, 2])))
        self.assertFalse(video._same_timeline([1, 2], array("q", [1, 2, 3])))
        self.assertFalse(video._same_timeline([], None))


if __name__ == "__main__":
    unittest.main()
