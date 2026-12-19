"""Exercise public reporting entry points without automatic data exports."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'src'),str(ROOT)]
from ego_checker.app.cli import run_cli
from ego_checker.app.analyzer import run_analysis, apply_whitelist
from ego_checker.app.workflow import AnalysisTask
from ego_checker.reporting.outputs import compute_stats
from tests.fixtures.recording_fixture import create_recording_fixture


class ReportOnlyTests(unittest.TestCase):
    def test_normal_and_dropped_recordings_keep_analysis_verdicts_and_html_only(self):
        with tempfile.TemporaryDirectory() as folder:
            data = create_recording_fixture(Path(folder) / 'input')
            original = {p: p.read_bytes() for p in data.rglob('*') if p.is_file()}
            results, error = run_analysis(data, {})
            self.assertFalse(error)
            self.assertEqual([r.business_status for r in results], ['PASS', 'FAIL'])
            good, bad = results
            self.assertTrue(good.frame_count.passed)
            self.assertTrue(good.row_align.passed)
            self.assertTrue(all(check.passed for check in good.cam_sync.values()))
            self.assertTrue(all(check.passed for check in good.imu_sync.values()))
            self.assertFalse(bad.frame_count.passed)
            self.assertFalse(bad.rgb_drop['right_rgb'].passed)
            self.assertEqual([bad.cameras[role].count for role in ('left_rgb', 'right_rgb')], [60, 58])
            out = Path(folder) / 'reports'
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run_cli([str(data), '--out', str(out)]), 1)
            files = list(out.iterdir())
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].suffix, '.html')
            html = files[0].read_text(encoding='utf-8')
            self.assertNotIn('录制起止容差', html)
            self.assertNotIn('音频包裹容差阈值', html)
            self.assertIn('音视频包裹与相机文件校验', html)
            for result in results:
                self.assertIn(result.name, html)
            self.assertIn("data-filter-status='pass'", html)
            self.assertIn("data-filter-status='issue'", html)
            self.assertIn('id="wide-mode"', html)
            self.assertIn('id="back-to-top"', html)
            self.assertIn('position:fixed;right:max(22px,calc((100vw - 1280px)/2 + 22px));z-index:1000;', html)
            self.assertIn("window.addEventListener('scroll', updateBackToTop", html)
            self.assertIn("window.scrollTo({top:0, behavior:'smooth'})", html)
            self.assertEqual(original, {p: p.read_bytes() for p in data.rglob('*') if p.is_file()})

    def test_whitelist_matches_actual_part_name_and_preserves_fault_details(self):
        with tempfile.TemporaryDirectory() as folder:
            data = create_recording_fixture(Path(folder) / 'input')
            results, error = run_analysis(data, {})
            self.assertFalse(error)
            bad = results[1]
            self.assertEqual(compute_stats(results)['abnormal'], 1)
            apply_whitelist(results, {bad.name})
            self.assertFalse(results[0].whitelisted)
            self.assertTrue(bad.whitelisted)
            self.assertFalse(bad.frame_count.passed)
            self.assertFalse(bad.rgb_drop['right_rgb'].passed)
            stats = compute_stats(results)
            self.assertEqual(stats['whitelisted'], 1)
            self.assertEqual(stats['abnormal'], 0)

    def test_diagnostic_entry_only_adds_html(self):
        with tempfile.TemporaryDirectory() as folder:
            data=create_recording_fixture(Path(folder)/'input',include_drops=False)
            before=set(data.rglob('*'))
            env=dict(os.environ,PYTHONIOENCODING='utf-8')
            result=subprocess.run([sys.executable,'-B',str(ROOT/'tools/diagnostics/generate_report.py'),str(data)],
                                  cwd=ROOT,env=env,capture_output=True,text=True,encoding='utf-8',timeout=30)
            self.assertEqual(0,result.returncode,result.stderr)
            added=set(data.rglob('*'))-before
            self.assertEqual(1,len(added))
            self.assertEqual('.html',next(iter(added)).suffix)

    def test_report_write_failure_does_not_claim_csv_success(self):
        with tempfile.TemporaryDirectory() as folder:
            data=create_recording_fixture(Path(folder)/'input',include_drops=False)
            out=Path(folder)/'reports'
            log=io.StringIO()
            with patch('ego_checker.reporting.outputs.generate_html',side_effect=OSError('injected write error')),redirect_stdout(log):
                self.assertEqual(2,run_cli([str(data),'--out',str(out)]))
            self.assertIn('injected write error',log.getvalue())
            self.assertNotIn('CSV',log.getvalue())
            self.assertEqual([],list(out.iterdir()))

    def test_gui_failure_callback_does_not_publish_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            data=create_recording_fixture(Path(folder)/'input',include_drops=False)
            out=Path(folder)/'reports';done=[];failed=[]
            task=AnalysisTask(data,out,{}, {},log=lambda *a:None,progress=lambda *a:None,
                              done=lambda *a:done.append(a),failed=failed.append,stopped=lambda:None)
            with patch('ego_checker.reporting.outputs.generate_html',side_effect=OSError('injected write error')):
                task.run()
            self.assertFalse(done)
            self.assertEqual(1,len(failed))
            self.assertIn('injected write error',failed[0])
            self.assertEqual([],list(out.iterdir()))
