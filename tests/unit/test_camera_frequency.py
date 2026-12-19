"""相机配置帧率解析：UMI color_camera 键名与既有 color 键名兼容."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]

from ego_checker.data.camera_frequency import resolve_camera_frequency


class CameraFrequencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for part in ('part0001', 'part0002'):
            (self.root/part).mkdir()

    def write_meta(self, streams):
        (self.root/'meta_UMI_SN.json').write_text(
            json.dumps({'streams': streams}), encoding='utf-8')

    def test_umi_color_camera_stream_name_is_accepted(self):
        self.write_meta({
            'color_camera': {
                'fps': 30,
                'file': 'part0001/UMI_SN_camera_color_part0001.mp4',
            },
        })
        first = self.root/'part0001'/'UMI_SN_camera_color_part0001_pts.csv'
        second = self.root/'part0002'/'UMI_SN_camera_color_part0002_pts.csv'
        resolved = resolve_camera_frequency(first, 'color_rgb')
        self.assertEqual(30.0, resolved.rate_hz)
        self.assertEqual('', resolved.error)
        self.assertIn('streams.color_camera.fps', resolved.source)
        # 后续分段没有声明 file，只能靠身份前缀 + 角色名匹配；别名必须同样生效。
        resolved = resolve_camera_frequency(second, 'color_rgb')
        self.assertEqual(30.0, resolved.rate_hz)
        self.assertEqual('', resolved.error)
        self.assertIn('streams.color_camera.fps', resolved.source)

    def test_legacy_color_stream_name_still_resolves(self):
        self.write_meta({'color': {'fps': 25}})
        source = self.root/'part0002'/'UMI_SN_camera_color_part0002_pts.csv'
        resolved = resolve_camera_frequency(source, 'color_rgb')
        self.assertEqual(25.0, resolved.rate_hz)
        self.assertEqual('', resolved.error)


if __name__ == '__main__':
    unittest.main()