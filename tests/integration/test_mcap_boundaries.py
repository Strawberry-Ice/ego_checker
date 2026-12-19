"""Synthetic MCAP messages exercise real extraction and boundary reporting."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]
from mcap.writer import Writer
from ego_checker.app.analyzer import analyze_part
from ego_checker.analysis.boundaries import analyze_boundaries
from ego_checker.reporting.boundaries import render_boundary_section
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message, blob, number


class McapBoundaryTests(unittest.TestCase):
    base = 1_700_000_000_000_000

    def setUp(self):
        scratch = ROOT/'build'/'mcap_boundary_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def part(self, n, *, camera_gap=16667, imu_gap=1000, channel_shift=False,
             fps=60, missing_gyro=False, duplicate_topic=False, multi=False, depth_only=False,
             serial='SN', bad_camera=False, multi_camera=False, camera_tail=None):
        directory = self.root/f'part{n:04d}'
        directory.mkdir(exist_ok=True)
        path = directory/f'EGO_{serial}_part{n:04d}.mcap'
        profiles = {'depth': {'fps': fps, 'file': path.name}, 'imu': {'sample_rate_hz': 1000}}
        if multi_camera:
            profiles['color_left'] = {'fps': 30, 'file': path.name}
        (directory/f'meta_EGO_{serial}.json').write_text(json.dumps({'streams': profiles}), encoding='utf-8')
        camera_start = self.base if n == 1 else self.base + 16667 + camera_gap
        imu_start = self.base if n == 1 else self.base + 1000 + imu_gap
        with path.open('wb') as stream:
            writer = Writer(stream)
            writer.start()
            if channel_shift:
                writer.register_channel('/unused', 'protobuf', 0)
            schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            camera = writer.register_channel('/camera/depth', 'protobuf', schema)
            left = writer.register_channel('/camera/left', 'protobuf', schema) if multi_camera else None
            imu_schema = writer.register_schema('sensors.Imu', 'protobuf', b'')
            accel = writer.register_channel('/imu/accel', 'protobuf', imu_schema)
            gyro = writer.register_channel('/imu/gyro', 'protobuf', imu_schema)
            other_camera = writer.register_channel('/camera/depth', 'protobuf', schema) if duplicate_topic else None
            for i in range(2):
                packet = b'' if bad_camera and i == 1 else raw_image_message(camera_start+i*16667)
                writer.add_message(camera, 999-i, packet, 998-i, sequence=99)
                if left:
                    writer.add_message(left, 999-i, raw_image_message(
                        self.base+(n-1)*66666+i*33333, frame_id=b'camera_left'), 998-i)
                if other_camera:
                    writer.add_message(other_camera, 999-i, raw_image_message(camera_start+i*16667), 998-i)
                seconds, micros = divmod(imu_start+i*1000, 1_000_000)
                packet = blob(1, number(1, seconds) + number(2, micros*1000))
                writer.add_message(accel, 999-i, packet, 998-i)
                if not missing_gyro:
                    writer.add_message(gyro, 999-i, packet, 998-i)
            if camera_tail is not None:
                writer.add_message(camera, 123, raw_image_message(camera_tail), 122)
            writer.finish()
        part = dict(name=directory.name, path=directory, cameras={}, imu=[], extra={}, mcap=path)
        if depth_only:
            part.update(mcap=None, cameras={'depth': [path]})
        if multi:
            part.update(_multi_device=True, mcaps=[path], mcap=None)
        return part

    def analyze(self, parts):
        return [analyze_part(part) for part in parts]

    def test_full_extraction_reused_with_channel_message_positions(self):
        parts = [self.part(1), self.part(2, channel_shift=True)]
        originals = {p['mcap']: p['mcap'].read_bytes() for p in parts}
        results = self.analyze(parts)
        self.assertTrue(all(not r.error for r in results))
        with (patch('ego_checker.analysis.boundaries._read_edges', side_effect=AssertionError('no reread')),
              patch('ego_checker.data.mcap.iter_mcap_messages_file_order', side_effect=AssertionError('no MCAP scan'))):
            rows = analyze_boundaries(parts, results)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['结论'] == 'PASS' for row in rows), rows)
        self.assertEqual({row['数据类别'] for row in rows}, {'相机', 'IMU'})
        for row in rows:
            self.assertEqual(row['前末数据行'], '-')
            self.assertIn('通道消息序号=2', row['前源记录'])
            self.assertIn('通道消息序号=1', row['后源记录'])
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})
        self.assertIn('通道消息序号', render_boundary_section(rows))

    def test_gap_and_overlap_use_independent_stream_periods(self):
        parts = [self.part(1), self.part(2, camera_gap=33334, imu_gap=0)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        camera = next(row for row in rows if row['数据类别'] == '相机')
        self.assertEqual(camera['结论'], 'FAIL')
        self.assertAlmostEqual(camera['理论周期ms'], 1000/60)
        self.assertEqual(camera['估算缺失数'], 1)
        self.assertTrue(all(row['结论'] == 'REVIEW' for row in rows if row['数据类别'] == 'IMU'))

    def test_multi_device_entry_retains_mcap_stream_evidence(self):
        parts = [self.part(1, multi=True), self.part(2, multi=True)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['结论'] == 'PASS' for row in rows), rows)

    def test_depth_camera_entry_keeps_first_scan_endpoints(self):
        parts = [self.part(1, depth_only=True), self.part(2, depth_only=True)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['结论'], 'PASS')
        self.assertIn('/camera/depth', rows[0]['前源记录'])

    def test_absent_channel_does_not_borrow_another_imu_stream(self):
        parts = [self.part(1), self.part(2, missing_gyro=True)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        gyro = next(row for row in rows if '/imu/gyro' in row['传感器类型'])
        self.assertEqual(gyro['结论'], 'UNVERIFIED')
        self.assertEqual(gyro['后首时间戳us'], '-')
        self.assertTrue(all(row['结论'] == 'PASS' for row in rows if row is not gyro))

    def test_duplicate_topic_channels_are_ambiguous(self):
        parts = [self.part(1), self.part(2, duplicate_topic=True)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        camera = next(row for row in rows if row['数据类别'] == '相机')
        self.assertEqual(camera['结论'], 'UNVERIFIED')
        self.assertIn('来源不唯一', camera['说明'])

    def test_missing_or_different_fps_is_unverified(self):
        for fps in (None, 30):
            with self.subTest(fps=fps):
                parts = [self.part(1), self.part(2, fps=fps)]
                rows = analyze_boundaries(parts, self.analyze(parts))
                camera = next(row for row in rows if row['数据类别'] == '相机')
                self.assertEqual(camera['结论'], 'UNVERIFIED')
                self.assertTrue(all(row['结论'] == 'PASS' for row in rows if row['数据类别'] == 'IMU'))

    def test_container_changed_after_extraction_invalidates_endpoints(self):
        parts = [self.part(1), self.part(2)]
        results = self.analyze(parts)
        with parts[0]['mcap'].open('ab') as stream:
            stream.write(b'changed fixture')
        rows = analyze_boundaries(parts, results)
        self.assertTrue(all(row['结论'] == 'ERROR' for row in rows))
        self.assertTrue(all('发生变化' in row['说明'] for row in rows))

    def test_unfinished_container_never_publishes_prefix(self):
        parts = [self.part(1), self.part(2)]
        path = parts[1]['mcap']
        path.write_bytes(path.read_bytes()[:-8])
        results = self.analyze(parts)
        rows = analyze_boundaries(parts, results)
        self.assertTrue(all(row['结论'] == 'ERROR' for row in rows))
        self.assertNotIn(str(path), results[1].source_read_audits)

    def test_no_result_and_stopped_report_do_not_scan_container(self):
        parts = [self.part(1), self.part(2)]
        with patch('ego_checker.data.mcap.iter_mcap_messages_file_order', side_effect=AssertionError('no scan')):
            rows = analyze_boundaries(parts, None)
            self.assertTrue(all(row['结论'] == 'UNVERIFIED' for row in rows))
        results = self.analyze(parts)
        with patch('ego_checker.analysis.boundaries._result_edges', side_effect=AssertionError('stopped')):
            rows = analyze_boundaries(parts, results, run_notice='用户停止')
        self.assertTrue(all(row['结论'] == 'UNVERIFIED' for row in rows))

    def test_cancellation_is_propagated(self):
        from ego_checker.runtime.control import AnalysisStopped
        parts = [self.part(1), self.part(2)]
        results = self.analyze(parts)
        def cancel():
            raise AnalysisStopped()
        with self.assertRaises(AnalysisStopped):
            analyze_boundaries(parts, results, checkpoint=cancel)

    def test_two_devices_with_equal_timestamps_remain_separate(self):
        parts = []
        for n in (1, 2):
            first = self.part(n)
            second = self.part(n, serial='OTHER')
            parts.append(dict(first, mcap=None, mcaps=[first['mcap'], second['mcap']], _multi_device=True))
        rows = analyze_boundaries(parts, self.analyze(parts))
        self.assertEqual(len(rows), 6)
        self.assertEqual(len({row['设备'] for row in rows}), 2)
        self.assertTrue(all(row['结论'] == 'PASS' for row in rows), rows)
        for row in rows:
            self.assertEqual('OTHER' in row['前源文件'], 'OTHER' in row['后源文件'])

    def test_invalid_camera_message_is_never_a_valid_boundary(self):
        parts = [self.part(1), self.part(2, bad_camera=True)]
        results = self.analyze(parts)
        rows = analyze_boundaries(parts, results)
        self.assertTrue(all(row['结论'] != 'PASS' for row in rows if row['数据类别'] == '相机'))

    def test_concurrent_reports_do_not_mutate_cached_endpoints(self):
        from concurrent.futures import ThreadPoolExecutor
        parts = [self.part(1), self.part(2)]
        results = self.analyze(parts)
        before = json.dumps([r.source_read_audits for r in results], sort_keys=True)
        with ThreadPoolExecutor(max_workers=2) as executor:
            runs = list(executor.map(lambda _: analyze_boundaries(parts, results), range(2)))
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(before, json.dumps([r.source_read_audits for r in results], sort_keys=True))

    def test_each_camera_uses_its_own_profile_in_shared_container(self):
        parts = [self.part(1, multi_camera=True), self.part(2, multi_camera=True)]
        rows = analyze_boundaries(parts, self.analyze(parts))
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['结论'] == 'PASS' for row in rows), rows)
        cameras = [row for row in rows if row['数据类别'] == '相机']
        self.assertEqual({row['理论周期ms'] for row in cameras}, {1000/60, 1000/30})

    def test_last_arrival_is_used_even_when_it_moves_backwards(self):
        parts = [self.part(1, camera_tail=self.base+500), self.part(2)]
        results = self.analyze(parts)
        rows = analyze_boundaries(parts, results)
        camera = next(row for row in rows if row['数据类别'] == '相机')
        self.assertEqual(camera['前末时间戳us'], self.base+500)
        self.assertIn('通道消息序号=3', camera['前源记录'])
        self.assertEqual(camera['边界间隔ms'], 32.834)
        self.assertEqual(camera['结论'], 'FAIL')
        self.assertEqual(results[0].rgb_drop['depth'].backstep_count, 1)


    def test_duplicate_part_names_in_one_directory_still_pair_by_index(self):
        """单设备模式同一目录可产出多个同名分段：按索引配对，边界不得因重名失效."""
        parts = []
        for n in (1, 2):
            base = self.part(n)
            for serial in ('A', 'B', 'C'):
                clone = dict(base)
                clone['name'] = f'part{n:04d}'
                clone['path'] = self.root/f'part{n:04d}'
                source = base['mcap']
                target = source.with_name(f'DEV{serial}_{source.name}')
                if not target.exists():
                    target.write_bytes(source.read_bytes())
                clone['mcap'] = target
                parts.append(clone)
        results = self.analyze(parts)
        self.assertTrue(all(not r.error for r in results), [r.error for r in results])
        rows = analyze_boundaries(parts, results)
        self.assertTrue(rows, '重复分段名不得导致跨段边界完全没有数据')
        self.assertFalse(any('缺少唯一的本次分段分析结果' in row['说明'] for row in rows),
                         [row['说明'] for row in rows if row['说明']])

    def test_duplicate_name_without_index_correspondence_stays_unverified(self):
        """结果数量与分段数不一致时不按索引配对，保持 UNVERIFIED 不猜造."""
        parts = [self.part(1), self.part(2)]
        only = analyze_part(parts[0])
        rows = analyze_boundaries(parts, [only])
        self.assertTrue(rows)
        self.assertTrue(all(row['结论'] in ('UNVERIFIED', 'ERROR', 'PASS', 'REVIEW')
                            for row in rows))
        self.assertTrue(any('缺少唯一的本次分段分析结果' in row['说明'] for row in rows),
                        '配对不足时必须如实标 UNVERIFIED')


if __name__ == '__main__':
    unittest.main()
