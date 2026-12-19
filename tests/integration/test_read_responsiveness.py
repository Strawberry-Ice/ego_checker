"""Bounded discovery and cooperative cancellation using real temporary inputs."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
from mcap.writer import Writer
from ego_checker.app.workflow import AnalysisTask, _AnalysisStopped
from ego_checker.data.discovery import discover_parts
from ego_checker.data.sessions import SessionIndex
from ego_checker.data.csv_readers import read_imu_timestamps, read_csv_timestamps, _read_frames_csv
from ego_checker.data.mcap import extract_mcap_sensor_timestamps, extract_depth_timestamps
from tests.unit.test_mcap_camera_identity import packet, BASE


class ReadResponsivenessTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'read_responsiveness_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def video(self):
        path = self.root / 'video.mcap'
        with path.open('wb') as f:
            writer = Writer(f)
            writer.start()
            schema = writer.register_schema('foxglove.CompressedVideo', 'protobuf', b'')
            channel = writer.register_channel('/camera/left', 'protobuf', schema)
            for i in range(300):
                writer.add_message(channel, 123, packet(b'camera_left', timestamp=BASE + i), 456)
            writer.finish()
        return path

    def test_directory_cycle_is_reported_without_repeated_traversal(self):
        link = self.root / 'again'
        try:
            os.symlink(self.root, link, target_is_directory=True)
            self.addCleanup(link.unlink)
        except OSError:
            if os.name != 'nt':
                raise
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(self.root)],
                                    capture_output=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stderr)
            self.addCleanup(link.rmdir)
        calls = 0
        def checkpoint():
            nonlocal calls
            calls += 1
            if calls > 100:
                raise RuntimeError('directory traversal did not terminate')
        parts, error = discover_parts(self.root, checkpoint=checkpoint)
        self.assertEqual([], parts)
        self.assertIn('目录重复引用', error)
        self.assertIn('again', error)

    def test_scan_permission_failure_has_source_and_explicit_reason(self):
        with patch('os.scandir', side_effect=PermissionError('injected access denied')):
            parts, error = discover_parts(self.root)
        self.assertEqual([], parts)
        self.assertIn(str(self.root), error)
        self.assertIn('injected access denied', error)

    def test_owner_outside_input_root_cannot_loop_at_drive_root(self):
        index = SessionIndex(self.root / 'input')
        calls = 0
        def no_metadata(_):
            nonlocal calls
            calls += 1
            if calls > 10:
                raise RuntimeError('owner search did not terminate')
            return [], []
        with patch.object(index, 'meta', side_effect=no_metadata):
            with self.assertRaisesRegex(ValueError, '范围'):
                index.owner({'path': self.root / 'outside'})

    def test_gui_propagates_scan_cancellation(self):
        stopped, failed, done = [], [], []
        task = AnalysisTask(self.root, self.root / 'report', {}, {},
                            log=lambda _: None, progress=lambda *a: None,
                            done=lambda *a: done.append(a), failed=failed.append,
                            stopped=lambda: stopped.append(True))
        def scan(root, input_mode, *, checkpoint=None, layout_mode='separate',
                 pairing_level='meta', private_key=None):
            self.assertTrue(callable(checkpoint))
            task.stop()
            checkpoint()
        with patch('ego_checker.app.workflow.fc.discover_parts', side_effect=scan):
            task.run()
        self.assertFalse(failed)
        self.assertEqual([True], stopped)
        self.assertEqual(1, len(done))
        self.assertIn('目录扫描未完成', Path(done[0][2]).read_text(encoding='utf-8'))

    def test_unfinished_mcap_is_rejected_before_decompressing_messages(self):
        path = self.video()
        path.write_bytes(path.read_bytes()[:-8])
        with patch('ego_checker.data.mcap.iter_mcap_messages_file_order') as messages:
            with self.assertRaisesRegex(OSError, '未完整收尾'):
                extract_mcap_sensor_timestamps(path)
            self.assertEqual(0, messages.call_count)
            _, _, error = extract_depth_timestamps(path)
            self.assertIn('未完整收尾', error)
            self.assertEqual(0, messages.call_count)

    def test_mcap_cancellation_is_not_retried_or_converted_to_source_error(self):
        path = self.video()
        for read in (extract_mcap_sensor_timestamps, extract_depth_timestamps):
            calls = 0
            def checkpoint():
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise _AnalysisStopped()
            with self.subTest(read=read.__name__):
                with self.assertRaises(_AnalysisStopped):
                    read(path, checkpoint=checkpoint)
                self.assertEqual(2, calls)

    def test_large_csv_can_stop_during_first_read(self):
        path = self.root / 'source_imu.csv'
        path.write_text('timestamp_us,x,y,z,type\n' + ''.join(
            f'{BASE+i},0,0,0,gyro\n' for i in range(5000)), encoding='utf-8')
        for read in (read_imu_timestamps, read_csv_timestamps):
            calls = 0
            def checkpoint():
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise _AnalysisStopped()
            with self.subTest(read=read.__name__):
                with self.assertRaises(_AnalysisStopped):
                    read(path, checkpoint=checkpoint)
                self.assertEqual(2, calls)

    def test_frames_and_audio_readers_propagate_stop(self):
        from ego_checker.app.audio import analyze_csv, analyze_mcap
        frames = self.root / 'left_frames.csv'
        frames.write_text('device_timestamp_us,drop_reason\n' + ''.join(
            f'{BASE+i},\n' for i in range(5000)), encoding='utf-8')
        audio = self.root / 'audio_pts.csv'
        audio.write_text('timestamp_us\n' + ''.join(f'{BASE+i}\n' for i in range(5000)), encoding='utf-8')
        for read, path in ((_read_frames_csv, frames), (analyze_csv, audio), (analyze_mcap, self.video())):
            calls = 0
            def checkpoint():
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise _AnalysisStopped()
            with self.subTest(read=read.__name__):
                with self.assertRaises(_AnalysisStopped):
                    read(path, checkpoint=checkpoint)
                self.assertEqual(2, calls)

    def test_stop_in_mcap_part_is_not_swallowed_by_analyzer(self):
        from ego_checker.app.analyzer import analyze_part
        path = self.video()
        part = dict(name='part0001', path=self.root, mcap=path, cameras={}, imu=[], extra={})
        def checkpoint():
            raise _AnalysisStopped()
        with self.assertRaises(_AnalysisStopped):
            analyze_part(part, {'_read_checkpoint': checkpoint})
