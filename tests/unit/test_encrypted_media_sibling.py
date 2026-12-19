"""主 MP4 非有效媒体时按证据改用同名 .dec 解密副本；不猜测、不改写源文件。"""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.media.video import decrypted_media_sibling, resolve_camera_mp4s

FTYP = struct.pack('>I4s', 24, b'ftyp') + b'mp42' + b'\x00' * 12
CIPHER = bytes(range(256)) * 4


class DecryptedSiblingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.primary = self.dir / 'EGO_SN001_20261109_182713_camera_left_part0001.mp4'
        self.sibling = self.dir / (self.primary.name + '.dec')
        self.pts = self.dir / 'EGO_SN001_20261109_182713_camera_left_part0001_pts.csv'
        self.pts.write_text('timestamp_us\n1\n', encoding='utf-8')

    def test_cipher_primary_valid_sibling_uses_sibling(self):
        self.primary.write_bytes(CIPHER)
        self.sibling.write_bytes(FTYP)
        self.assertEqual(decrypted_media_sibling(self.primary), self.sibling)
        resolved = resolve_camera_mp4s({'left_rgb': self.pts})
        self.assertEqual(resolved['left_rgb'], [self.sibling])

    def test_valid_primary_keeps_primary(self):
        self.primary.write_bytes(FTYP)
        self.sibling.write_bytes(CIPHER)
        self.assertIsNone(decrypted_media_sibling(self.primary))
        resolved = resolve_camera_mp4s({'left_rgb': self.pts})
        self.assertEqual(resolved['left_rgb'], [self.primary])

    def test_both_valid_keeps_primary(self):
        self.primary.write_bytes(FTYP)
        self.sibling.write_bytes(FTYP)
        self.assertIsNone(decrypted_media_sibling(self.primary))

    def test_both_invalid_keeps_primary(self):
        self.primary.write_bytes(CIPHER)
        self.sibling.write_bytes(CIPHER)
        self.assertIsNone(decrypted_media_sibling(self.primary))

    def test_missing_sibling_keeps_primary(self):
        self.primary.write_bytes(CIPHER)
        self.assertIsNone(decrypted_media_sibling(self.primary))
        resolved = resolve_camera_mp4s({'left_rgb': self.pts})
        self.assertEqual(resolved['left_rgb'], [self.primary])


if __name__ == '__main__':
    unittest.main()
