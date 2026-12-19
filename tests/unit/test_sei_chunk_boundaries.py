"""Regression coverage for ego_sdk/tools commit 2cb07c9, using synthetic data."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from pathlib import Path
import sys
import tempfile
import unittest

from ego_checker.media.video import extract_sei_timestamps, run_sei_alignment


class RawSeiExtractionTests(unittest.TestCase):
    timestamp = 1790937856238938

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "synthetic.mp4"

    def scan(self, data, chunk_size=64):
        self.path.write_bytes(data)
        return extract_sei_timestamps(self.path, chunk_size=chunk_size)

    def test_real_16mib_boundary(self):
        field = b"timestamp_us=" + str(self.timestamp).encode()
        self.path.write_bytes(b"\0" * (16 * 1024 * 1024 - len(field)) + field + b"\x80")
        self.assertEqual(extract_sei_timestamps(self.path), [self.timestamp])

    def test_every_field_split_and_overlap_position(self):
        field = b"timestamp_us=" + str(self.timestamp).encode()
        for end in range(64 - len(field) - 2, 64 + len(field) + 3):
            with self.subTest(end=end):
                data = b"\0" * (end - len(field)) + field + b"\x80" + b"\0" * 96
                self.assertEqual(self.scan(data), [self.timestamp])

    def test_valid_timestamp_widths_across_small_reads(self):
        for timestamp in (10**12, self.timestamp, 10**18 - 1):
            field = b"timestamp_us=" + str(timestamp).encode()
            for chunk_size in (1, 7, 29, 64):
                with self.subTest(timestamp=timestamp, chunk_size=chunk_size):
                    self.assertEqual(self.scan(b"\0" + field + b"\x80", chunk_size), [timestamp])

    def test_duplicates_and_regressions_preserve_order(self):
        values = [self.timestamp, self.timestamp, self.timestamp - 1, self.timestamp + 1]
        data = b"\x80".join(b"timestamp_us=" + str(v).encode() for v in values) + b"\x80"
        self.assertEqual(self.scan(data, 29), values)

    def test_prefixed_fields_are_rejected_across_boundaries(self):
        for prefix in (b"device_", b"host_", b"_", b"a", b"Z"):
            field = prefix + b"timestamp_us=" + str(self.timestamp).encode() + b"\x80"
            for start in range(28, 67):
                with self.subTest(prefix=prefix, start=start):
                    self.assertEqual(self.scan(b"\0" * start + field), [])

    def test_incomplete_tail_is_rejected(self):
        for suffix in (b"timestamp_", b"timestamp_us=", b"timestamp_us=1790937856238",
                       b"timestamp_us=1790937856238938"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.scan(b"\0" * 47 + suffix, 17), [])
        self.assertEqual(self.scan(b"timestamp_us=1790937856238938\x80"), [self.timestamp])

    def test_invalid_numbers_do_not_hide_following_valid_field(self):
        valid = b",timestamp_us=" + str(self.timestamp).encode() + b"\x80"
        for value in (b"", b"123", b"999999999999", b"1000000000000000000",
                      b"0" * 32 + str(self.timestamp).encode(), b"9" * 128):
            with self.subTest(value=value):
                self.assertEqual(self.scan(b"timestamp_us=" + value + valid, 17), [self.timestamp])

    def test_empty_and_marker_free_input(self):
        self.assertEqual(self.scan(b""), [])
        self.assertEqual(self.scan(b"\0" * 200), [])

    def test_boundary_sequence_matches_camera_csv(self):
        values = [self.timestamp, self.timestamp + 33333]
        first = b"timestamp_us=" + str(values[0]).encode()
        data = b"\0" * (64 - len(first)) + first + b"\x80timestamp_us=" + str(values[1]).encode() + b"\x80"
        self.assertEqual(self.scan(data), values)

    def test_alignment_saves_timestamp_at_real_boundary(self):
        field = b"timestamp_us=" + str(self.timestamp).encode()
        video = Path(self.directory.name) / "part0_camera_left.mp4"
        video.write_bytes(b"\0" * (16 * 1024 * 1024 - len(field)) + field + b"\x80")
        results = run_sei_alignment(video.parent, {"left_rgb": [self.timestamp]},
                                    video.parent / "sei_output")
        self.assertTrue(results["left_rgb"]["pass"])
        self.assertEqual(results["left_rgb"]["sei_count"], 1)
        self.assertEqual(results["left_rgb"]["sei_ts"], [self.timestamp])
        saved = Path(results["left_rgb"]["csv_saved"])
        self.assertIn(str(self.timestamp), saved.read_text())


if __name__ == "__main__":
    unittest.main()
