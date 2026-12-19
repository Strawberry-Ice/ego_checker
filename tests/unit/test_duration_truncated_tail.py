"""末行时间戳量级异常时时长回退末第二行，负时长不得进入统计总和。"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from ego_checker.app.analyzer import _run_checks
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.reporting.outputs import compute_stats, generate_html

BASE = 1795044782787413
STEP = 33333


def make_result(timestamps):
    camera = CameraData("left_rgb", "左目", Path("camera_left_pts.csv"),
                        timestamps, list(range(len(timestamps))), len(timestamps))
    return PartResult(name="part0012", path=Path("session"),
                      cameras={"left_rgb": camera})


class DurationTruncatedTailTests(unittest.TestCase):
    def test_truncated_tail_uses_second_last_timestamp(self):
        normal = [BASE + i * STEP for i in range(11564)]
        result = make_result(normal + [1795045])
        _run_checks(result, {})
        expected = (normal[-1] - normal[0]) / 1e6
        self.assertAlmostEqual(expected, result.duration_s, places=6)
        self.assertGreater(result.duration_s, 0)
        self.assertIn('1795045', result.duration_note)
        self.assertIn('末第二行', result.duration_note)
        # 帧率按回退后的间隔数计算，仍接近标称 30fps
        self.assertAlmostEqual(30.0, result.fps, delta=0.01)
        stats = compute_stats([result])
        self.assertAlmostEqual(expected, stats['collect_s'], places=6)

    def test_report_shows_duration_basis_note(self):
        normal = [BASE + i * STEP for i in range(100)]
        result = make_result(normal + [1795045])
        _run_checks(result, {})
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = generate_html([result], Path(tmp) / 'r.html', Path(tmp))
            text = path.read_text(encoding='utf-8')
        self.assertIn('时长口径', text)
        self.assertIn('1795045', text)

    def test_normal_tail_keeps_original_duration_and_no_note(self):
        normal = [BASE + i * STEP for i in range(100)]
        result = make_result(normal)
        _run_checks(result, {})
        self.assertAlmostEqual((normal[-1] - normal[0]) / 1e6,
                               result.duration_s, places=6)
        self.assertEqual('', result.duration_note)

    def test_small_backstep_is_not_magnitude_anomaly(self):
        normal = [BASE + i * STEP for i in range(100)]
        result = make_result(normal + [normal[-1] - 1000])
        _run_checks(result, {})
        self.assertEqual('', result.duration_note)
        self.assertAlmostEqual((normal[-1] - 1000 - normal[0]) / 1e6,
                               result.duration_s, places=6)

    def test_two_records_with_bad_tail_have_no_span(self):
        result = make_result([BASE, 1795045])
        _run_checks(result, {})
        self.assertEqual(0.0, result.duration_s)
        self.assertIn('1795045', result.duration_note)
        self.assertEqual(0.0, compute_stats([result])['collect_s'])


if __name__ == '__main__':
    unittest.main()
