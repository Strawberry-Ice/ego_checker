"""Actual result exports, isolated run folders, and visible failure evidence."""
import copy
import csv
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'src'),str(ROOT)]
from ego_checker.app.analyzer import analyze_part
from ego_checker.data.discovery import discover_parts
from ego_checker.reporting.evidence import export_evidence, _source_record
from ego_checker.reporting.outputs import generate_html


class EvidenceExportTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.camera=self.root/'EGO_SN_camera_left_part0001_pts.csv'
        self.imu=self.root/'EGO_SN_imu_part0001.csv'
        base=1793146439956000
        self.camera.write_text('timestamp_us\n'+''.join(f'{base+i*33333}\n' for i in range(12)),encoding='utf-8')
        self.imu.write_text('timestamp_us,x,y,z,type\n'+''.join(
            f'{base+i*1000},0,0,0,{sensor}\n' for i in range(370) for sensor in ('accel','gyro')),encoding='utf-8')
        self.part={'name':'part0001','path':self.root,'cameras':{'left_rgb':[self.camera]},'imu':[self.imu],'extra':{},'mcap':None}
        self.result=analyze_part(self.part,{})
        self.out=self.root/'reports_output'

    def export(self, **kwargs):
        return export_evidence([self.result],self.out,self.root,parts=[self.part],**kwargs)

    def read_csv(self,path):
        with path.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))

    def test_exports_retained_records_without_recomputing_or_mutating_results(self):
        before=copy.deepcopy(self.result)
        original={p:p.read_bytes() for p in (self.camera,self.imu)}
        with patch('ego_checker.app.analyzer.analyze_part',side_effect=AssertionError('must not rerun')):
            bundle=self.export(params={'imu_sync_ms':1,'_read_checkpoint':lambda:None})
        self.assertEqual(before,self.result)
        self.assertEqual(original,{p:p.read_bytes() for p in original})
        self.assertFalse(bundle.source_errors)
        samples=self.read_csv(bundle.directory/'camera_timestamps.csv')
        self.assertEqual(12,len(samples))
        self.assertEqual('1',samples[0]['CSV数据行号'])
        self.assertEqual('12',samples[-1]['CSV数据行号'])
        sequences=self.read_csv(bundle.directory/'imu_analysis_sequences.csv')
        self.assertEqual(740,len(sequences))
        self.assertEqual(sequences[0]['时间戳us'],sequences[370]['时间戳us'])
        self.assertEqual('1',sequences[0]['CSV数据行号'])
        self.assertEqual('2',sequences[370]['CSV数据行号'])
        self.assertEqual('accel',sequences[0]['传感器类型'])
        self.assertEqual('gyro',sequences[370]['传感器类型'])
        self.assertFalse((bundle.directory/'imu_camera_matches.csv').exists())
        self.assertFalse((bundle.directory/'segment_boundaries.csv').exists())
        summary=json.loads((bundle.directory/'analysis_summary.json').read_text(encoding='utf-8'))
        self.assertEqual({'imu_sync_ms':1},summary['parameters'])
        self.assertEqual('COMPLETE',json.loads((bundle.directory/'export_status.json').read_text(encoding='utf-8'))['state'])

    def test_source_and_evidence_hashes_match_actual_files(self):
        bundle=self.export()
        for row in self.read_csv(bundle.directory/'source_manifest.csv'):
            self.assertEqual('HASHED',row['状态'])
            self.assertEqual(hashlib.sha256(Path(row['源文件']).read_bytes()).hexdigest(),row['SHA256'])
        for row in self.read_csv(bundle.directory/'evidence_manifest.csv'):
            path=bundle.directory/row['证据文件']
            self.assertEqual(path.stat().st_size,int(row['字节数']))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),row['SHA256'])

    def test_report_links_all_resolve_and_do_not_add_another_html(self):
        bundle=self.export()
        report=generate_html([self.result],self.out/'report.html',self.root,boundary_rows=[],evidence=bundle)
        targets=[]
        class Links(HTMLParser):
            def handle_starttag(self,tag,attrs):
                if tag=='a':targets.append(unquote(dict(attrs)['href']))
        text=report.read_text(encoding='utf-8')
        Links().feed(text)
        self.assertEqual(len(bundle.files),len(targets))
        self.assertTrue(all((report.parent/path).is_file() for path in targets))
        self.assertNotIn('segment-boundaries',text)
        self.assertEqual(1,len(list(self.out.rglob('*.html'))))

    def test_multiple_camera_files_do_not_invent_per_row_source_locations(self):
        other=self.camera.with_name('EGO_SN_camera_left_extra_part0001_pts.csv')
        other.write_bytes(self.camera.read_bytes())
        self.part['cameras']['left_rgb'].append(other)
        self.result=analyze_part(self.part,{})
        bundle=self.export()
        rows=self.read_csv(bundle.directory/'camera_timestamps.csv')
        self.assertEqual(24,len(rows))
        self.assertTrue(all(r['CSV数据行号']=='-' and '来源不唯一' in r['来源说明'] for r in rows))
        self.assertEqual(sorted([str(self.camera),str(other)]),sorted(json.loads(rows[0]['源文件'])))

    def test_same_output_folder_runs_preserve_history_and_are_ignored_by_discovery(self):
        self.out=self.root
        before,error=discover_parts(self.root)
        self.assertFalse(error)
        a,b=self.export(),self.export()
        self.assertNotEqual(a.directory,b.directory)
        after,error=discover_parts(self.root)
        self.assertFalse(error)
        self.assertEqual(before,after)
        self.assertTrue(all(p.is_file() for p in a.files+b.files))

    def test_concurrent_exports_have_independent_complete_directories(self):
        with ThreadPoolExecutor(max_workers=2) as pool:bundles=list(pool.map(lambda _:self.export(),range(2)))
        self.assertNotEqual(bundles[0].directory,bundles[1].directory)
        self.assertTrue(all(json.loads((b.directory/'export_status.json').read_text(encoding='utf-8'))['state']=='COMPLETE' for b in bundles))

    def test_missing_source_is_error_without_fake_hash(self):
        self.imu.unlink()  # This test owns the synthetic fixture.
        with patch('ego_checker.reporting.evidence.time.sleep') as sleep:bundle=self.export()
        self.assertEqual(2,sleep.call_count)
        self.assertTrue(bundle.source_errors)
        row=next(r for r in self.read_csv(bundle.directory/'source_manifest.csv') if r['源文件']==str(self.imu))
        self.assertEqual(('ERROR','-'),(row['状态'],row['SHA256']))
        self.assertIn('第3次',row['说明'])
        self.assertEqual('COMPLETE_WITH_SOURCE_ERRORS',json.loads((bundle.directory/'export_status.json').read_text(encoding='utf-8'))['state'])

    def test_hash_read_retries_and_recovers_on_third_attempt(self):
        original=Path.open
        calls=[]
        def flaky(path,*args,**kwargs):
            if path==self.imu and args and args[0]=='rb':
                calls.append(path)
                if len(calls)<3:raise OSError('temporary failure')
            return original(path,*args,**kwargs)
        with patch.object(Path,'open',flaky),patch('ego_checker.reporting.evidence.time.sleep'):
            row=_source_record(self.imu,{'IMU'},None,False)
        self.assertEqual(3,len(calls))
        self.assertEqual('HASHED',row['状态'])
        self.assertEqual(hashlib.sha256(self.imu.read_bytes()).hexdigest(),row['SHA256'])

    def test_stopped_export_never_reopens_inputs_and_keeps_unverified_manifest(self):
        original=Path.stat
        def guarded(path,*args,**kwargs):
            if path in (self.camera,self.imu):raise AssertionError('must not access source')
            return original(path,*args,**kwargs)
        with patch.object(Path,'stat',guarded):bundle=self.export(run_notice='用户已停止')
        self.assertTrue(all(row['状态']=='UNVERIFIED' and row['SHA256']=='-' for row in self.read_csv(bundle.directory/'source_manifest.csv')))

    def test_cancellation_retains_incomplete_state_and_propagates(self):
        def checkpoint():raise RuntimeError('cancelled')
        with self.assertRaisesRegex(RuntimeError,'cancelled'):self.export(checkpoint=checkpoint)
        status=list(self.out.glob('*/export_status.json'))
        self.assertEqual(1,len(status))
        self.assertEqual('INCOMPLETE',json.loads(status[0].read_text(encoding='utf-8'))['state'])

    def test_write_failure_never_claims_complete(self):
        original=Path.open
        def fail(path,*args,**kwargs):
            if path.name=='camera_timestamps.csv' and args and args[0]=='w':raise OSError('disk failure')
            return original(path,*args,**kwargs)
        with patch.object(Path,'open',fail):
            with self.assertRaisesRegex(OSError,'disk failure'):self.export()
        status=next(self.out.glob('*/export_status.json'))
        self.assertEqual('INCOMPLETE',json.loads(status.read_text(encoding='utf-8'))['state'])

    def test_source_errors_and_unknown_attempts_are_exported_without_guesses(self):
        self.result.imu_error='CSV incomplete after three attempts'
        self.result.invalidate_imu_results()
        bundle=self.export()
        errors=self.read_csv(bundle.directory/'analysis_errors.csv')
        self.assertEqual(self.result.imu_error,errors[0]['IMU读取错误'])
        self.assertEqual([],self.read_csv(bundle.directory/'imu_analysis_sequences.csv'))
        self.assertFalse(any(r['检查项']=='imu_sync' for r in self.read_csv(bundle.directory/'sync_checks.csv')))

    def test_boundary_csv_exists_only_with_actual_boundary_rows(self):
        row={'设备':'EGO','结论':'PASS','前源文件':'first.csv','后源文件':'second.csv'}
        bundle=self.export(boundary_rows=[row])
        self.assertEqual([row],self.read_csv(bundle.directory/'segment_boundaries.csv'))


if __name__=='__main__':unittest.main()
