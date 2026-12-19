"""Standalone boundary evidence from explicitly constructed CSV fixtures."""
import csv
from contextlib import redirect_stdout
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]

from ego_checker.analysis.boundaries import analyze_boundaries, _read_edges
from ego_checker.app.analyzer import extract_boundary_samples, release_part_data
from ego_checker.app.cli import run_cli
from ego_checker.app.workflow import AnalysisTask
from ego_checker.data.csv_readers import read_csv_timestamps
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.boundaries import generate_boundary_report, REPORT_NAME
from ego_checker.reporting.outputs import generate_html, compute_stats


class BoundaryReportTests(unittest.TestCase):
    base = 1793146439956000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def part(self, number, *, gap=1000, session='session', serial='SN_A', directory_only=False,
             dropped=False, corrupt=False, sensor_types=('accel','gyro')):
        parent = self.root/session/f'part_{number:03d}'
        parent.mkdir(parents=True, exist_ok=True)
        suffix = '' if directory_only else f'_part{number:04d}'
        camera = parent/f'EGO_{serial}_camera_left{suffix}_pts.csv'
        imu = parent/f'EGO_{serial}_imu{suffix}.csv'
        # 12 records each segment. Adjacent IMU gap is chosen explicitly.
        start = self.base if number == 1 else self.base+11000+gap
        camera.write_text('timestamp_us\n'+''.join(f'{self.base+(number-1)*400000+i*33333}\n' for i in range(12)), encoding='utf-8')
        (parent / f'meta_EGO_{serial}.json').write_text(json.dumps({
            'streams': {'color_left': {'fps': 30},
                        'imu': {'sample_rate_hz': 1000}}}), encoding='utf-8')
        with imu.open('w', encoding='utf-8', newline='') as stream:
            w=csv.writer(stream)
            w.writerow(['timestamp_us','x','y','z','type','status'])
            if dropped:
                w.writerow([start-200000,0,0,0,'accel','dropped'])
            for i in range(12):
                for sensor in sensor_types:
                    w.writerow([start+i*1000,0,0,0,sensor,'written'])
            if corrupt:
                w.writerow([start+13000,'broken'])
        part={'name':f'part{number:04d}', 'path':parent,'cameras':{'left_rgb':[camera]},'imu':[imu], 'mcap':None}
        return part, PartResult(
            name=part['name'], path=parent, imu_frequency_hz=1000,
            imu_frequency_source='fixture meta_recording.json')

    def rows(self, pairs, **kwargs):
        return analyze_boundaries([p for p,r in pairs],[r for p,r in pairs],**kwargs)

    def test_boundary_progress_preserves_source_rows_and_faults(self):
        pair = [self.part(1, dropped=True), self.part(2, corrupt=True)]
        expected = self.rows(pair)
        events = []
        self.assertEqual(expected, self.rows(pair, progress=lambda *args: events.append(args)))
        self.assertEqual(list(range(7)), [event[1] for event in events])
        self.assertEqual({6}, {event[2] for event in events})
        self.assertTrue(any('核验' in event[0] for event in events))
        self.assertTrue(any(str(pair[0][0]['imu'][0]) in event[0] for event in events))

    def test_boundary_progress_cancel_does_not_read_next_source(self):
        pair = [self.part(1), self.part(2)]
        class Cancelled(Exception):
            pass
        def progress(*args):
            raise Cancelled()
        with patch('ego_checker.analysis.boundaries._read_edges') as read:
            with self.assertRaises(Cancelled):
                self.rows(pair, progress=progress)
        self.assertEqual(0, read.call_count)

    def test_no_boundary_progress_reports_zero_work(self):
        events = []
        self.assertEqual([], self.rows([self.part(1)], progress=lambda *args: events.append(args)))
        self.assertEqual([('无可核验的跨段边界', 0, 0)], events)

    def test_mixed_imu_retains_dropped_status_and_original_rows(self):
        pair=[self.part(1,dropped=True),self.part(2,dropped=True)]
        original={p: p.read_bytes() for part,_ in pair for p in part['imu']}
        rows=self.rows(pair)
        imu=[r for r in rows if r['数据类别']=='IMU']
        self.assertEqual({'accel','gyro'}, {r['传感器类型'] for r in imu})
        accel,gyro=imu
        self.assertEqual('REVIEW',accel['结论'])
        self.assertEqual(-199.0,accel['边界间隔ms'])
        self.assertEqual('PASS',gyro['结论'])
        self.assertEqual(1.0,gyro['边界间隔ms'])
        self.assertEqual(1.5,gyro['丢帧间隔阈值ms'])
        self.assertEqual([24,25], [r['前末数据行'] for r in imu])
        self.assertEqual([1,3], [r['后首数据行'] for r in imu])
        self.assertEqual(original,{p:p.read_bytes() for p in original})

    def test_two_period_gap_estimates_one_missing_sample(self):
        imu=[r for r in self.rows([self.part(1),self.part(2,gap=2000)]) if r['数据类别']=='IMU']
        self.assertEqual({'FAIL'}, {r['结论'] for r in imu})
        self.assertEqual({1}, {r['估算缺失数'] for r in imu})

    def test_exact_threshold_fails_and_custom_multiplier_is_used(self):
        pair=[self.part(1),self.part(2,gap=1500)]
        self.assertTrue(all(r['结论']=='FAIL' for r in self.rows(pair) if r['数据类别']=='IMU'))
        self.assertTrue(all(r['结论']=='PASS' and r['丢帧间隔阈值ms']==2 for r in self.rows(pair, options={'imu_drop_mult':2}) if r['数据类别']=='IMU'))

    def test_absolute_imu_drop_threshold_is_used_only_in_fixed_mode(self):
        pair=[self.part(1),self.part(2,gap=2500)]
        imu=[r for r in self.rows(pair, options={'imu_drop_ms':3}) if r['数据类别']=='IMU']
        self.assertEqual({'PASS'}, {r['结论'] for r in imu})
        self.assertEqual({3}, {r['丢帧间隔阈值ms'] for r in imu})
        imu=[r for r in self.rows(pair, options={
            'imu_drop_ms':3, 'adaptive_thresholds':True}) if r['数据类别']=='IMU']
        self.assertEqual({'FAIL'}, {r['结论'] for r in imu})
        self.assertEqual({1.5}, {r['丢帧间隔阈值ms'] for r in imu})

    def test_overlap_and_duplicate_are_review_not_missing_samples(self):
        for gap in (-1000,0):
            with self.subTest(gap=gap):
                imu=[r for r in self.rows([self.part(1),self.part(2,gap=gap)]) if r['数据类别']=='IMU']
                self.assertTrue(all(r['结论']=='REVIEW' and r['估算缺失数']=='-' for r in imu))

    def test_missing_segment_is_not_bridged_and_single_segment_is_skipped(self):
        single=self.part(1)
        with patch('ego_checker.analysis.boundaries._read_edges',side_effect=AssertionError('must not read')):
            self.assertEqual([],self.rows([single]))
            rows=self.rows([single,self.part(3)])
        self.assertEqual(2,len(rows))
        self.assertTrue(all(r['结论']=='UNVERIFIED' and r['边界间隔ms']=='-' for r in rows))

    def test_source_read_failure_does_not_block_other_cameras(self):
        parts, results = [], []
        for number in (1, 2):
            parent = self.root/'isolation'/f'part_{number:03d}'
            parent.mkdir(parents=True, exist_ok=True)
            part = dict(name=f'part{number:04d}', path=parent,
                        cameras={}, imu=[], mcap=None)
            result = PartResult(name=part['name'], path=parent, checks_completed=True)
            for role, name in (('left_rgb', 'left'), ('right_rgb', 'right')):
                file = parent/f'EGO_SN_A_camera_{name}_part{number:04d}_pts.csv'
                file.write_text('timestamp_us\n' + ''.join(
                    f'{self.base + (number - 1) * 400000 + i * 33333}\n'
                    for i in range(12)), encoding='utf-8')
                ts, rows, error = read_csv_timestamps(file)
                self.assertFalse(error)
                part['cameras'][role] = [file]
                result.cameras[role] = CameraData(role, role, file, ts, rows)
                result.source_read_audits[str(file)] = ts.read_audit
            parts.append(part)
            results.append(result)
        broken = results[1].cameras['right_rgb']
        broken.error = 'CSV读取失败（已尝试3次）：第1次：空文件'
        broken.timestamps = []
        broken.rows = []
        broken.retained_count = 0
        results[1].error = '相机输入未完整读取：right_rgb: ' + broken.error
        rows = analyze_boundaries(parts, results)
        left = [r for r in rows if r['前源文件'].endswith('camera_left_part0001_pts.csv')]
        right = [r for r in rows if r['前源文件'].endswith('camera_right_part0001_pts.csv')]
        self.assertEqual({'PASS'}, {r['结论'] for r in left})
        self.assertEqual({'ERROR'}, {r['结论'] for r in right})
        self.assertIn('空文件', right[0]['说明'])

    def test_released_error_part_keeps_readable_camera_boundary(self):
        parts, results = [], []
        for number in (1, 2):
            parent = self.root/'released'/f'part_{number:03d}'
            parent.mkdir(parents=True, exist_ok=True)
            file = parent/f'EGO_SN_A_camera_left_part{number:04d}_pts.csv'
            file.write_text('timestamp_us\n' + ''.join(
                f'{self.base + (number - 1) * 400000 + i * 33333}\n'
                for i in range(12)), encoding='utf-8')
            (parent/'meta_EGO_SN_A.json').write_text(json.dumps({
                'streams': {'color_left': {'fps': 30}}}), encoding='utf-8')
            ts, rows, error = read_csv_timestamps(file)
            self.assertFalse(error)
            part = dict(name=f'part{number:04d}', path=parent,
                        cameras={'left_rgb': [file]}, imu=[], mcap=None)
            result = PartResult(name=part['name'], path=parent,
                                checks_completed=True,
                                source_read_audits={str(file): ts.read_audit})
            result.cameras['left_rgb'] = CameraData(
                'left_rgb', 'left', file, ts, rows)
            parts.append(part)
            results.append(result)
        # 同段另一来源读取失败：异常段释放前仍需保留本来源自己的边界证据。
        results[1].error = '相机输入未完整读取：right_rgb: CSV读取失败'
        for index, result in enumerate(results):
            if index:
                extract_boundary_samples(result, boundary_only=True)
            else:
                extract_boundary_samples(result)
            release_part_data(result)
        rows = analyze_boundaries(parts, results)
        self.assertEqual(1, len(rows))
        self.assertEqual('PASS', rows[0]['结论'])
        self.assertAlmostEqual(33.333, rows[0]['理论周期ms'], places=3)
        self.assertIn('streams.color_left.fps', rows[0]['说明'])

    def test_session_incomplete_keeps_error_and_names_session(self):
        a = self.part(1)
        b_part, _ = self.part(2)
        b_part['session_error'] = "part0002：缺少设备分段：['SN_B']"
        b_result = PartResult(name='part0002', path=b_part['path'], multi_device=True)
        b_result.error = b_part['session_error']
        rows = self.rows([a, (b_part, b_result)])
        self.assertEqual(3, len(rows))
        self.assertTrue(all(r['结论'] == 'ERROR' for r in rows))
        self.assertTrue(all('会话不完整' in r['说明'] for r in rows))
        self.assertTrue(all('缺少设备分段' in r['说明'] for r in rows))

    def test_independent_report_needs_no_main_analyzer_results(self):
        pairs=[self.part(1),self.part(2)]
        rows=analyze_boundaries([p for p,r in pairs], None)
        self.assertEqual(3,len(rows))
        self.assertTrue(all(r['结论']=='PASS' for r in rows))
        self.assertTrue(all(r['结论']=='UNVERIFIED' for r in analyze_boundaries([p for p,r in pairs],[])))

    def test_single_segment_has_no_boundary_section(self):
        part,result=self.part(1)
        rows=self.rows([(part,result)])
        text=generate_html([result],self.root/'report.html',self.root,boundary_rows=rows).read_text(encoding='utf-8')
        self.assertNotIn('segment-boundaries',text)
        self.assertNotIn('跨段边界测试报告',text)

    def test_sessions_and_serial_numbers_do_not_pair(self):
        pairs=[self.part(1),self.part(2,session='other'),self.part(2,serial='SN_B')]
        with patch('ego_checker.analysis.boundaries._read_edges',side_effect=AssertionError('must not read')):
            self.assertEqual([],self.rows(pairs))

    def test_source_columns_are_last(self):
        rows=self.rows([self.part(1),self.part(2)])
        self.assertEqual(['前源文件','后源文件'],list(rows[0])[-2:])

    def test_directory_only_segments_are_supported(self):
        rows=self.rows([self.part(1,directory_only=True),self.part(2,directory_only=True)])
        self.assertTrue(all(r['结论']=='PASS' for r in rows))

    def test_multiple_devices_with_same_model_keep_separate_boundaries(self):
        a1,a2=self.part(1,serial='SN_A'),self.part(2,serial='SN_A',gap=1000)
        b1,b2=self.part(1,serial='SN_B'),self.part(2,serial='SN_B',gap=3000)
        pairs=[]
        for (a,_),(b,_) in ((a1,b1),(a2,b2)):
            part=dict(a,_multi_device=True,imu=a['imu']+b['imu'],
                      camera_entries=list(a['cameras'].items())+list(b['cameras'].items()))
            pairs.append((part, PartResult(
                part['name'], part['path'], multi_device=True,
                imu_frequency_hz_by_device={'EGO': 1000},
                imu_frequency_source_by_device={
                    'EGO': 'fixture meta_recording.json'})))
        rows=[r for r in self.rows(pairs) if r['数据类别']=='IMU']
        self.assertEqual(4,len(rows))
        for row in rows:
            expected='PASS' if 'SN_A' in row['前源文件'] else 'FAIL'
            self.assertEqual(expected,row['结论'])
            serial='SN_A' if expected=='PASS' else 'SN_B'
            self.assertIn(serial,row['后源文件'])

    def test_missing_sensor_type_does_not_borrow_other_type(self):
        rows=self.rows([self.part(1),self.part(2,sensor_types=('accel',))])
        gyro=next(r for r in rows if r['传感器类型']=='gyro')
        self.assertEqual('UNVERIFIED',gyro['结论'])
        self.assertEqual('-',gyro['后首时间戳us'])

    def test_imu_boundary_uses_declared_rate_not_timestamp_spacing_or_sample_count(self):
        a,b=self.part(1),self.part(2)
        p=b[0]['imu'][0]
        with p.open(encoding='utf-8',newline='') as f: rows=list(csv.reader(f))
        for index,row in enumerate(rows[1:]): row[0]=str(self.base+12000+(index//2)*2500)
        with p.open('w',encoding='utf-8',newline='') as f:csv.writer(f).writerows(rows)
        for _part,result in (a,b):
            result.imu_frequency_hz=1000
            result.imu_frequency_source='meta_device.json'
        self.assertTrue(all(r['理论周期ms']==1 for r in self.rows([a,b]) if r['数据类别']=='IMU'))
        with p.open('w',encoding='utf-8',newline='') as f:csv.writer(f).writerows(rows[:5])
        self.assertTrue(all(r['理论周期ms']==1 for r in self.rows([a,b]) if r['数据类别']=='IMU'))
        b[1].imu_frequency_hz=500
        self.assertTrue(all(r['结论']=='UNVERIFIED' for r in self.rows([a,b]) if r['数据类别']=='IMU'))

    def test_mcap_is_explicitly_unverified_without_made_up_csv_rows(self):
        pairs=[]
        for n in (1,2):
            path=self.root/f'EGO_SN_part{n:04d}.mcap'
            part={'name':f'part{n:04d}','path':self.root,'cameras':{},'imu':[], 'mcap':path}
            pairs.append((part,PartResult(part['name'],self.root)))
        rows=self.rows(pairs)
        self.assertTrue(all(r['结论']=='UNVERIFIED' and 'MCAP' in r['说明'] and r['前末数据行']=='-' for r in rows))

    def test_frames_dropped_status_retained_write_failure_filtered_without_renumbering(self):
        path=self.root/'EGO_camera_left_part0001_frames.csv'
        path.write_text('device_timestamp_us,status,drop_reason\n'
                        f'{self.base},dropped,WAIT_SPS_PPS_IDR\n'
                        f'{self.base+33333},written,\n'
                        f'{self.base+66666},written,WRITE_FAILED\n'
                        f'{self.base+99999},written,\n',encoding='utf-8')
        streams,error=_read_edges(path,'相机')
        self.assertFalse(error)
        edge=streams['相机']
        self.assertEqual((3,1,4),(edge.count,edge.first_row,edge.last_row))
        from ego_checker.data.csv_readers import _read_frames_csv
        timestamps,rows,error=_read_frames_csv(path)
        self.assertEqual('',error)
        self.assertEqual([self.base,self.base+33333,self.base+99999],timestamps)
        self.assertEqual([0,1,3],rows)

    def test_source_change_during_read_is_retried_then_rejected(self):
        part,_=self.part(1)
        p=part['imu'][0]
        original=Path.stat
        counter=[0]
        def changed(path,*args,**kwargs):
            stat=original(path,*args,**kwargs)
            if path==p:
                from types import SimpleNamespace
                counter[0]+=1
                return SimpleNamespace(st_size=stat.st_size,st_mtime_ns=stat.st_mtime_ns+counter[0])
            return stat
        with patch.object(Path,'stat',changed),patch('ego_checker.analysis.boundaries.time.sleep'):
            streams,error=_read_edges(p,'IMU')
        self.assertFalse(streams)
        self.assertIn('文件在读取期间发生变化',error)

    def test_duplicate_segment_identity_is_not_guessed(self):
        a,b=self.part(1),self.part(2)
        rows=self.rows([a,a,b])
        self.assertTrue(all(r['结论']=='UNVERIFIED' for r in rows))

    def test_read_failure_retries_whole_file_and_never_publishes_prefix(self):
        a,b=self.part(1),self.part(2,corrupt=True)
        with patch('ego_checker.analysis.boundaries.time.sleep') as sleep:
            rows=self.rows([a,b])
        self.assertEqual(2,sleep.call_count)
        imu=[r for r in rows if r['数据类别']=='IMU']
        self.assertTrue(all(r['结论']=='ERROR' and r['后首时间戳us']=='-' and r['边界间隔ms']=='-' and '3次' in r['说明'] for r in imu))

    def test_transient_read_failure_recovers_without_duplicate_records(self):
        part,_=self.part(1)
        source=part['imu'][0]
        original=Path.open
        calls=[]
        def flaky(path,*args,**kwargs):
            if path==source and kwargs.get('encoding')=='utf-8-sig':
                calls.append(path)
                if len(calls)==1:raise OSError('temporary read failure')
            return original(path,*args,**kwargs)
        with patch.object(Path,'open',flaky),patch('ego_checker.analysis.boundaries.time.sleep'):
            streams,error=_read_edges(source,'IMU')
        self.assertFalse(error)
        self.assertEqual(2,len(calls))
        self.assertEqual([12,12],[edge.count for edge in streams.values()])

    def test_prior_imu_error_blocks_read_even_if_file_now_readable(self):
        a,b=self.part(1),self.part(2)
        b[1].imu_error='prior read failed'
        rows=self.rows([a,b])
        self.assertTrue(all(r['结论']=='ERROR' and r['后首时间戳us']=='-' for r in rows if r['数据类别']=='IMU'))

    def test_stopped_report_does_not_read_sources(self):
        pairs=[self.part(1),self.part(2)]
        with patch('ego_checker.analysis.boundaries._read_edges',side_effect=AssertionError('must not read')):
            rows=self.rows(pairs,run_notice='用户停止')
        self.assertTrue(all(r['结论']=='UNVERIFIED' for r in rows))

    def test_checkpoint_cancellation_is_not_swallowed_as_a_read_error(self):
        part,_=self.part(1)
        with self.assertRaisesRegex(RuntimeError,'cancelled'):
            _read_edges(part['imu'][0],'IMU',checkpoint=lambda: (_ for _ in ()).throw(RuntimeError('cancelled')))

    def test_separate_report_escapes_content_and_preserves_existing_reports(self):
        pairs=[self.part(1,session='session & name'),self.part(2,session='session & name')]
        out=self.root/'reports_output';out.mkdir()
        old=out/'old.html';old.write_text('original report')
        paths=[]
        for _ in range(2):
            paths.append(generate_boundary_report([r for p,r in pairs],out,self.root,
                         parts=[p for p,r in pairs],run_notice='<script>stopped</script>'))
        self.assertNotEqual(paths[0],paths[1])
        text=paths[0][0].read_text(encoding='utf-8')
        self.assertIn('&lt;script&gt;',text)
        self.assertNotIn('<script>',text)
        self.assertEqual('original report',old.read_text())
        self.assertTrue(all(p.exists() for pair in paths for p in pair))

    def test_concurrent_reports_use_distinct_complete_files(self):
        pair=self.part(1)
        out=self.root/'reports_output'
        def publish(_):
            return generate_boundary_report([pair[1]],out,self.root,parts=[pair[0]])
        with ThreadPoolExecutor(max_workers=2) as pool:
            paths=list(pool.map(publish,range(2)))
        self.assertNotEqual(paths[0],paths[1])
        for html_path,csv_path in paths:
            self.assertTrue(html_path.read_text(encoding='utf-8').endswith('</html>'))
            self.assertIn(csv_path.name,html_path.read_text(encoding='utf-8'))

    def test_cli_emits_one_html_with_boundary_section(self):
        self.part(1);self.part(2)
        out=self.root/'reports_output'
        with redirect_stdout(io.StringIO()):
            run_cli([str(self.root),'--out',str(out)])
        self.assertFalse((out/REPORT_NAME).exists())
        self.assertFalse((out/Path(REPORT_NAME).with_suffix('.csv')).exists())
        reports=list(out.glob('*.html'))
        self.assertEqual(1,len(reports))
        text=reports[0].read_text(encoding='utf-8')
        self.assertEqual(set(out.iterdir()),set(reports))
        self.assertNotIn('id="analysis-evidence"',text)
        self.assertEqual(1,text.count('id="segment-boundaries"'))
        self.assertLess(text.index('📋 明细表'),text.index('id="segment-boundaries"'))
        self.assertEqual(1,text.lower().count('<html'))
        self.assertEqual(1,text.lower().count('<body'))

    def test_gui_task_emits_only_html_with_report_callback(self):
        self.part(1);self.part(2)
        done,failed,logs=[],[],[]
        out=self.root/'reports_output'
        AnalysisTask(self.root,out,{}, {},log=logs.append,progress=lambda *a:None,
                     done=lambda *a:done.append(a),failed=failed.append,stopped=lambda:None).run()
        self.assertFalse(failed)
        self.assertEqual(1,len(done))
        self.assertEqual(3,len(done[0]))
        self.assertEqual([Path(done[0][2])],list(out.iterdir()))
        self.assertFalse((out/REPORT_NAME).exists())
        self.assertEqual(1,len(list(out.glob('*.html'))))
        self.assertNotEqual(REPORT_NAME,Path(done[0][2]).name)
        self.assertIn('id="segment-boundaries"',Path(done[0][2]).read_text(encoding='utf-8'))

    def test_embedded_section_preserves_statistics_and_escapes_boundary_errors(self):
        import copy
        a,b=self.part(1),self.part(2)
        b[1].imu_error='<script>read failed</script>'
        results=[a[1],b[1]]
        before=copy.deepcopy(results)
        stats=compute_stats(results)
        rows=self.rows([a,b])
        output=generate_html(results,self.root/'combined.html',self.root,boundary_rows=rows)
        text=output.read_text(encoding='utf-8')
        section=text.split('<section id="segment-boundaries">',1)[1]
        self.assertIn('&lt;script&gt;read failed&lt;/script&gt;',section)
        self.assertNotIn('<script>',section)
        self.assertIn('ERROR',section)
        self.assertEqual(stats,compute_stats(results))
        self.assertEqual(before,results)
        self.assertEqual(1,text.count('</body>'))

    def test_stopped_gui_outputs_one_report_with_unverified_boundaries(self):
        self.part(1);self.part(2)
        done,failed=[],[]
        out=self.root/'reports_output'
        task=AnalysisTask(self.root,out,{}, {},log=lambda *a:None,progress=lambda *a:None,
                          done=lambda *a:done.append(a),failed=failed.append,stopped=lambda:None)
        # Stop after discovery: already-known parts must retain unverified boundaries.
        task._emit_progress = lambda name, *_: task.stop() if name.startswith('分析 ') else None
        with patch('ego_checker.analysis.boundaries._read_edges',side_effect=AssertionError('must not read')):
            task.run()
        self.assertFalse(failed)
        self.assertEqual(1,len(list(out.glob('*.html'))))
        text=Path(done[0][2]).read_text(encoding='utf-8')
        self.assertEqual([Path(done[0][2])],list(out.iterdir()))
        self.assertEqual(len(done[0][0]), text.count("data-filter-status='pending'"))
        self.assertTrue(all(result.stopped_before_analysis for result in done[0][0]))
        section=text.split('<section id="segment-boundaries">',1)[1]
        self.assertIn('UNVERIFIED',section)
        self.assertIn('用户已停止',section)


if __name__=='__main__':
    unittest.main()
