"""V0.0.9 与目标仓库边界校验、报告和任务控制的集成回归。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from pathlib import Path
import os
import json
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import ego_checker.app.api as core
import ego_checker.reporting.outputs as report


class V009MergeTests(unittest.TestCase):
    base = 1790952400014073

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def segment(self, number, camera, streams, mcap=False):
        files = {}
        imus = []
        mcaps = []
        for device, role in (('EGO', 'left_rgb'), ('WristCam-L', 'wrist_left')):
            directory = self.root/device/f'part{number:04d}'
            directory.mkdir(parents=True)
            cam = directory/f'{device}_SN_camera_left_part{number:04d}_pts.csv'
            imu = directory/f'{device}_SN_imu_part{number:04d}.csv'
            cap = directory/f'{device}_SN_part{number:04d}.mcap'
            files[role] = [cap if mcap else cam]
            if mcap:
                mcaps.append(cap)
            else:
                imus.append(imu)
        part = dict(name=f'part{number:04d}', path=self.root, cameras=files,
                    imu=imus, mcaps=mcaps, mcap=mcaps[0] if mcaps else None,
                    _multi_device=True)
        cameras={role:core.CameraData(role,role,paths[0],list(camera),list(range(len(camera))),len(camera))
                 for role,paths in files.items()}
        result=core.PartResult(part['name'],self.root,cameras=cameras,
                               imu=sorted(set(t for ts in streams.values() for t in ts)),
                               imu_by_device={k:list(v) for k,v in streams.items()},
                               imu_frequency_hz_by_device={
                                   'EGO': 1000, 'WristCam-L': 1000},
                               imu_frequency_source_by_device={
                                   'EGO': 'fixture meta_EGO.json',
                                   'WristCam-L': 'fixture meta_WristCam-L.json'},
                               multi_device=True,
                               camera_device_by_role={
                                   'left_rgb': 'EGO', 'wrist_left': 'WristCam-L'})
        core._run_checks(result,{})
        return part,result

    def pair(self,mcap=False,gapped_wrist=False):
        b=self.base
        left={'EGO':range(b-67029,b-28,1000),
              'WristCam-L':range(b-67059,b-(4058 if gapped_wrist else 58),1000)}
        right={'EGO':range(b+1017,b+35000,1000),
               'WristCam-L':range(b+1100,b+35100,1000)}
        p0,r0=self.segment(64,[b-66666,b-33333],left,mcap)
        p1,r1=self.segment(65,[b,b+33333],right,mcap)
        return [p0,p1],[r0,r1]

    def test_multidevice_context_keeps_each_clock_and_stored_samples(self):
        parts,results=self.pair()
        before=list(results[1].imu)
        original_drop=dict(results[1].imu_drop_by_device)
        self.assertFalse(results[1].imu_sync['left_rgb'].passed)
        core.apply_imu_segment_context(parts,results)
        current=results[1]
        self.assertEqual(set(current.imu_sync_context),{'EGO','WristCam-L'})
        self.assertTrue(current.imu_sync['left_rgb'].passed)
        self.assertEqual(current.imu,before)
        self.assertEqual(current.imu_drop_by_device,original_drop)
        self.assertEqual(current.imu_sync_context['EGO']['previous'].timestamp_us,self.base-29)
        self.assertEqual(current.imu_sync_context['WristCam-L']['previous'].timestamp_us,self.base-59)
        core.apply_imu_segment_context(parts[1:],results[1:])
        self.assertEqual(current.imu_sync_context,{})
        self.assertFalse(current.imu_sync['left_rgb'].passed)

    def test_gap_on_one_device_does_not_supply_that_devices_context(self):
        parts,results=self.pair(gapped_wrist=True)
        core.apply_imu_segment_context(parts,results)
        self.assertIn('EGO',results[1].imu_sync_context)
        self.assertNotIn('WristCam-L',results[1].imu_sync_context)

    def test_multidevice_context_does_not_borrow_the_only_remaining_imu(self):
        parts, results = self.pair()
        for result in results:
            result.imu_by_device.pop('WristCam-L')
            result.imu = list(result.imu_by_device['EGO'])
            core._run_checks(result, {})

        core.apply_imu_segment_context(parts, results)

        self.assertNotIn('wrist_left', results[1].imu_sync)
        self.assertNotIn('WristCam-L', results[1].imu_sync_context)

    def test_multidevice_mcap_uses_existing_strict_boundary_matching(self):
        parts,results=self.pair(mcap=True)
        core.apply_imu_segment_context(parts,results)
        self.assertEqual(set(results[1].imu_sync_context),{'EGO','WristCam-L'})
        self.assertTrue(results[1].imu_sync['left_rgb'].passed)
        self.assertEqual(results[1].imu_sync_context['EGO']['previous'].source.suffix,'.mcap')

    def test_multidevice_context_has_consistent_csv_html_and_detail_columns(self):
        parts,results=self.pair()
        core.apply_imu_segment_context(parts,results)
        columns=report.ReportColumns(results)
        for r in results:
            self.assertEqual(len(columns.headers()),len(columns.row_cells(r)))
            self.assertEqual(len(columns.headers()),len(columns.row_details(r)))
        imu_index=next(i for i, header in enumerate(columns.headers()) if header.startswith('IMU与'))
        detail=next(block for block in report.detail_blocks(columns.row_details(results[1])[imu_index])
                    if block[0]=='跨段样本来源')
        self.assertIn('设备',detail[1])
        self.assertEqual({row[0] for row in detail[2]},{'EGO'})
        self.assertTrue(all(len(row)==len(detail[1]) for row in detail[2]))
        wrist_index=columns.headers().index('IMU与左腕带同步')
        wrist_detail=next(
            block for block in report.detail_blocks(columns.row_details(results[1])[wrist_index])
            if block[0]=='跨段样本来源')
        self.assertEqual({row[0] for row in wrist_detail[2]},{'WristCam-L'})
        text=report.generate_html(results,self.root/'report.html',self.root).read_text(encoding='utf-8')
        self.assertIn('WristCam-L',text)
        self.assertIn('跨段样本来源',text)
        self.assertIn('相机时间戳(µs)',text)
        self.assertIn('IMU时间戳(µs)',text)
        self.assertNotIn('IMU同步跨段参考',text)
        self.assertIn('part0064',text)

    def test_absent_camera_imu_column_has_no_cross_segment_detail(self):
        parts, results = self.pair()
        core.apply_imu_segment_context(parts, results)
        color = core.CameraData(
            'color_rgb', 'RGB', self.root/'color.csv',
            [self.base, self.base+33333], [0, 1], 2)
        color_result = core.PartResult(
            name='color_part', path=self.root, cameras={'color_rgb': color})
        columns = report.ReportColumns([*results, color_result])
        rgb_index = columns.headers().index('IMU与RGB同步')

        self.assertEqual(columns.row_cells(results[1])[rgb_index], '-')
        self.assertIsNone(columns.row_details(results[1])[rgb_index])

    def test_adaptive_threshold_survives_boundary_recomputation(self):
        b=self.base
        path=self.root/'camera.csv'
        cam=core.CameraData('left_rgb','left',path,[b,b+33333],[0,1],2)
        result=core.PartResult('unsegmented',self.root,cameras={'left_rgb':cam},
                               imu=list(range(b+1500,b+35000,2000)),
                               imu_frequency_hz=500,
                               imu_frequency_source='meta_device.json')
        core._run_checks(result,{'adaptive_thresholds':True})
        part=dict(name='unsegmented',path=self.root,cameras={'left_rgb':[path]},
                  imu=[self.root/'imu.csv'],mcap=None)
        core.apply_imu_segment_context([part],[result],{'adaptive_thresholds':True})
        self.assertEqual(result.imu_sync['left_rgb'].threshold_us,2000)
        self.assertTrue(result.imu_sync['left_rgb'].passed)
        core.apply_imu_segment_context([part],[result],{'imu_sync_ms':1})
        self.assertEqual(result.imu_sync['left_rgb'].threshold_us,1000)
        self.assertFalse(result.imu_sync['left_rgb'].passed)

    def test_stop_preserves_partial_report_without_claiming_unexecuted_parts_pass(self):
        from PySide6.QtWidgets import QApplication
        import ego_checker.ui.window as fsync_gui
        app=QApplication.instance() or QApplication([])
        data=self.root/'input';data.mkdir()
        for role in ('left','right'):
            (data/f'camera_{role}.csv').write_text(f'timestamp_us\n{self.base}\n{self.base+33333}\n')
        output=self.root/'output'
        worker=fsync_gui.AnalysisWorker(str(data),str(output),{},{} )
        stopped=[];done=[]
        worker.stopped.connect(lambda:stopped.append(True))
        worker.done.connect(lambda *args:done.append(args))
        def stop_after_discovery(name, *_):
            if name.startswith('分析 '):
                worker.pause();self.assertTrue(worker.is_paused())
                worker.stop();self.assertFalse(worker.is_paused())
        worker.progress.connect(stop_after_discovery)
        worker.run()
        self.assertEqual(stopped,[True])
        # Stopping still produces one partial HTML report, with unexecuted parts marked.
        self.assertEqual(len(done), 1)
        self.assertEqual(len(done[0][0]), 1)
        self.assertEqual(done[0][0][0].business_status, 'ERROR')
        self.assertIn('用户停止', done[0][0][0].error)
        self.assertTrue(Path(done[0][2]).is_file())
        self.assertEqual(3,len(done[0]))
        self.assertEqual([Path(done[0][2])],list(output.iterdir()))
        self.assertIn('停止', Path(done[0][2]).read_text(encoding='utf-8'))

    def test_depth_product_aligns_counts_within_each_group(self):
        b=self.base
        cameras={}
        for role in ('left_rgb','right_rgb','up_rgb','depth','depth_rgb'):
            count=4 if role.startswith('depth') else 3
            offset=4000 if role=='depth_rgb' else 0
            ts=[b+offset+i*33333 for i in range(count)]
            cameras[role]=core.CameraData(role,role,self.root/(role+'.csv'),ts,list(range(count)),count)
        self.assertTrue(core.check_frame_count(cameras).passed)
        self.assertTrue(core.check_row_align(cameras,threshold_us=1000).passed)
        result = core.PartResult(name='part0001', path=self.root, cameras=cameras)
        core._run_checks(result, {})
        self.assertEqual(set(result.frame_count_groups), {'fisheye', 'depth'})
        self.assertTrue(result.frame_count_groups['fisheye'].passed)
        self.assertTrue(result.frame_count_groups['depth'].passed)
        columns = report.ReportColumns([result])
        headers = columns.headers()
        cells = columns.row_cells(result)
        self.assertNotIn('相机帧数对齐', headers)
        fish_index = headers.index('鱼眼三目帧数对齐')
        depth_index = headers.index('Depth/Depth RGB帧数对齐')
        self.assertTrue(cells[fish_index].startswith('PASS 帧差0'))
        self.assertTrue(cells[depth_index].startswith('PASS 帧差0'))
        sync_headers = [
            'Depth与另外四目同步',
            'Depth RGB与另外四目同步',
            '鱼眼三目同步',
        ]
        self.assertEqual([header for header in headers if header in sync_headers], sync_headers)
        pair_groups = core._cam_sync_pair_groups(cameras)
        self.assertEqual(set(pair_groups), {'depth', 'depth_rgb', 'fisheye'})
        self.assertEqual(
            {(a, b) for a, b, _threshold in pair_groups['depth']},
            {('depth', target)
             for target in ('left_rgb', 'right_rgb', 'up_rgb', 'depth_rgb')})
        self.assertEqual(
            {(a, b) for a, b, _threshold in pair_groups['depth_rgb']},
            {('depth_rgb', target)
             for target in ('left_rgb', 'right_rgb', 'up_rgb', 'depth')})
        self.assertEqual(
            {threshold for name in ('depth', 'depth_rgb')
             for _a, _b, threshold in pair_groups[name]},
            {5000})
        self.assertEqual(len(headers), len(columns.row_details(result)))
        self.assertEqual(report.detail_rows(columns.row_details(result)[fish_index])[0],
                         '鱼眼三目对齐详情')
        self.assertEqual(report.detail_rows(columns.row_details(result)[depth_index])[0],
                         'Depth对齐详情')

        # Depth 组的失败不能污染鱼眼三目这一列，反之亦然。
        bad_cameras = dict(cameras)
        depth_rgb = cameras['depth_rgb']
        bad_cameras['depth_rgb'] = core.CameraData(
            depth_rgb.role, depth_rgb.label, depth_rgb.file,
            depth_rgb.timestamps + [depth_rgb.timestamps[-1] + 33333],
            depth_rgb.rows + [len(depth_rgb.rows)], depth_rgb.n_rows + 1)
        bad = core.PartResult(name='part0002', path=self.root, cameras=bad_cameras)
        core._run_checks(bad, {})
        bad_columns = report.ReportColumns([bad])
        bad_cells = bad_columns.row_cells(bad)
        self.assertTrue(bad_cells[fish_index].startswith('PASS 帧差0'))
        self.assertTrue(bad_cells[depth_index].startswith('FAIL 帧差1'))

        # 两个深度基准必须独立显示。Depth 多出的帧只使 Depth 列失败；
        # Depth RGB 作为基准的已有帧仍可在另外四目中找到最近邻。
        separated = {}
        common_ts = [b]
        for role in ('left_rgb', 'right_rgb', 'up_rgb', 'depth_rgb'):
            separated[role] = core.CameraData(
                role, role, self.root/(role+'.csv'), common_ts, [0], 1)
        separated['depth'] = core.CameraData(
            'depth', 'depth', self.root/'depth.csv', [b, b + 10_000], [0, 1], 2)
        sync_groups = core.check_cam_sync_groups(separated)
        self.assertFalse(all(item.passed for item in sync_groups['depth'].values()))
        self.assertTrue(all(item.passed for item in sync_groups['depth_rgb'].values()))
        self.assertTrue(all(item.passed for item in sync_groups['fisheye'].values()))

        split_result = core.PartResult(
            name='part0003', path=self.root, cameras=separated)
        core._run_checks(split_result, {})
        split_columns = report.ReportColumns([split_result])
        split_cells = split_columns.row_cells(split_result)
        self.assertTrue(split_cells[split_columns.headers().index(
            'Depth与另外四目同步')].startswith('FAIL'))
        self.assertTrue(split_cells[split_columns.headers().index(
            'Depth RGB与另外四目同步')].startswith('PASS'))

        # 阈值严格小于 5ms：4999µs 通过，5000µs 不通过。
        def shifted(offset):
            values = {}
            values['depth'] = core.CameraData(
                'depth', 'depth', self.root/'depth.csv', [b], [0], 1)
            for role in ('left_rgb', 'right_rgb', 'up_rgb', 'depth_rgb'):
                values[role] = core.CameraData(
                    role, role, self.root/(role+'.csv'), [b + offset], [0], 1)
            return core.check_cam_sync_groups(values)

        below = shifted(4_999)
        exact = shifted(5_000)
        self.assertTrue(all(item.passed for group in below.values()
                            for item in group.values()))
        self.assertFalse(all(item.passed for item in exact['depth'].values()))
        self.assertFalse(all(item.passed for item in exact['depth_rgb'].values()))

    def test_d3b_cross_segment_context_keeps_three_sync_domains(self):
        parts = []
        results = []
        for number in (1, 2):
            part_dir = self.root/f'part{number:04d}'
            part_dir.mkdir()
            cameras = {}
            start = self.base + (number - 1) * 100000
            for role in ('left_rgb', 'right_rgb', 'up_rgb', 'depth', 'depth_rgb'):
                timestamps = [start + i*33333 for i in range(3)]
                cameras[role] = core.CameraData(
                    role, role, part_dir/(role+'.mcap'), timestamps,
                    list(range(3)), 3)
            result = core.PartResult(name=f'part{number:04d}', path=part_dir,
                                     cameras=cameras)
            core._run_checks(result, {})
            parts.append({'name': result.name, 'path': part_dir})
            results.append(result)

        # 回归：旧实现会在跨段补偿阶段调用 check_cam_sync，把五路重新混入同一池。
        with patch('ego_checker.analysis.timing.check_cam_sync',
                          side_effect=AssertionError('D3B must not use five-camera pool')):
            core.apply_cam_segment_context(parts, results, {})
        for result in results:
            self.assertEqual(set(result.cam_sync_groups),
                             {'depth', 'depth_rgb', 'fisheye'})
            self.assertFalse(result.cam_sync_context)

    def test_camera_context_source_only_appears_after_an_actual_boundary_match(self):
        parts = []
        results = []
        for number in (1, 2):
            part_dir = self.root/f'part{number:04d}'
            part_dir.mkdir()
            start = self.base + (number - 1) * 100000
            cameras = {}
            for role in ('left_rgb', 'right_rgb', 'up_rgb', 'depth', 'depth_rgb'):
                timestamps = [start + i*33333 for i in range(3)]
                if role == 'right_rgb':
                    # 前段右目末帧与后段其它鱼眼首帧对齐，必须借用跨段样本。
                    timestamps = ([self.base, self.base+33333, self.base+100000]
                                  if number == 1 else
                                  [self.base+133333, self.base+166666, self.base+199999])
                cameras[role] = core.CameraData(
                    role, role, part_dir/(role+'.mcap'), timestamps,
                    list(range(3)), 3)
            result = core.PartResult(name=f'part{number:04d}', path=part_dir,
                                     cameras=cameras)
            core._run_checks(result, {})
            parts.append({'name': result.name, 'path': part_dir})
            results.append(result)

        core.apply_cam_segment_context(parts, results, {})
        current = results[1]
        self.assertTrue(current.cam_sync_context)
        self.assertTrue(any(sync.context_hits
                            for sync in current.cam_sync_groups['fisheye'].values()))
        actual_matches = [
            match
            for sync in current.cam_sync_groups['fisheye'].values()
            for match in sync.context_matches
        ]
        self.assertTrue(actual_matches)
        self.assertTrue(all(match.cam != match.b_role for match in actual_matches))
        columns = report.ReportColumns(results)
        sync_index = columns.headers().index('鱼眼三目同步')
        self.assertNotIn('跨段参考', columns.row_cells(current)[sync_index])
        blocks = report.detail_blocks(columns.row_details(current)[sync_index])
        self.assertIn('跨段样本来源', [block[0] for block in blocks])
        context_block = next(block for block in blocks if block[0] == '跨段样本来源')
        _title, headers, rows = context_block
        self.assertEqual(headers, [
            '方向', '源分段', '文件', '同步方向', '当前Part相机行号',
            '当前帧时间戳(µs)', '最近邻源行号', '最近邻时间戳(µs)', '偏差(ms)',
        ])
        # 跨段表只展示算法真正采用的最近邻，不得把其它相机/边界候选帧混入。
        self.assertEqual(len(rows), len(actual_matches))
        self.assertEqual({row[6] for row in rows}, {3})
        self.assertEqual({row[7] for row in rows}, {self.base + 100000})
        self.assertEqual({row[2] for row in rows}, {'right_rgb.mcap'})

    def test_regular_camera_context_excludes_self_and_unused_candidates(self):
        parts = []
        results = []
        for number in (1, 2):
            part_dir = self.root/f'part{number:04d}'
            part_dir.mkdir()
            if number == 1:
                left_ts = [self.base, self.base+33333, self.base+66666]
                right_ts = [self.base, self.base+33333, self.base+100000]
            else:
                left_ts = [self.base+100000, self.base+133333, self.base+166666]
                right_ts = [self.base+133333, self.base+166666, self.base+199999]
            cameras = {
                'left_rgb': core.CameraData(
                    'left_rgb', '左目', part_dir/'left_rgb.mcap',
                    left_ts, list(range(3)), 3),
                'right_rgb': core.CameraData(
                    'right_rgb', '右目', part_dir/'right_rgb.mcap',
                    right_ts, list(range(3)), 3),
            }
            result = core.PartResult(name=f'part{number:04d}', path=part_dir,
                                     cameras=cameras)
            core._run_checks(result, {})
            parts.append({'name': result.name, 'path': part_dir})
            results.append(result)

        core.apply_cam_segment_context(parts, results, {})
        current = results[1]
        previous_sample = current.cam_sync_context['previous']
        self.assertTrue(all(rows[-1] == 2
                            for rows in previous_sample.extra_rows.values()))
        next_sample = results[0].cam_sync_context['next']
        self.assertTrue(all(rows[0] == 0
                            for rows in next_sample.extra_rows.values()))
        for sync in current.cam_sync.values():
            self.assertTrue(all(match.cam != match.b_role
                                for match in sync.context_matches))
        columns = report.ReportColumns(results)
        left_index = columns.headers().index('左目基准同步对齐')
        blocks = report.detail_blocks(columns.row_details(current)[left_index])
        context_block = next(block for block in blocks if block[0] == '跨段样本来源')
        self.assertEqual(len(context_block[2]), 1)
        self.assertEqual(context_block[2][0][2], 'right_rgb.mcap')
        self.assertEqual(context_block[2][0][3], '左目 → 右目')
        self.assertEqual(context_block[2][0][6], 3)
        self.assertEqual(context_block[2][0][7], self.base + 100000)

    def test_mcap_reads_parent_firmware_and_retains_audio_validation(self):
        directory=self.root/'recording'/'part0001';directory.mkdir(parents=True)
        (directory.parent/'meta_device.json').write_text(json.dumps({'device':{'firmware_version':'test-firmware'}}))
        source=directory/'EGO_SN_part0001.mcap'
        part=dict(name='part0001',path=directory,cameras={},imu=[],mcap=source)
        evidence=[]
        with patch('ego_checker.media.video.extract_mcap_sensor_timestamps',return_value=({'left_rgb':[self.base,self.base+33333]},list(range(self.base,self.base+35000,1000)),[])), \
                patch('ego_checker.app.audio.analyze_mcap',return_value=evidence):
            result=core.analyze_part(part)
        self.assertEqual(result.firmware,'test-firmware')
        self.assertTrue(result.audio_evidence)
        self.assertIsNone(result.audio_drop)

    def test_same_model_devices_keep_separate_clocks_cameras_and_grips(self):
        first = self.root/'UMI_A123_part0001.mcap'
        second = self.root/'UMI_B456_part0001.mcap'
        for identity in ('UMI_A123', 'UMI_B456'):
            (self.root / f'meta_{identity}.json').write_text(json.dumps({'streams': {
                'grip': {'angle_sample_rate_hz': 50},
                'imu': {'accel_sample_rate_hz': 1000, 'gyro_sample_rate_hz': 1000},
            }}), encoding='utf-8')
        part = dict(name='part0001', path=self.root, cameras={}, camera_entries=[],
                    imu=[], mcaps=[first, second], mcap=first,
                    extra={'audio': [], 'grip': []}, _multi_device=True)
        camera_a = [self.base, self.base+33333]
        camera_b = [self.base+100, self.base+33433]
        imu_a = list(range(self.base, self.base+35000, 1000))
        imu_b = list(range(self.base+100, self.base+35100, 1000))
        grip_a = [self.base, self.base+20000]
        grip_b = [self.base+100, self.base+20100]
        with patch('ego_checker.media.video.extract_mcap_sensor_timestamps', side_effect=[
                ({'color_rgb': camera_a}, imu_a, grip_a),
                ({'color_rgb': camera_b}, imu_b, grip_b)]), \
                patch('ego_checker.app.audio.analyze_mcap', return_value=[]):
            result = core.analyze_part(part)
        self.assertEqual(set(result.imu_by_device), {'UMI[A123]', 'UMI[B456]'})
        self.assertEqual(set(result.grip_by_device), {'UMI[A123]', 'UMI[B456]'})
        self.assertEqual(len(result.cameras), 2)
        self.assertEqual(set(result.camera_device_by_role.values()),
                         {'UMI[A123]', 'UMI[B456]'})
        self.assertEqual(set(result.grip_drop_by_device),
                         {'UMI[A123]', 'UMI[B456]'})
        self.assertEqual(set(result.grip_sync), set(result.cameras))
        for role, sync in result.grip_sync.items():
            self.assertEqual(sync.threshold_us, 20_000)
            self.assertTrue(sync.passed)
            self.assertIn(result.camera_device_by_role[role], result.grip_by_device)

    def test_camera_grip_sync_never_borrows_another_devices_clock(self):
        camera_a = core.CameraData(
            'color_rgb__UMI_A', 'UMI[A] RGB', self.root/'a.csv',
            [self.base+9000, self.base+29000], [0, 1], 2)
        camera_b = core.CameraData(
            'color_rgb__UMI_B', 'UMI[B] RGB', self.root/'b.csv',
            [self.base+9000, self.base+29000], [0, 1], 2)
        grip_a = [self.base, self.base+20000, self.base+40000]
        grip_b = [self.base+9000, self.base+29000, self.base+49000]
        result = core.PartResult(
            'part0001', self.root,
            cameras={camera_a.role: camera_a, camera_b.role: camera_b},
            grip=grip_a + grip_b,
            grip_by_device={'UMI[A]': grip_a, 'UMI[B]': grip_b},
            grip_frequency_hz_by_device={'UMI[A]': 50, 'UMI[B]': 50},
            camera_device_by_role={camera_a.role: 'UMI[A]', camera_b.role: 'UMI[B]'},
        )

        core._run_checks(result, {})

        self.assertEqual(result.grip_sync[camera_a.role].max_diff_us, 9_000)
        self.assertEqual(result.grip_sync[camera_b.role].max_diff_us, 0)

    def test_camera_imu_sync_never_borrows_another_devices_clock(self):
        camera_a = core.CameraData(
            'color_rgb__UMI_A', 'UMI[A] RGB', self.root/'a.csv',
            [self.base, self.base+33333], [0, 1], 2)
        camera_b = core.CameraData(
            'color_rgb__UMI_B', 'UMI[B] RGB', self.root/'b.csv',
            [self.base, self.base+33333], [0, 1], 2)
        imu_a = [self.base+900, self.base+34233]
        result = core.PartResult(
            'part0001', self.root,
            cameras={camera_a.role: camera_a, camera_b.role: camera_b},
            imu=imu_a,
            imu_by_device={'UMI[A]': imu_a},
            camera_device_by_role={camera_a.role: 'UMI[A]', camera_b.role: 'UMI[B]'},
        )

        core._run_checks(result, {})

        self.assertEqual(result.imu_sync[camera_a.role].max_diff_us, 900)
        self.assertNotIn(camera_b.role, result.imu_sync)


if __name__=='__main__':unittest.main()
