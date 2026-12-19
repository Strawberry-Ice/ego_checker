"""Batch paths retain scalar integer semantics and original event positions."""
from pathlib import Path
import random
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.timing import check_imu_drop, check_imu_sync
from ego_checker.analysis.vectorized import gap_events, nearest_indexes, safe_int64
from ego_checker.domain.numeric import _nearest_idx
from ego_checker.domain.models import CameraData


class VectorizedTimingTests(unittest.TestCase):
    def test_nearest_preserves_duplicate_indexes_ties_and_unsorted_queries(self):
        rng = random.Random(20261116)
        for _ in range(120):
            values = sorted(rng.choices(range(-10000, 10000, 100), k=80))
            queries = rng.choices(range(-11000, 11000, 50), k=60)
            self.assertEqual([_nearest_idx(values, q) for q in queries],
                             nearest_indexes(safe_int64(values), queries))
        self.assertEqual([1, 3, 0], nearest_indexes(safe_int64([100, 200, 200, 300]), [150, 250, 100]))

    def test_large_integers_and_fractional_inputs_use_scalar_fallback(self):
        for values in ([10**25, 10**25 + 1000], [-(2**62)-1, 1], [0.1, 1.5]):
            self.assertIsNone(safe_int64(values))
        base = 10**25
        camera = CameraData('left', 'left', Path('camera.csv'), [base+500], [7])
        result = check_imu_sync({'left': camera}, [base, base+1000], threshold_us=100)['left']
        self.assertEqual(base+1000, result.abnormal[0].ts_b)
        self.assertEqual(7, result.abnormal[0].row_index)

    def test_gap_events_match_scalar_rounding_threshold_and_positions(self):
        rng = random.Random(20261117)
        for _ in range(150):
            values = [1794643882000000]
            for _ in range(120):
                values.append(values[-1] + rng.choice([-2000, 0, 500, 1000, 1500, 1663, 2500, 3500]))
            expected = rng.choice([1000.0, 1000000.0/999, 1000000.0/1015])
            threshold = expected * rng.choice([1.0, 1.5, 2.0])
            gaps, backsteps, duplicates = [], [], []
            for i, (a, b) in enumerate(zip(values, values[1:])):
                interval = b-a
                if interval < 0:
                    backsteps.append((i, interval))
                elif interval == 0:
                    duplicates.append((i, 0))
                else:
                    lost = round(interval/max(1.0, expected))-1
                    if interval >= threshold and lost >= 1:
                        gaps.append((i, interval, lost))
            self.assertEqual((gaps, backsteps, duplicates), gap_events(values, expected, threshold, True))

    def test_python_large_integer_gap_and_duplicate_retention(self):
        base = 10**25
        result = check_imu_drop([base, base, base+1000, base+3500, base+3000],
                                frequency_hz=1000, detect_duplicates=True)
        self.assertEqual(5, result.total_frames)
        self.assertEqual(1, result.total_lost_frames)  # Python round(2.5) == 2.
        self.assertEqual(1, result.duplicate_count)
        self.assertEqual(1, result.backstep_count)
        self.assertEqual([0, 2, 3], [event.row_index for event in result.abnormal])


if __name__ == '__main__':
    unittest.main()
