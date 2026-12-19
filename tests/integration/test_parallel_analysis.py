"""Exercise real spawned readers, IPC, boundary compensation and cancellation."""
from pathlib import Path
import multiprocessing
import pickle
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]

from ego_checker.app import analyzer
from ego_checker.app.parallel import AnalysisWorkerError, PartAnalyzer, worker_plan, MIB, _worker_main
from ego_checker.app.workflow import AnalysisTask
from ego_checker.domain.audio import AudioEvidence
from ego_checker.domain.models import PartResult
from ego_checker.reporting.boundaries import collect_boundary_rows
from ego_checker.reporting.columns import ReportColumns
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.runtime.worker_group import WorkerGroup, start_worker_group
from tests.fixtures.recording_fixture import create_recording_fixture


def external_probe_worker(gate, directory):
    """A real external media-probe substitute, owned by the worker group."""
    start_worker_group()
    gate.wait()
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], **options)
    pending = Path(directory)/'probe.pending'
    pending.write_text(str(child.pid), encoding='ascii')
    pending.replace(Path(directory)/'probe.pid')
    child.wait()


def invalid_control_handle_worker(connection, paused, stopped, diagnostic_path):
    """Close a real child-side semaphore handle; retain the production checkpoint."""
    import _winapi
    class FaultConnection:
        def recv(self):
            job = connection.recv()
            if job is not None:
                # Close after imports/journal creation, so no open file can reuse the handle.
                _winapi.CloseHandle(paused._flag._semlock.handle)
            return job

        def __getattr__(self, name):
            return getattr(connection, name)
    _worker_main(FaultConnection(), paused, stopped, diagnostic_path)


