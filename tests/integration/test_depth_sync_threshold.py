"""One fixed depth threshold must govern both directed groups and context."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from tests.integration import test_depth_sync_option as fixtures
from ego_checker.app.analyzer import analyze_part
from ego_checker.analysis.context import apply_cam_segment_context
from ego_checker.analysis.timing import _cam_sync_pair_groups
from ego_checker.reporting.outputs import generate_html


class DepthSyncThresholdTests(unittest.TestCase):
    setUp = fixtures.DepthSyncOptionTests.setUp
    part = fixtures.DepthSyncOptionTests.part

    def assert_threshold(self, result, expected_us):
        for group in ('depth', 'depth_rgb'):
            for sync in result.cam_sync_groups.get(group, {}).values():
                self.assertEqual(expected_us, sync.threshold_us)
        for sync in result.cam_sync_groups['fisheye'].values():
            self.assertEqual(1000, sync.threshold_us)

    def test_fixed_input_is_shared_by_both_depth_groups(self):
        result = analyze_part(self.part(depth_offset=6000),
                              {'depth_sync_ms': 7, 'cam_sync_ms': 1})
        self.assert_threshold(result, 7000)
        self.assertTrue(result.checks['cam_sync_group_depth'])
        self.assertTrue(result.checks['cam_sync_group_depth_rgb'])

    def test_both_groups_fail_at_exact_fixed_threshold(self):
        for offset, expected in ((2999, True), (3000, False), (3001, False)):
            with self.subTest(offset=offset):
                result = analyze_part(self.part(depth_offset=offset), {'depth_sync_ms': 3})
                self.assert_threshold(result, 3000)
                self.assertEqual(expected, result.checks['cam_sync_group_depth'])
                self.assertEqual(expected, result.checks['cam_sync_group_depth_rgb'])

    def test_decimal_threshold_preserves_microsecond_boundary_and_details(self):
        result = analyze_part(self.part(depth_offset=2345), {'depth_sync_ms': 2.345})
        self.assert_threshold(result, 2345)
        for group in ('depth', 'depth_rgb'):
            self.assertFalse(result.checks['cam_sync_group_' + group])
            for sync in result.cam_sync_groups[group].values():
                self.assertIn('(2.345ms)', sync.detail)
                self.assertEqual({2345}, {frame.threshold_us for frame in sync.abnormal})

    def test_invalid_fixed_thresholds_are_rejected_in_core(self):
        result = analyze_part(self.part())
        for value in (0, -1, float('nan'), float('inf'), 0.0005, 1000001):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _cam_sync_pair_groups(result.cameras, depth_sync_ms=value)

    def test_smallest_supported_threshold_is_strict(self):
        result = analyze_part(self.part(depth_offset=1), {'depth_sync_ms': 0.001})
        self.assert_threshold(result, 1)
        self.assertFalse(result.checks['cam_sync_group_depth'])
        self.assertFalse(result.checks['cam_sync_group_depth_rgb'])

    def test_adaptive_mode_uses_product_threshold_instead_of_fixed_input(self):
        result = analyze_part(self.part(depth_offset=6000),
                              {'adaptive_thresholds': True, 'depth_sync_ms': 7})
        self.assert_threshold(result, 5000)
        self.assertFalse(result.checks['cam_sync_group_depth'])
        self.assertFalse(result.checks['cam_sync_group_depth_rgb'])

    def test_disabled_depth_keeps_custom_threshold_for_depth_rgb(self):
        result = analyze_part(self.part(depth_offset=6000),
                              {'depth_sync': False, 'depth_sync_ms': 7})
        self.assertNotIn('depth', result.cam_sync_groups)
        self.assert_threshold(result, 7000)
        self.assertTrue(result.checks['cam_sync_group_depth_rgb'])
        self.assertEqual(36, result.cam_sync['depth_rgb'].matched_frames)

    def test_partial_depth_inputs_also_use_the_shared_threshold(self):
        for role in ('depth', 'depth_rgb'):
            with self.subTest(role=role):
                result = analyze_part(self.part(depth_offset=6000,
                    roles=('left_rgb', 'right_rgb', 'up_rgb', role)), {'depth_sync_ms': 7})
                self.assertEqual(7000, result.cam_sync[role].threshold_us)
                self.assertTrue(result.checks['cam_sync_group_' + role])
                self.assert_threshold(result, 7000)

    def test_context_keeps_the_threshold_recorded_for_the_run(self):
        parts = [self.part(i, depth_offset=6000) for i in range(2)]
        results = [analyze_part(part, {'depth_sync_ms': 7}) for part in parts]
        apply_cam_segment_context(parts, results)
        for result in results:
            self.assert_threshold(result, 7000)
            self.assertTrue(result.checks['cam_sync_group_depth'])
            self.assertTrue(result.checks['cam_sync_group_depth_rgb'])

    def test_context_nearest_neighbor_obeys_the_same_strict_limit(self):
        parts = [self.part(i) for i in range(2)]
        base = 1_700_000_000_000_000
        for part, indexes, offset in zip(parts, (range(11), range(11, 24)), (0, 4000)):
            part['cameras']['right_rgb'][0].write_text(
                'timestamp_us\n' + ''.join(f'{base + i * 33333 + offset}\n' for i in indexes),
                encoding='utf-8')
        results = [analyze_part(part, {'depth_sync_ms': 3}) for part in parts]
        apply_cam_segment_context(parts, results, {'depth_sync_ms': 9})
        self.assert_threshold(results[0], 3000)
        self.assertFalse(results[0].checks['cam_sync_group_depth'])
        self.assertFalse(results[0].checks['cam_sync_group_depth_rgb'])

    def test_report_uses_effective_threshold_and_not_stale_params(self):
        result = analyze_part(self.part(), {'depth_sync_ms': 3})
        path = generate_html([result], self.root / 'report.html', self.root, {'depth_sync_ms': 9})
        content = path.read_text(encoding='utf-8')
        self.assertIn('深度同步共用阈值', content)
        self.assertIn('3.000 ms', content)
        self.assertNotIn('9.000 ms', content)

    def test_report_retains_different_thresholds_across_parts(self):
        results = [analyze_part(self.part(i), {'depth_sync_ms': limit})
                   for i, limit in enumerate((3, 7))]
        path = generate_html(results, self.root / 'mixed.html', self.root)
        content = path.read_text(encoding='utf-8')
        self.assertIn('3.000 ms', content)
        self.assertIn('7.000 ms', content)
        self.assertIn('按Part实际值', content)


if __name__ == '__main__':
    unittest.main()
