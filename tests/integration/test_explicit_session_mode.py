"""Explicit single/multi inputs, flat batches, identities and downstream isolation."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from ego_checker.data.discovery import discover_parts
from ego_checker.app.analyzer import analyze_part, run_analysis
from ego_checker.analysis.context import _cam_segment_identity
from ego_checker.reporting.outputs import generate_html


class ExplicitSessionModeTests(unittest.TestCase):
    def setUp(self):
        temporary = ROOT / 'build' / 'session_tests'
        temporary.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temporary)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def device(self, serial, uuid='', parent=None, name='Sensor', parts=(1,), group='', folder=None):
        directory = (parent or self.root) / (folder or f'{name}_{serial}_{uuid or "recording"}')
        directory.mkdir(parents=True)
        meta = {'device': {'name': name, 'serial_number': serial},
                'recording': {'uuid': uuid, 'start_time': '2026-11-04T16:00:00'},
                'session': {'recording_group_id': group}}
        (directory / 'meta_device.json').write_text(json.dumps(meta), encoding='utf-8')
        for number in parts:
            segment = directory / f'part{number:04d}'
            segment.mkdir()
            prefix = f'{name}_{serial}_part{number:04d}'
            (segment / f'{prefix}_camera_left_pts.csv').write_text(
                'timestamp_us\n1000000\n1000000\n1033333\n', encoding='utf-8')
        return directory

    def discover(self, mode='multi'):
        parts, error = discover_parts(self.root, input_mode=mode)
        self.assertEqual(error, '')
        return parts

    def test_single_is_default_and_never_calls_automatic_detector(self):
        self.device('A', 'same')
        self.device('B', 'same')
        with patch('ego_checker.data.sessions.group_explicit_sessions', side_effect=AssertionError('multi')):
            parts, error = discover_parts(self.root)
        self.assertFalse(error)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not p.get('_multi_device') for p in parts))

    def test_flat_batches_split_by_uuid_keep_unpaired_record(self):
        for uuid in ('first', 'second'):
            for serial in ('A', 'B', 'C'):
                self.device(serial, uuid)
        self.device('A', 'solo')
        parts = self.discover()
        self.assertEqual(len(parts), 3)
        self.assertEqual(sum(bool(p.get('_multi_device')) for p in parts), 2)
        self.assertEqual(len({p['name'] for p in parts}), 3)
        self.assertEqual(len({_cam_segment_identity(p)[0] for p in parts}), 3)
        solo = next(p for p in parts if not p.get('_multi_device'))
        result = analyze_part(solo)
        self.assertIn('未找到同批次', str(result.session_info))

    def test_nested_groups_do_not_cross_directory_boundaries(self):
        for folder in ('first', 'second'):
            for serial in ('A', 'B'):
                self.device(serial, parent=self.root / folder, parts=(1, 2))
        parts = self.discover()
        self.assertEqual(len(parts), 4)
        self.assertEqual(len({p['session_info']['id'] for p in parts}), 2)
        self.assertTrue(all(len(p['device_dirs']) == 2 for p in parts))
        self.assertTrue(all(not p['session_error'] for p in parts))

    def test_same_model_ownership_and_duplicate_timestamps_survive_analysis(self):
        self.device('A', 'same')
        self.device('B', 'same')
        part = self.discover()[0]
        result = analyze_part(part)
        self.assertEqual(set(result.camera_device_by_role.values()), {'Sensor[A]', 'Sensor[B]'})
        self.assertEqual(len(result.cameras), 2)
        for camera in result.cameras.values():
            self.assertEqual(camera.timestamps, [1000000, 1000000, 1033333])
            # CameraData保留读取器的零基源行；展示层另做显示转换。
            self.assertEqual(camera.rows, [0, 1, 2])

    def test_metadata_role_overrides_wrong_folder_label(self):
        self.device('A', 'same', name='EGO-D3B')
        self.device('B', 'same', name='WristCam-L', folder='WristCam-R_B')
        part = self.discover()[0]
        result = analyze_part(part)
        self.assertIn('WristCam-L', result.camera_device_by_role.values())
        self.assertIn('目录角色', str(result.session_info['warnings']))

    def test_duplicate_device_serial_is_error_before_media_analysis(self):
        self.device('A', folder='copy1')
        self.device('A', folder='copy2')
        part = self.discover()[0]
        with patch('ego_checker.app.analyzer._analyze_session', side_effect=AssertionError('read')):
            result = analyze_part(part)
        self.assertEqual(result.business_status, 'ERROR')
        self.assertIn('设备标识重复', result.error)

    def test_group_id_with_conflicting_uuids_is_error(self):
        self.device('A', 'one', group='shared')
        self.device('B', 'two', group='shared')
        result = analyze_part(self.discover()[0])
        self.assertIn('uuid冲突', result.error)

    def test_missing_id_is_not_attached_to_known_group(self):
        self.device('A', 'same')
        self.device('B', 'same')
        self.device('C')
        parts = self.discover()
        self.assertEqual(len(parts), 2)
        self.assertEqual(sum(bool(p.get('_multi_device')) for p in parts), 1)
        result = analyze_part(next(p for p in parts if not p.get('_multi_device')))
        self.assertIn('缺少会话标识', result.error)

    def test_missing_part_is_not_replaced_with_another_part(self):
        self.device('A', 'same', parts=(1, 2))
        self.device('B', 'same', parts=(1,))
        parts = self.discover()
        self.assertEqual(len(parts), 2)
        self.assertFalse(parts[0]['session_error'])
        self.assertIn('缺少设备分段', parts[1]['session_error'])
        self.assertEqual(analyze_part(parts[1]).business_status, 'ERROR')

    def test_bad_metadata_never_falls_back_to_directory_guess(self):
        a = self.device('A')
        self.device('B')
        (a / 'meta_device.json').write_text('{broken', encoding='utf-8')
        broken = next(part for part in self.discover()
                      if Path(part['path']).parent == a)
        self.assertIn('元数据读取失败', broken['session_error'])

    def test_manifest_missing_device_is_reported(self):
        a = self.device('A')
        self.device('B')
        (self.root / 'meta_session.json').write_text(json.dumps({'devices': [
            {'recording_directory': a.name}, {'recording_directory': 'missing'}]}), encoding='utf-8')
        parts = self.discover()
        self.assertTrue(any('缺少设备数据' in p['session_error'] for p in parts))

    def test_unrecognized_mode_is_rejected(self):
        parts, error = discover_parts(self.root, input_mode='auto')
        self.assertEqual(parts, [])
        self.assertIn('仅支持', error)

    def test_metadata_cache_is_per_discovery_and_does_not_hide_new_conflicts(self):
        a = self.device('A', 'same', parts=(1, 2, 3))
        self.device('B', 'same', parts=(1, 2, 3))
        calls = []
        original = Path.read_text

        def read(path, *args, **kwargs):
            calls.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, 'read_text', read):
            parts = self.discover()
        self.assertEqual(len(parts), 3)
        self.assertEqual(calls.count(a / 'meta_device.json'), 1)
        data = json.loads((a / 'meta_device.json').read_text(encoding='utf-8'))
        data['recording']['uuid'] = 'other'
        (a / 'meta_device.json').write_text(json.dumps(data), encoding='utf-8')
        parts = self.discover()
        self.assertEqual(len(parts), 6)
        self.assertFalse(any(p.get('_multi_device') for p in parts))

    def test_manifest_cannot_merge_conflicting_ids(self):
        a = self.device('A', 'first')
        b = self.device('B', 'second')
        (self.root / 'meta_session.json').write_text(json.dumps({'devices': [
            {'recording_directory': a.name}, {'recording_directory': b.name}]}), encoding='utf-8')
        result = analyze_part(self.discover()[0])
        self.assertEqual(result.business_status, 'ERROR')
        self.assertIn('uuid冲突', result.error)

    def test_same_directory_two_mcap_segments_without_numbers_are_ambiguous(self):
        from mcap.writer import Writer
        directory = self.root / 'device'
        directory.mkdir()
        for name in ('first', 'second'):
            with (directory / (name + '.mcap')).open('wb') as stream:
                writer = Writer(stream)
                writer.start()
                writer.finish()
        parts = self.discover()
        self.assertEqual(len(parts), 2)
        self.assertEqual(len({p['name'] for p in parts}), 2)
        self.assertTrue(all('多个来源组' in p['session_error'] for p in parts))

    def test_discovery_cancellation_propagates(self):
        self.device('A')
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            discover_parts(self.root, input_mode='multi', checkpoint=lambda: (_ for _ in ()).throw(RuntimeError('cancelled')))

    def test_run_analysis_and_report_keep_session_evidence_and_sources(self):
        self.device('A', 'same')
        self.device('B', 'same')
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        results, error = run_analysis(self.root, {'input_mode': 'multi'})
        self.assertFalse(error)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].multi_device)
        target = self.root / 'report.html'
        generate_html(results, target, self.root, {'input_mode': 'multi'})
        self.assertIn('用户选择多设备', target.read_text(encoding='utf-8'))
        self.assertTrue(all(p.read_bytes() == original for p, original in before.items()))

    def test_gui_only_has_two_modes_and_reset_returns_to_single(self):
        from PySide6.QtWidgets import QApplication
        from ego_checker.ui.window import MainWindow
        app = QApplication.instance() or QApplication([])
        window = MainWindow()
        try:
            self.assertEqual([window.input_mode.itemData(i) for i in range(window.input_mode.count())], ['single', 'multi'])
            window.input_mode.setCurrentIndex(1)
            self.assertEqual(window._collect_params()['input_mode'], 'multi')
            window._reset_params()
            self.assertEqual(window._collect_params()['input_mode'], 'single')
        finally:
            window.close()


if __name__ == '__main__':
    unittest.main()