class ParallelAnalysisTests(unittest.TestCase):
    def setUp(self):
        # These small fixtures exercise real spawn even on a busy development host.
        # Admission policy is tested separately with explicit CPU/memory boundaries.
        self.enterContext(patch('ego_checker.app.parallel.available_memory', return_value=16384*MIB))
        self.enterContext(patch('ego_checker.app.parallel.available_commit_memory', return_value=16384*MIB))
        self.enterContext(patch('ego_checker.app.parallel.os.cpu_count', return_value=8))
        scratch = ROOT/'build/parallel_analysis_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = create_recording_fixture(self.root/'recording', include_drops=True)
        self.parts, error = analyzer.discover_parts(self.data)
        self.assertFalse(error)
        self.assertGreaterEqual(len(self.parts), 2)
        self.processes_before = {p.pid for p in multiprocessing.active_children()}

    def assert_no_children(self):
        self.assertEqual(self.processes_before, {p.pid for p in multiprocessing.active_children()})

    def test_real_serial_and_parallel_reports_and_boundaries_agree(self):
        def run(workers):
            results, error = analyzer.run_analysis(self.data, {'analysis_workers': workers}, log=lambda _: None)
            self.assertFalse(error)
            cols = ReportColumns(results)
            return results, cols.headers(), [cols.row_cells(r) for r in results], collect_boundary_rows(results, self.data, {}, parts=self.parts)
        serial, parallel = run(1), run(2)
        self.assertEqual(serial[1:], parallel[1:])
        self.assertEqual([r.name for r in serial[0]], [r.name for r in parallel[0]])
        self.assertEqual([r.business_status for r in serial[0]], [r.business_status for r in parallel[0]])
        self.assert_no_children()

    def test_auto_small_csv_skips_spawn_and_preserves_results_in_public_and_gui_entries(self):
        import hashlib
        for part in self.parts:
            path = Path(part['imu'][0])
            lines = path.read_text(encoding='utf-8').splitlines()
            path.write_text(lines[0]+',payload\n'+''.join(
                line+','+'x'*2500+'\n' for line in lines[1:]), encoding='utf-8')
        inputs = [path for path in self.data.rglob('*') if path.is_file()]
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs}
        self.assertGreater(sum(path.stat().st_size for path in inputs), 8*MIB)

        def output(results):
            columns = ReportColumns(results)
            return columns.headers(), [columns.row_cells(r) for r in results], collect_boundary_rows(
                results, self.data, {}, parts=self.parts)

        baseline, error = analyzer.run_analysis(self.data, {'analysis_workers': 1}, log=lambda _: None)
        self.assertFalse(error)
        logs, done, failures = [], [], []
        # Guard the actual spawn entry, rather than simulating a serial analysis result.
        with patch('multiprocessing.process.BaseProcess.start', side_effect=AssertionError('unexpected spawn')):
            automatic, error = analyzer.run_analysis(self.data, {'analysis_workers': 0}, log=logs.append)
            self.assertFalse(error)
            self.assertEqual(output(baseline), output(automatic))
            task = AnalysisTask(self.data, self.root/'auto-reports', {'analysis_workers': 0}, {},
                log=logs.append, progress=lambda *a: None, done=lambda *a: done.append(a),
                failed=failures.append, stopped=lambda: None)
            task.run()
        self.assertFalse(failures)
        self.assertEqual(1, len(done))
        self.assertEqual(output(baseline), output(done[0][0]))
        self.assertEqual(1, len(list((self.root/'auto-reports').glob('*.html'))))
        self.assertTrue(any('实际进程数=1' in line for line in logs))
        self.assertFalse(any('spawn_begin' in line for line in logs))
        self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs})
        self.assert_no_children()

    def test_worker_window_is_bounded_even_before_consumption(self):
        parts = (self.parts*8)[:12]
        with PartAnalyzer(parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part) as batch:
            for index in range(len(parts)):
                self.assertLessEqual(batch._submitted-batch._consumed, batch.workers)
                result = batch.get(index)
                self.assertEqual(parts[index]['name'], result.name)
                self.assertTrue(result._data_released)
        self.assert_no_children()

    def test_parallel_dispatch_and_result_callbacks_track_all_active_parts(self):
        parts = self.parts[:2]
        started, ready = [], []
        with PartAnalyzer(
                parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part,
                part_started=started.append,
                part_ready=lambda index, result: ready.append((index, result.name))) as batch:
            self.assertEqual(2, batch.workers)
            self.assertEqual([0, 1], started)
            results = [batch.get(index) for index in range(2)]
        self.assertEqual({(result_index, parts[result_index]['name'])
                          for result_index in range(2)}, set(ready))
        self.assertEqual([part['name'] for part in parts],
                         [result.name for result in results])
        self.assert_no_children()

    def test_six_and_eight_real_workers_preserve_results_and_bounded_window(self):
        parts = (self.parts * 5)[:10]

        def run(workers):
            results = []
            with patch('ego_checker.app.parallel.os.cpu_count', return_value=8), \
                    patch('ego_checker.app.parallel.available_memory', return_value=16*1024*MIB):
                with PartAnalyzer(parts, {'analysis_workers': workers}, analyze=analyzer.analyze_part) as batch:
                    self.assertEqual(workers, batch.workers)
                    self.assertEqual(workers if workers > 1 else 0, len(batch._slots))
                    for index in range(len(parts)):
                        self.assertLessEqual(batch._submitted-batch._consumed, workers)
                        result = batch.get(index)
                        analyzer.extract_boundary_samples(result)
                        analyzer.release_part_data(result)
                        results.append(result)
            self.assert_no_children()
            return results

        baseline = run(1)
        for workers in (6, 8):
            with self.subTest(workers=workers):
                self.assertEqual(baseline, run(workers))

    def test_eight_workers_pause_stop_and_cleanup(self):
        with patch('ego_checker.app.parallel.os.cpu_count', return_value=8), \
                patch('ego_checker.app.parallel.available_memory', return_value=16*1024*MIB):
            with PartAnalyzer(self.parts*4, {'analysis_workers': 8}, analyze=analyzer.analyze_part) as batch:
                self.assertEqual(8, len(batch._slots))
                batch.pause()
                self.assertTrue(batch._paused.is_set())
                batch.resume()
                self.assertEqual(self.parts[0]['name'], batch.get(0).name)
                batch.stop()
                with self.assertRaises(AnalysisStopped):
                    batch.get(1)
        self.assert_no_children()

    def test_high_concurrency_obeys_cpu_memory_task_and_mode_limits(self):
        parts = [dict(path=self.root, imu=[])]*12
        with patch('ego_checker.app.parallel._source_bytes', return_value=64*MIB), \
                patch('ego_checker.app.parallel.os.cpu_count', return_value=16):
            for requested in (0, 6, 8):
                with self.subTest(requested=requested):
                    self.assertEqual(requested or 8, worker_plan(parts, {'analysis_workers': requested}, memory=16384*MIB)[0])
                    self.assertEqual(4, worker_plan(parts, {'analysis_workers': requested}, memory=4096*MIB)[0])
                    self.assertEqual(1, worker_plan(parts, {'analysis_workers': requested}, memory=1100*MIB)[0])
                    self.assertEqual(2, worker_plan(parts[:2], {'analysis_workers': requested}, memory=16384*MIB)[0])
                    self.assertEqual(1, worker_plan(parts, {'analysis_workers': requested}, compact=False, memory=16384*MIB)[0])
            with patch('ego_checker.app.parallel.os.cpu_count', return_value=4):
                self.assertEqual(4, worker_plan(parts, {'analysis_workers': 8}, memory=16384*MIB)[0])
            self.assertEqual(8, worker_plan(parts, {'analysis_workers': 8}, memory=6656*MIB)[0])
        with patch('ego_checker.app.parallel._source_bytes', return_value=0):
            self.assertEqual(1, worker_plan(parts, {}, memory=16384*MIB)[0])

    def test_eight_workers_throttle_admission_and_recover_from_memory_pressure(self):
        parts = self.parts * 6
        with patch('ego_checker.app.parallel.os.cpu_count', return_value=8), \
                patch('ego_checker.app.parallel.available_memory', return_value=16384*MIB) as memory:
            batch = PartAnalyzer(parts, {'analysis_workers': 8}, analyze=analyzer.analyze_part)
            memory.return_value = 512*MIB
            with batch:
                self.assertEqual(8, len(batch._slots))
                self.assertEqual(1, batch._submitted)
                self.assertEqual(parts[0]['name'], batch.get(0).name)
                self.assertLessEqual(sum(slot['index'] is not None for slot in batch._slots), 1)
                memory.return_value = 16384*MIB
                for index in range(1, len(parts)):
                    self.assertEqual(parts[index]['name'], batch.get(index).name)
                    self.assertLessEqual(batch._submitted-batch._consumed, 8)
                    if index == 1:
                        self.assertEqual(8, batch._submitted-batch._consumed)
        self.assert_no_children()

    def test_pause_resume_stop_and_clean_restart(self):
        with PartAnalyzer(self.parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part) as batch:
            batch.pause()
            time.sleep(0.2)
            self.assertTrue(batch._paused.is_set())
            batch.resume()
            self.assertEqual(self.parts[0]['name'], batch.get(0).name)
            batch.stop()
            with self.assertRaises(AnalysisStopped):
                batch.get(1)
        self.assert_no_children()
        results, error = analyzer.run_analysis(self.data, {'analysis_workers': 2}, log=lambda _: None)
        self.assertFalse(error)
        self.assertEqual(len(self.parts), len(results))
        self.assert_no_children()

    def test_real_worker_death_is_not_silently_retried(self):
        with PartAnalyzer(self.parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part) as batch:
            batch._slots[0]['process'].terminate()
            batch._slots[0]['process'].join(3)
            with self.assertRaises(AnalysisWorkerError):
                batch.get(0)
        self.assert_no_children()

    def test_child_journals_record_identity_tasks_and_clean_shutdown(self):
        logs = []
        parent_log = self.root/'analysis_probe.log'
        with patch('ego_checker.app.parallel.available_memory', return_value=16384*MIB), \
             patch('ego_checker.app.parallel.os.cpu_count', return_value=8), \
             PartAnalyzer(self.parts*4, {'analysis_workers': 4}, analyze=analyzer.analyze_part,
                          log=logs.append, diagnostic_log=parent_log) as batch:
            pids = {slot['process'].pid for slot in batch._slots}
            for index in range(len(self.parts)*4):
                batch.get(index)
        journals = list(self.root.glob('parallel_*.log'))
        self.assertEqual(4, len(journals))
        seen = set()
        for path in journals:
            text = path.read_text(encoding='utf-8-sig')
            for marker in ('worker_started', 'worker_ready', 'task_started',
                           'task_finished', 'worker_exit', 'diagnostic_revision', 'paused.flag'):
                self.assertIn(marker, text)
            import json
            header = json.loads(text.splitlines()[0].split('[并发诊断] ', 1)[1])
            seen.add(header['pid'])
            self.assertEqual(os.getpid(), header['ppid'])
            if os.name == 'nt':
                self.assertTrue(header['controls']['paused.flag']['valid'])
                self.assertEqual('Semaphore', header['controls']['paused.flag']['object_type'])
        self.assertEqual(pids, seen)
        self.assertTrue(any('worker_reclaimed' in line for line in logs))
        self.assert_no_children()

    @unittest.skipUnless(os.name == 'nt', 'Windows semaphore fault injection')
    def test_invalid_control_handle_preserves_original_error_in_parent_and_child_logs(self):
        logs = []
        parent_log = self.root/'analysis_invalid_handle.log'
        with patch('ego_checker.app.parallel._worker_main', invalid_control_handle_worker), \
             patch('ego_checker.app.parallel.available_memory', return_value=16384*MIB), \
             patch('ego_checker.app.parallel.os.cpu_count', return_value=8):
            with self.assertRaises(AnalysisWorkerError) as failure:
                with PartAnalyzer(self.parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part,
                                  log=logs.append, diagnostic_log=parent_log) as batch:
                    batch.get(0)
        self.assertIn('致命异常', str(failure.exception))
        parent = '\n'.join(logs)
        for marker in ('control_error', 'paused.is_set', 'worker_fatal', '"winerror": 6',
                       'Traceback', str(self.parts[0]['name'])):
            self.assertIn(marker, parent)
        self.assertNotIn('[分段异常]', parent)
        journals = list(self.root.glob('parallel_*.log'))
        self.assertTrue(journals)
        retained = '\n'.join(path.read_text(encoding='utf-8-sig') for path in journals)
        self.assertIn('"valid": false', retained)
        self.assertIn('worker_fatal', retained)
        self.assertIn('paused.is_set', retained)
        self.assert_no_children()

    def test_persistent_diagnostic_log_failure_still_reclaims_workers(self):
        def log(message):
            if 'worker_ready' in message or 'pool_closing' in message:
                raise OSError('injected diagnostic disk failure')
        with self.assertRaises(AnalysisWorkerError):
            with PartAnalyzer(self.parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part,
                              log=log) as batch:
                batch.get(0)
        self.assert_no_children()

    def test_child_timeout_cleans_processes(self):
        with self.assertRaises(TimeoutError):
            with PartAnalyzer(self.parts, {'analysis_workers': 2, 'analysis_timeout_s': 0.000001},
                              analyze=analyzer.analyze_part) as batch:
                batch.get(0)
        self.assert_no_children()

    def test_gui_worker_uses_parallel_path_and_emits_one_report(self):
        from ego_checker.runtime.parallel_diagnostics import resident_memory_bytes

        logs, done, failures = [], [], []
        samples = []

        def sample(pids):
            samples.append((pids, resident_memory_bytes(pids)))

        task = AnalysisTask(self.data, self.root/'reports', {'analysis_workers': 2}, {},
                            log=logs.append, progress=lambda *a: None, done=lambda *a: done.append(a),
                            failed=failures.append, stopped=lambda: None, execution_mode=sample)
        task.run()
        self.assertFalse(failures)
        self.assertEqual(1, len(done))
        self.assertEqual(len(self.parts), len(done[0][0]))
        self.assertTrue(any('实际进程数=2' in line for line in logs), logs)
        self.assertEqual([2, 0], [len(pids) for pids, _ in samples])
        if os.name == 'nt' or sys.platform.startswith('linux'):
            self.assertGreater(samples[0][1], samples[1][1])
            self.assertGreater(samples[1][1], 0)
        self.assertEqual(1, len(list((self.root/'reports').glob('*.html'))))
        self.assert_no_children()

    def test_gui_parallel_lifecycle_emits_all_active_parts_before_results(self):
        events, done, failures = [], [], []
        task = AnalysisTask(
            self.data, self.root/'live-parallel-reports',
            {'analysis_workers': 2}, {},
            log=lambda _message: None, progress=lambda *args: None,
            done=lambda *args: done.append(args), failed=failures.append,
            stopped=lambda: None,
            parts_discovered=lambda names: events.append(('discovered', names)),
            part_started=lambda index, name: events.append(('started', index, name)),
            part_updated=lambda index, result: events.append(
                ('updated', index, result.name, result.business_status)))
        task.run()

        self.assertFalse(failures)
        self.assertEqual(1, len(done))
        self.assertEqual(('discovered', [part['name'] for part in self.parts]), events[0])
        started = [event for event in events if event[0] == 'started']
        self.assertEqual([(index, part['name'])
                          for index, part in enumerate(self.parts)],
                         [(event[1], event[2]) for event in started])
        first_update = next(index for index, event in enumerate(events)
                            if event[0] == 'updated')
        self.assertTrue(all(events.index(event) < first_update for event in started))
        latest = {}
        for event in events:
            if event[0] == 'updated':
                latest[event[1]] = event[2], event[3]
        self.assertEqual([result.name for result in done[0][0]],
                         [latest[index][0] for index in range(len(self.parts))])
        self.assertEqual([result.business_status for result in done[0][0]],
                         [latest[index][1] for index in range(len(self.parts))])
        self.assert_no_children()

    def test_sei_analysis_uses_parallel_workers_and_matches_serial(self):
        def run(workers):
            logs, done, failures = [], [], []
            task = AnalysisTask(
                self.data, self.root/f'sei-{workers}', {'analysis_workers': workers},
                {'sei_align': True}, log=logs.append, progress=lambda *a: None,
                done=lambda *a: done.append(a), failed=failures.append, stopped=lambda: None)
            task.run()
            self.assertFalse(failures)
            self.assertEqual(1, len(done))
            return logs, done[0][0]

        serial_logs, serial = run(1)
        parallel_logs, parallel = run(2)
        self.assertTrue(any('实际进程数=1' in line for line in serial_logs))
        self.assertTrue(any('实际进程数=2' in line for line in parallel_logs))
        serial_columns, parallel_columns = ReportColumns(serial), ReportColumns(parallel)
        self.assertEqual(serial_columns.headers(), parallel_columns.headers())
        self.assertEqual([serial_columns.row_cells(result) for result in serial],
                         [parallel_columns.row_cells(result) for result in parallel])
        self.assertEqual([result.checks for result in serial],
                         [result.checks for result in parallel])

    def test_frame_capture_option_keeps_full_timeline_analysis_serial(self):
        logs, done, failures = [], [], []
        task = AnalysisTask(self.data, self.root/'capture_synced', {'analysis_workers': 2},
                            {'capture_synced': True}, log=logs.append,
                            progress=lambda *a: None, done=lambda *a: done.append(a),
                            failed=failures.append, stopped=lambda: None)
        task.run()
        self.assertFalse(failures)
        self.assertEqual(1, len(done))
        self.assertTrue(any('实际进程数=1' in line for line in logs))
        self.assert_no_children()

    def test_releasing_twice_preserves_audio_flags_and_boundary_samples(self):
        evidence = AudioEvidence('audio.csv')
        evidence.timestamps, evidence.sizes, evidence.source_rows = [1000, 2000], [4, 4], [2, 3]
        result = PartResult('part', self.root, audio_evidence=[evidence])
        analyzer.extract_boundary_samples(result)
        analyzer.release_part_data(result)
        frozen = pickle.dumps(result)
        analyzer.extract_boundary_samples(result)
        analyzer.release_part_data(result)
        self.assertEqual(frozen, pickle.dumps(result))
        self.assertTrue(evidence.had_sizes and evidence.had_timestamps)
        self.assertEqual(2, evidence.retained_packets)

    def test_pickle_keeps_edge_query_event_identity_and_compensation(self):
        from ego_checker.analysis.timing import check_imu_sync
        from ego_checker.analysis.sync_edges import retry_edges
        from ego_checker.domain.models import CameraData
        cameras = {'left': CameraData('left', 'left', Path('left.csv'), [50, 1050, 2050], [0, 1, 2])}
        original = check_imu_sync(cameras, [1000, 2000], threshold_us=100)['left']
        copied = pickle.loads(pickle.dumps(original, protocol=5))
        self.assertIs(copied.edge_queries[0].event, copied.abnormal[0])
        candidates = {'previous': {'imu': [(0, 9)]}, 'next': {'imu': [(2100, 10)]}}
        self.assertEqual(retry_edges(original, candidates), retry_edges(copied, candidates))

    def test_corrupt_source_keeps_error_without_partial_imu(self):
        source = self.parts[0]['imu'][0]
        with Path(source).open('a', encoding='utf-8') as stream:
            stream.write('invalid,record\n')
        def read(workers):
            results, error = analyzer.run_analysis(self.data, {'analysis_workers': workers}, log=lambda _: None)
            self.assertFalse(error)
            return [(r.business_status, r.imu_error, r.imu_sync, r.imu_drop) for r in results]
        self.assertEqual(read(1), read(2))
        self.assert_no_children()

    def test_gui_stop_during_parallel_read_generates_partial_report(self):
        done, stopped, failures = [], [], []
        task = None
        def log(message):
            if '读取开始' in message:
                task.stop()
        task = AnalysisTask(self.data, self.root/'stopped', {'analysis_workers': 2}, {},
                            log=log, progress=lambda *a: None, done=lambda *a: done.append(a),
                            failed=failures.append, stopped=lambda: stopped.append(True))
        task.run()
        self.assertFalse(failures)
        self.assertEqual([True], stopped)
        self.assertEqual(1, len(done))
        self.assertTrue(any('用户停止' in r.error for r in done[0][0]))
        self.assert_no_children()

    def test_memory_and_media_options_limit_workers(self):
        large = [dict(path=self.root, imu=[])]*10
        with patch('ego_checker.app.parallel._source_bytes', return_value=64*MIB):
            self.assertEqual(1, worker_plan(large, {'analysis_workers': 4}, memory=1100*MIB)[0])
            self.assertEqual(4, worker_plan(large, {'analysis_workers': 4}, memory=8192*MIB)[0])
            self.assertEqual(1, worker_plan(large, {'analysis_workers': 4}, compact=False, memory=8192*MIB)[0])
        for value in (-1, 3, 7, 9, True, '2', 2.0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker_plan(large, {'analysis_workers': value})

    def test_log_failure_stops_dispatch_without_publishing_a_fake_result(self):
        def log(message):
            if '读取开始' in message:
                raise OSError('injected full log disk')
        with self.assertRaises(AnalysisWorkerError):
            with PartAnalyzer(self.parts, {'analysis_workers': 2}, analyze=analyzer.analyze_part, log=log) as batch:
                batch.get(0)
        self.assert_no_children()

    @unittest.skipUnless(os.name == 'nt', 'Windows job-object ownership')
    def test_worker_crash_closes_owned_external_probe(self):
        import ctypes
        from ctypes import wintypes
        context = multiprocessing.get_context('spawn')
        gate = context.Event()
        worker = context.Process(target=external_probe_worker, args=(gate, str(self.root)))
        worker.start()
        group = WorkerGroup(worker)
        handle = None
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        try:
            gate.set()
            deadline = time.monotonic()+10
            while not (self.root/'probe.pid').exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((self.root/'probe.pid').exists())
            pid = int((self.root/'probe.pid').read_text(encoding='ascii'))
            handle = api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
            self.assertTrue(handle)
            worker.terminate()
            worker.join(3)
            group.close()
            self.assertEqual(0, api.WaitForSingleObject(handle, 3000))
        finally:
            group.close()
            if worker.is_alive():
                worker.terminate()
            worker.join(3)
            worker.close()
            if handle:
                api.CloseHandle(handle)
        self.assert_no_children()


if __name__ == '__main__':
    multiprocessing.freeze_support()
    unittest.main()
