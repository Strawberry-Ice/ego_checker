"""导出完成后的文件缺失检查：手机 App（Android/iOS）与电脑端分类。"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ego_checker.relay import export_check  # noqa: E402


class TestMissingItems(unittest.TestCase):
    def test_mobile_app_missing_reported(self):
        summary = {"phones": [{"phone": "Pixel 7", "app_files": 0, "bundles": []}]}
        got = export_check.missing_items("/tmp/export", ["mobile"], summary)
        self.assertIn("Pixel 7 的 App 日志（Android/iOS）", got)

    def test_mobile_app_present_no_missing(self):
        summary = {"phones": [{"phone": "Pixel 7", "app_files": 1, "bundles": []}]}
        self.assertEqual(
            export_check.missing_items("/tmp/export", ["mobile"], summary), [])

    def test_mobile_without_phone_summary_reported(self):
        got = export_check.missing_items("/tmp/export", ["mobile"], {"phones": []})
        self.assertIn("手机 App 日志（Android/iOS）：未找到手机导出包", got)

    def test_local_app_missing_and_present(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("电脑端 App 日志（app/）",
                          export_check.missing_items(d, ["app"]))
            os.makedirs(os.path.join(d, "app"))
            with open(os.path.join(d, "app", "EGOViewer_test.log"), "w") as fh:
                fh.write("x")
            self.assertEqual(export_check.missing_items(d, ["app"]), [])

    def test_local_app_not_checked_when_mobile_selected(self):
        summary = {"phones": [{"phone": "Pixel 7", "app_files": 1, "bundles": []}]}
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                export_check.missing_items(d, ["app", "mobile"], summary), [])

    def test_sdk_missing_and_present(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("电脑端 SDK 日志（sdk/）",
                          export_check.missing_items(d, ["sdk"]))
            os.makedirs(os.path.join(d, "sdk"))
            with open(os.path.join(d, "sdk", "OrbbecSDK.log.txt"), "w") as fh:
                fh.write("x")
            self.assertEqual(export_check.missing_items(d, ["sdk"]), [])

    def test_firmware_checked_on_disk_not_phone_summary(self):
        summary = {"phones": [{
            "phone": "Pixel 7",
            "app_files": 1,
            "bundles": [{"devices": [{"group": "SN1", "files": 3}]}],
        }]}
        with tempfile.TemporaryDirectory() as d:
            self.assertIn(
                "设备固件日志（firmware/）",
                export_check.missing_items(d, ["firmware", "mobile"], summary))
            os.makedirs(os.path.join(d, "firmware", "SN1"))
            with open(os.path.join(d, "firmware", "SN1", "orbbec.log"), "w") as fh:
                fh.write("x")
            self.assertEqual(
                export_check.missing_items(d, ["firmware", "mobile"], summary), [])


class TestWriteMissingReport(unittest.TestCase):
    def test_writes_list(self):
        with tempfile.TemporaryDirectory() as d:
            path = export_check.write_missing_report(d, ["A 缺失", "B 缺失"])
            self.assertTrue(os.path.isfile(path))
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("A 缺失", text)
            self.assertIn("B 缺失", text)

    def test_no_missing_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(export_check.write_missing_report(d, []), "")
            self.assertEqual(os.listdir(d), [])


if __name__ == "__main__":
    unittest.main()
