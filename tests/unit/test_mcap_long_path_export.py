"""MCAP 时间戳导出：深层目录接近 MAX_PATH 时仍能写入。"""
import os
import tempfile
from pathlib import Path
import unittest

from ego_checker.data.mcap import _long_path, save_mcap_stream_timestamp_csv


class LongPathExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        # rmtree 同样受 MAX_PATH 限制，逐层用长路径前缀删除。
        for current, dirs, files in os.walk(_long_path(self.root), topdown=False):
            for name in files:
                os.unlink(os.path.join(current, name))
            for name in dirs:
                os.rmdir(os.path.join(current, name))
        self._tmp.cleanup()

    def _deep_mcap(self, length_target=260):
        """构造嵌套目录，使导出临时文件路径超过 MAX_PATH."""
        directory = self.root / 'EGOViewer_v2.0.22_202611111637_67e007de_win_x64' / 'data' \
            / 'recordings' / 'EGO_Pro_EP11345679_Joint_2_20261111_173632' \
            / 'WristCam-L-1-L_BM2H864007P_20261111_173632' / 'part0001'
        os.makedirs(_long_path(directory), exist_ok=True)
        mcap = directory / 'WristCam-L-1-L_BM2H864007P_20261111_173632_part0001.mcap'
        with open(_long_path(mcap), 'wb') as stream:
            stream.write(b'')
        return mcap

    def test_export_succeeds_beyond_max_path(self):
        mcap = self._deep_mcap()
        temp_path = mcap.with_name(f'{mcap.stem}_camera_left_sei.csv.tmp')
        self.assertGreaterEqual(len(os.path.abspath(temp_path)), 260,
                                '构造的路径未触及 MAX_PATH，测试无效')
        out = save_mcap_stream_timestamp_csv(mcap, 'left_rgb', [1, 2, 3])
        with open(_long_path(out), encoding='utf-8') as stream:
            lines = stream.read().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], 'frame_index,timestamp_us')
        self.assertEqual(lines[-1], '3,3')

    def test_export_overwrites_existing_atomically(self):
        mcap = self._deep_mcap()
        save_mcap_stream_timestamp_csv(mcap, 'right_rgb', [7])
        out = save_mcap_stream_timestamp_csv(mcap, 'right_rgb', [8, 9])
        with open(_long_path(out), encoding='utf-8') as stream:
            lines = stream.read().splitlines()
        self.assertEqual(lines, ['frame_index,timestamp_us', '1,8', '2,9'])
        self.assertFalse(os.path.exists(_long_path(out.with_name(out.name + '.tmp'))))


if __name__ == '__main__':
    unittest.main()
