"""导出页手机连接校验：所选序列号断开时中止并重新扫描。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from ego_checker.relay import config, mobile_adb  # noqa: E402
from ego_checker.ui.export_view import ExportView  # noqa: E402


class MobileSelectionCheckTests(unittest.TestCase):
    """开始导出前复查下拉框序列号，避免复用扫描后已断开的旧设备。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="export-mobile-")
        self.addCleanup(self._tmp.cleanup)
        settings = Path(self._tmp.name) / "export_settings.json"
        patcher = patch.object(config, "EXPORT_SETTINGS", settings)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.scans = []
        scan_patcher = patch.object(
            ExportView, "_scan_mobile", lambda _self: self.scans.append(True))
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            self.view = ExportView()
        self.addCleanup(self.view.deleteLater)
        self.addCleanup(self.view.shutdown)
        self.view.ed_out.setText(self._tmp.name)
        for box in (self.view.chk_app, self.view.chk_sdk,
                    self.view.chk_firmware, self.view.chk_incremental):
            box.setChecked(False)
        self.view.chk_mobile.setChecked(True)
        self.view.cmb_mobile.addItem("Pixel 7 · OLD", "OLD")
        self.scans.clear()

        self.warnings = []
        warning_patcher = patch.object(
            QMessageBox, "warning",
            lambda *_args, **_kwargs: self.warnings.append(_args[2]))
        warning_patcher.start()
        self.addCleanup(warning_patcher.stop)

    def _build(self, states, adb="adb", wireless=""):
        with patch.object(mobile_adb, "find_adb", return_value=adb), \
                patch.object(mobile_adb, "device_state_map",
                             return_value=states), \
                patch.object(mobile_adb, "ensure_wireless_serial",
                             return_value=wireless):
            return self.view._build_request()

    def test_connected_serial_builds_request(self):
        request = self._build({"OLD": "device"})
        self.assertIsNotNone(request)
        self.assertEqual(request.mobile_serials, ["OLD"])
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.scans, [])

    def test_missing_serial_aborts_and_rescans(self):
        request = self._build({})
        self.assertIsNone(request)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("不在 adb 设备列表", self.warnings[0])
        self.assertIn("OLD", self.warnings[0])
        self.assertTrue(self.scans)

    def test_disconnected_serial_auto_connects_wireless(self):
        endpoint = "192.168.1.105:41303"
        request = self._build({}, wireless=endpoint)
        self.assertIsNotNone(request)
        self.assertEqual(request.mobile_serials, [endpoint])
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.view.cmb_mobile.currentData(), endpoint)

    def test_unauthorized_serial_aborts_with_authorization_hint(self):
        request = self._build({"OLD": "unauthorized"})
        self.assertIsNone(request)
        self.assertIn("未授权", self.warnings[0])
        self.assertTrue(self.scans)

    def test_missing_adb_aborts_without_rescan(self):
        request = self._build({}, adb="")
        self.assertIsNone(request)
        self.assertIn("未找到 adb", self.warnings[0])
        self.assertEqual(self.scans, [])


if __name__ == "__main__":
    unittest.main()
