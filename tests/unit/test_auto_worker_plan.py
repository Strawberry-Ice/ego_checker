"""Automatic spawn must have enough work to amortize worker startup."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]
from ego_checker.app.parallel import MIB, worker_plan


class AutoWorkerPlanTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT/'build/auto_worker_plan_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cpu = patch('ego_checker.app.parallel.os.cpu_count', return_value=16)
        self.cpu.start()
        self.addCleanup(self.cpu.stop)
        self.enterContext(patch('ego_checker.app.parallel.available_commit_memory',
                                return_value=32768*MIB))

    def parts(self, sizes, *, mcap=False):
        parts = []
        for index, size in enumerate(sizes):
            path = self.root/f'part{index}{".mcap" if mcap else ".csv"}'
            # Only stat is used by scheduling; these are generated size fixtures, not sensor data.
            with path.open('wb') as stream:
                stream.truncate(size)
            parts.append(dict(name=f'part{index}', path=self.root,
                              **({'mcaps': [path]} if mcap else {'imu': [path]})))
        return parts

    def test_small_csv_and_mcap_inputs_remain_serial_above_old_cutoff(self):
        for mcap in (False, True):
            for sizes in ([5*MIB]*2, [MIB]*16, [32*MIB]*2, [63*MIB]*2):
                with self.subTest(mcap=mcap, sizes=sizes):
                    workers, _, reason = worker_plan(self.parts(sizes, mcap=mcap), {}, memory=32768*MIB)
                    self.assertEqual(1, workers)
                    self.assertIn('串行', reason)

    def test_auto_scales_with_distributable_work(self):
        for sizes, expected in (([64*MIB]*2, 2), ([4*MIB]*16, 1),
                                ([8*MIB]*16, 2), ([16*MIB]*16, 4), ([64*MIB]*12, 8)):
            with self.subTest(sizes=sizes):
                self.assertEqual(expected, worker_plan(self.parts(sizes), {}, memory=32768*MIB)[0])

    def test_single_large_part_does_not_pay_for_workers_with_tiny_tasks(self):
        self.assertEqual(1, worker_plan(self.parts([128*MIB]+[MIB]*7), {}, memory=32768*MIB)[0])
        self.assertEqual(1, worker_plan(self.parts([128*MIB, 32*MIB]+[MIB]*6), {}, memory=32768*MIB)[0])
        self.assertEqual(2, worker_plan(self.parts([128*MIB, 64*MIB]+[MIB]*6), {}, memory=32768*MIB)[0])
        self.assertEqual(2, worker_plan(self.parts([128*MIB]*2+[MIB]*6), {}, memory=32768*MIB)[0])

    def test_manual_choices_keep_their_existing_resource_limits_for_small_data(self):
        parts = self.parts([MIB]*8)
        for requested in (1, 2, 4, 6, 8):
            with self.subTest(requested=requested):
                self.assertEqual(requested, worker_plan(parts, {'analysis_workers': requested},
                                                       memory=32768*MIB)[0])
        self.assertEqual(2, worker_plan(parts, {'analysis_workers': 8}, memory=2048*MIB)[0])

    def test_auto_still_obeys_cpu_memory_and_full_timeline_limits(self):
        parts = self.parts([64*MIB]*8)
        with patch('ego_checker.app.parallel.os.cpu_count', return_value=2):
            self.assertEqual(2, worker_plan(parts, {}, memory=32768*MIB)[0])
        self.assertEqual(2, worker_plan(parts, {}, memory=2048*MIB)[0])
        self.assertEqual(1, worker_plan(parts, {}, memory=768*MIB)[0])
        self.assertEqual(1, worker_plan(parts, {}, memory=32768*MIB, compact=False)[0])
        with patch('ego_checker.app.parallel.available_memory', return_value=None):
            self.assertEqual(1, worker_plan(parts, {})[0])

    def test_manual_concurrency_obeys_windows_commit_headroom(self):
        parts = self.parts([64*MIB]*8)
        with patch('ego_checker.app.parallel.available_commit_memory', return_value=2048*MIB):
            self.assertEqual(2, worker_plan(parts, {'analysis_workers': 8},
                                            memory=32768*MIB)[0])
        with patch('ego_checker.app.parallel.available_commit_memory', return_value=900*MIB):
            self.assertEqual(1, worker_plan(parts, {'analysis_workers': 8},
                                            memory=32768*MIB)[0])

    def test_exact_serial_parallel_boundary_and_empty_input(self):
        for sizes, expected in (([], 1), ([128*MIB], 1), ([32*MIB]*2, 1),
                                ([64*MIB-1, 64*MIB], 1), ([64*MIB, 64*MIB], 2)):
            with self.subTest(sizes=sizes):
                self.assertEqual(expected, worker_plan(self.parts(sizes), {}, memory=32768*MIB)[0])


if __name__ == '__main__':
    unittest.main()
