"""mobile_adb：多设备分组清点、目录结构整理、异常提示（不依赖真机）。"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ego_checker.relay import mobile_adb  # noqa: E402


def _make_bundle(path, devices=("OBC168DEFAULT-20261014_172339_892-71e10790",),
                 app_files=("app/ego-viewer-2026-10-14.log",)):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name in app_files:
            z.writestr(name, "x")
        z.writestr("sdk/OrbbecSDK.log.txt", "x")
        z.writestr("diagnostics/crash-diagnostics.zip", "x")
        for dev in devices:
            z.writestr(f"firmware/{dev}/orbbec.log", "x")
            z.writestr(f"firmware/{dev}/messages.log", "x")
            z.writestr(f"firmware/{dev}/app/ego-viewer-2026-10-14.log", "x")
            z.writestr(f"firmware/{dev}/sdk/OrbbecSDK.log.txt", "x")


class TestSummarize(unittest.TestCase):
    def test_groups_by_device_and_counts_app_files(self):
        with tempfile.TemporaryDirectory() as d:
            _make_bundle(os.path.join(d, "Pixel 7", "最新导出包.zip"))
            res = mobile_adb.summarize(d)
            self.assertEqual(len(res["phones"]), 1)
            phone = res["phones"][0]
            self.assertEqual(phone["phone"], "Pixel 7")
            self.assertEqual(len(phone["bundles"]), 1)
            bundle = phone["bundles"][0]
            self.assertEqual(bundle["app_files"], 1)     # 顶层与设备分组同名快照去重
            self.assertEqual(len(bundle["devices"]), 1)
            self.assertEqual(bundle["devices"][0]["files"], 4)

    def test_multi_device_bundle_reports_every_group(self):
        with tempfile.TemporaryDirectory() as d:
            _make_bundle(
                os.path.join(d, "Pixel 7", "最新导出包.zip"),
                devices=("SNA-20261014_172339_892-aaa",
                         "SNB-20261014_172339_892-bbb"))
            res = mobile_adb.summarize(d)
            groups = [g["group"] for g in res["phones"][0]["bundles"][0]["devices"]]
            self.assertEqual(groups, ["SNA-20261014_172339_892-aaa",
                                      "SNB-20261014_172339_892-bbb"])

    def test_bundle_without_device_logs(self):
        with tempfile.TemporaryDirectory() as d:
            _make_bundle(
                os.path.join(d, "Pixel 7", "最新导出包.zip"),
                devices=())
            res = mobile_adb.summarize(d)
            self.assertEqual(res["phones"][0]["bundles"][0]["devices"], [])

    def test_broken_zip_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "Pixel 7", "坏包.zip")
            os.makedirs(os.path.dirname(zp))
            with open(zp, "wb") as fh:
                fh.write(b"not a zip")
            res = mobile_adb.summarize(d)
            self.assertEqual(res["phones"][0]["bundles"][0]["error"], "不是有效的 zip")

    def test_missing_root_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(mobile_adb.summarize(d), {"phones": []})


class TestFirmwareGroupNaming(unittest.TestCase):
    def test_direct_device_group(self):
        self.assertEqual(
            mobile_adb._device_group_of(
                "firmware/AZLV961004Y-20261020_100206_680-66437f2d/orbbec.log"),
            "AZLV961004Y-20261020_100206_680-66437f2d")

    def test_persisted_is_source_not_device(self):
        # 实测包结构：firmware/persisted/<SN>-.../，不能把 persisted 当成设备
        self.assertEqual(
            mobile_adb._device_group_of(
                "firmware/persisted/AZLV961004Y-20261020_100206_680-66437f2d/"
                "orbbec_2026-10-19.log"),
            "AZLV961004Y-20261020_100206_680-66437f2d")

    def test_persisted_bundle_groups_by_real_device(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "Pixel 7", "persisted包.zip")
            os.makedirs(os.path.dirname(zp))
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("app/ego-viewer-2026-10-20.log", "x")
                for f in ("orbbec.log", "dmesg.txt", "event.log"):
                    z.writestr(f"firmware/persisted/SNX-20261020_100206_680-aaa/{f}", "x")
            res = mobile_adb.summarize(d)
            devs = res["phones"][0]["bundles"][0]["devices"]
            self.assertEqual(devs, [{"group": "SNX-20261020_100206_680-aaa",
                                     "files": 3}])


class TestFlatLayout(unittest.TestCase):
    """平铺结构下，电脑端的 app/sdk/firmware 与手机目录同级，不能互相误认。"""

    def test_pc_dirs_ignored_by_summarize(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("app", "sdk", "firmware"):
                os.makedirs(os.path.join(d, name))
                open(os.path.join(d, name, "x.log"), "w").write("x")
            self.assertEqual(mobile_adb.summarize(d), {"phones": []})

    def test_phone_dir_detected_alongside_pc_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("app", "sdk", "firmware"):
                os.makedirs(os.path.join(d, name))
            _make_bundle(os.path.join(d, "Pixel 7", "最新导出包.zip"))
            res = mobile_adb.summarize(d)
            self.assertEqual([p["phone"] for p in res["phones"]], ["Pixel 7"])

    def test_phone_with_only_app_logs_is_detected(self):
        """设备固件移到导出根 firmware/ 后，机型目录只剩 app/ 也要被清点。"""
        with tempfile.TemporaryDirectory() as d:
            app_dir = os.path.join(d, "Pixel 7", "app")
            os.makedirs(app_dir)
            with open(os.path.join(app_dir, "ego-viewer-2026-12-04.log"),
                      "w", encoding="utf-8") as fh:
                fh.write("x")
            res = mobile_adb.summarize(d)
            self.assertEqual(len(res["phones"]), 1)
            self.assertEqual(res["phones"][0]["phone"], "Pixel 7")
            self.assertEqual(res["phones"][0]["app_files"], 1)


class TestFirmwareLogsSource(unittest.TestCase):
    """历史机型目录平铺结构仍可清点：<机型>/<SN>-<时间戳>/ 与旧子目录。"""

    def _mk_fw(self, root, group, sub_dir=None):
        """在机型目录（或其下的旧结构子目录）里造一个设备分组。"""
        base = os.path.join(root, "Pixel 7")
        if sub_dir:
            base = os.path.join(base, sub_dir)
        d = os.path.join(base, group)
        os.makedirs(os.path.join(d, "app"))
        os.makedirs(os.path.join(d, "sdk"))
        for name in ("orbbec_2026-10-19.log", "dmesg.txt",
                     "app/ego-viewer-2026-10-20.log", "sdk/OrbbecSDK.log.txt"):
            with open(os.path.join(d, name), "w") as fh:
                fh.write("x")
        return d

    def test_flat_device_dir_becomes_device_group(self):
        with tempfile.TemporaryDirectory() as d:
            self._mk_fw(d, "AZLV961004Y-20261020_100206_680-66437f2d")
            res = mobile_adb.summarize(d)
            bundles = res["phones"][0]["bundles"]
            self.assertEqual(len(bundles), 1)
            b = bundles[0]
            self.assertEqual(b["source"], "dir")
            self.assertEqual(b["devices"],
                             [{"group": "AZLV961004Y-20261020_100206_680-66437f2d",
                               "files": 4}])

    def test_bare_serial_device_dir_recognized(self):
        """新版展开目录是裸序列号（AZLV96100A7），也要算设备，不能漏清点。"""
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "Pixel 7")
            os.makedirs(os.path.join(base, "AZLV96100A7"))
            with open(os.path.join(base, "AZLV96100A7", "orbbec.log"), "w") as fh:
                fh.write("x")
            os.makedirs(os.path.join(base, "app"))
            with open(os.path.join(base, "app", "ego-viewer-2026-11-24.log"), "w") as fh:
                fh.write("x")
            os.makedirs(os.path.join(base, "diagnostics"))
            res = mobile_adb.summarize(d)
            phone = res["phones"][0]
            self.assertEqual(phone["app_files"], 1)
            self.assertEqual(
                [g for b in phone["bundles"] for g in b["devices"]],
                [{"group": "AZLV96100A7", "files": 1}])

    def test_zip_group_deduplicated_after_flat_extract(self):
        """同一 SN 已解成裸目录时，zip 里的完整分组不再重复报一遍。"""
        with tempfile.TemporaryDirectory() as d:
            self._mk_fw(d, "AZLV961004Y-20261020_100206_680-66437f2d")
            _make_bundle(
                os.path.join(d, "Pixel 7", "最新导出包.zip"),
                devices=("AZLV961004Y-20261020_100206_680-66437f2d",))
            res = mobile_adb.summarize(d)
            phone = res["phones"][0]
            self.assertEqual(
                [g["group"] for b in phone["bundles"] for g in b["devices"]],
                ["AZLV961004Y-20261020_100206_680-66437f2d"])

    def test_legacy_firmware_logs_dir_still_counted(self):
        """旧结构实例（固件日志/<SN>）仍应被识别，避免历史目录清点不到。"""
        with tempfile.TemporaryDirectory() as d:
            self._mk_fw(d, "AZLV961004Y-20261020_100206_680-66437f2d",
                        sub_dir="固件日志")
            res = mobile_adb.summarize(d)
            groups = [g["group"] for b in res["phones"][0]["bundles"]
                      for g in b["devices"]]
            self.assertEqual(groups, ["AZLV961004Y-20261020_100206_680-66437f2d"])

    def test_flat_dir_and_zip_listed_separately(self):
        with tempfile.TemporaryDirectory() as d:
            self._mk_fw(d, "SNA-20261014_172339_892-aaa")
            _make_bundle(os.path.join(d, "Pixel 7", "最新导出包.zip"),
                         devices=("SNB-20261014_172339_892-bbb",))
            res = mobile_adb.summarize(d)
            bundles = res["phones"][0]["bundles"]
            sources = sorted(b["source"] for b in bundles)
            self.assertEqual(sources, ["dir", "zip"])
            groups = sorted(b["devices"][0]["group"] for b in bundles)
            self.assertEqual(groups, ["SNA-20261014_172339_892-aaa",
                                      "SNB-20261014_172339_892-bbb"])

    def test_empty_phone_dir_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "Pixel 7", "sdk日志"))
            self.assertEqual(mobile_adb.summarize(d), {"phones": []})


class TestExtractBundleDevices(unittest.TestCase):
    """导出包内 firmware/<SN>-<ts>/ 按设备解到导出根 firmware/<SN>/。"""

    def _zip(self, path, groups, extra=True):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with zipfile.ZipFile(path, "w") as z:
            if extra:
                z.writestr("app/ego-viewer-2026-11-09.log", "x")
                z.writestr("sdk/OrbbecSDK.log.txt", "x")
                z.writestr("diagnostics/crash-diagnostics.zip", "x")
            for g in groups:
                z.writestr(f"firmware/{g}/orbbec_2026-11-09.log", "x")
                z.writestr(f"firmware/{g}/dmesg.txt", "x")
                z.writestr(f"firmware/{g}/app/ego-viewer-2026-11-09.log", "x")

    def test_each_device_unpacked_flat_by_serial(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "手机导出包.zip")
            groups = ("MAIN123-20261109_153234_206-aaaa",
                      "SLAVE9-20261109_153234_206-bbbb")
            self._zip(zp, groups)
            phone = os.path.join(d, "Pixel 7")
            out = mobile_adb.extract_bundle_devices(zp, phone)
            fw_root = os.path.join(d, "firmware")
            # 目录名是序列号，不带时间戳；设备落在导出根 firmware/ 下
            self.assertEqual(sorted(os.path.basename(x) for x in out),
                             ["MAIN123", "SLAVE9"])
            self.assertEqual(sorted(os.listdir(fw_root)), ["MAIN123", "SLAVE9"])
            self.assertFalse(os.path.exists(os.path.join(phone, "SLAVE9")))
            dev = os.path.join(fw_root, "SLAVE9")
            self.assertTrue(os.path.isfile(os.path.join(dev, "orbbec_2026-11-09.log")))
            # App 日志统一提到机型目录，设备目录只留固件日志
            self.assertFalse(os.path.isdir(os.path.join(dev, "app")))
            self.assertTrue(os.path.isfile(os.path.join(phone, "app", "ego-viewer-2026-11-09.log")))
            # 包内 sdk 落到 sdk日志/，不会和电脑端 sdk/ 混在一起
            self.assertTrue(os.path.isfile(os.path.join(phone, "sdk日志", "OrbbecSDK.log.txt")))
            self.assertFalse(os.path.exists(os.path.join(phone, "sdk")))
            self.assertTrue(os.path.isfile(
                os.path.join(phone, "diagnostics", "crash-diagnostics.zip")))

    def test_new_layout_app_log_hoisted_from_latest_device_group(self):
        """新版包只有 firmware/<SN>-…/app/：提到 <机型>/app/，并只取最新快照。"""
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "ego-logs-group-20261124_170522_224.zip")
            with zipfile.ZipFile(zp, "w") as z:
                for grp, stamp, text in (
                        ("DEV1-20261124_165949_379-aaaa", "old", "old"),
                        ("DEV2-20261124_170205_843-bbbb", "new", "new")):
                    z.writestr(f"firmware/{grp}/orbbec.log", text)
                    z.writestr(f"firmware/{grp}/app/ego-viewer-2026-11-24.log",
                               f"{text}-app")
                    z.writestr(f"firmware/{grp}/diagnostics/crash.zip",
                               f"{text}-diag")
                    z.writestr(f"firmware/{grp}/sdk/OrbbecSDK.log.txt",
                               f"{text}-sdk")
            phone = os.path.join(d, "Pixel 7")
            out = mobile_adb.extract_bundle_devices(zp, phone)
            self.assertEqual(sorted(os.path.basename(x) for x in out),
                             ["DEV1", "DEV2"])
            app = os.path.join(phone, "app", "ego-viewer-2026-11-24.log")
            self.assertTrue(os.path.isfile(app))
            with open(app, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "new-app")   # 17:02 的最新快照
            # 设备目录不带 app/sdk/diagnostics，避免三台设备各一份相同 App 日志
            for dev in ("DEV1", "DEV2"):
                for sub in ("app", "sdk", "diagnostics"):
                    self.assertFalse(
                        os.path.exists(os.path.join(d, "firmware", dev, sub)))
            with open(os.path.join(phone, "sdk日志", "OrbbecSDK.log.txt"),
                      encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "new-sdk")
            with open(os.path.join(phone, "diagnostics", "crash.zip"),
                      encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "new-diag")

    def test_same_device_multiple_snapshots_keeps_newest(self):
        """同一台设备的多个历史快照，只解最新的那一个（避免三份一样的日志）。"""
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "手机导出包.zip")
            self._zip(zp, (
                "AZL9861004V-20260804_231335_783-cb83aee7",
                "AZL9861004V-20261109_150910_414-d7997f8b",
                "AZL9861004V-20261109_153234_206-6f342b60",
            ))
            phone = os.path.join(d, "Pixel 7")
            out = mobile_adb.extract_bundle_devices(zp, phone)
            self.assertEqual([os.path.basename(x) for x in out], ["AZL9861004V"])
            # 解出来的是最新那份（内容标记按快照区分）
            self.assertTrue(os.path.isdir(
                os.path.join(d, "firmware", "AZL9861004V")))
            self.assertEqual(
                [n for n in os.listdir(os.path.join(d, "firmware"))
                 if n.startswith("AZL9861004V")], ["AZL9861004V"])
            self.assertFalse(
                any(n.startswith("AZL9861004V") for n in os.listdir(phone)))

    def test_persisted_source_is_not_a_device(self):
        """firmware/persisted/<SN>-… 仍按真实设备解，persisted 不是设备名。"""
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "包.zip")
            os.makedirs(os.path.dirname(zp), exist_ok=True)
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("firmware/persisted/DEV123-20261109_153234_206-cccc/orbbec.log", "x")
            phone = os.path.join(d, "Pixel 7")
            out = mobile_adb.extract_bundle_devices(zp, phone)
            self.assertEqual([os.path.basename(x) for x in out], ["DEV123"])
            self.assertNotIn("persisted", os.listdir(os.path.join(d, "firmware")))

    def test_existing_device_dir_merges_without_overwriting(self):
        """同一 SN 已有固件目录时并入，不覆盖已有文件。"""
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "手机导出包.zip")
            self._zip(zp, ("DEV1-20261109_153234_206-aaaa",))
            existing = os.path.join(d, "firmware", "DEV1",
                                    "orbbec_2026-11-09.log")
            os.makedirs(os.path.dirname(existing))
            with open(existing, "w", encoding="utf-8") as fh:
                fh.write("keep")
            out = mobile_adb.extract_bundle_devices(
                zp, os.path.join(d, "Pixel 7"))
            self.assertEqual([os.path.basename(x) for x in out], ["DEV1"])
            with open(existing, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "keep")
            self.assertTrue(os.path.isfile(
                os.path.join(d, "firmware", "DEV1", "orbbec_2026-11-09_2.log")))

    def test_bad_zip_returns_empty_without_raising(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "bad.zip")
            with open(zp, "wb") as fh:
                fh.write(b"not a zip")
            phone = os.path.join(d, "Pixel 7")
            os.makedirs(phone)
            self.assertEqual(mobile_adb.extract_bundle_devices(zp, phone), [])


class TestPullAllBundle(unittest.TestCase):
    """没有 adb 时，本地手机导出包也能导入 Android App 日志与设备固件。"""

    def _zip(self, path):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("firmware/DEV1-20261124_170205_843-aaaa/orbbec.log", "fw")
            z.writestr("firmware/DEV1-20261124_170205_843-aaaa/app/"
                       "ego-viewer-2026-11-24.log", "android-app")
            z.writestr("firmware/DEV1-20261124_170205_843-aaaa/sdk/"
                       "OrbbecSDK.log.txt", "sdk")
            z.writestr("firmware/DEV1-20261124_170205_843-aaaa/diagnostics/"
                       "crash.zip", "diag")

    def test_bundle_only_imports_android_app_without_adb(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "ego-logs-group-20261124_170522_224.zip")
            self._zip(zp)
            dest = os.path.join(d, "out")
            res = mobile_adb.pull_all("", "", dest, bundle_zip=zp)
            self.assertEqual(len(res["app"]), 1)
            self.assertEqual(os.path.basename(res["app"][0]),
                             "ego-viewer-2026-11-24.log")
            self.assertTrue(os.path.isfile(
                os.path.join(dest, "手机", "app", "ego-viewer-2026-11-24.log")))
            self.assertTrue(os.path.isfile(
                os.path.join(dest, "firmware", "DEV1", "orbbec.log")))
            self.assertFalse(os.path.exists(os.path.join(dest, "手机", "DEV1")))
            self.assertEqual(res["sdk"], [])
            self.assertEqual(res["firmware"], [])

    def test_bundle_without_app_log_raises(self):
        """包里只有固件、没有 app/ 时不能静默成功。"""
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "firmware-only.zip")
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("firmware/DEV1-20261124_170205_843-aaaa/orbbec.log", "fw")
            dest = os.path.join(d, "out")
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("", "", dest, bundle_zip=zp)
            self.assertIn("App 日志（Android/iOS）", str(ctx.exception))


class TestPullFirmwareFlat(unittest.TestCase):
    """手机侧 firmware_logs 缓存按 SN 并入导出根 firmware/，不留在机型目录。"""

    PUBLIC_DIR = "/sdcard/Download/EgoViewer/firmware_logs"
    LEGACY_DIR = "/sdcard/Android/data/com.egoviewer.app/files/firmware_logs"

    def _payload(self, root):
        grp = os.path.join(root, "AZL9861004V-20261109_153234_206-aaaa")
        os.makedirs(os.path.join(grp, "app"))
        os.makedirs(os.path.join(grp, "sdk"))
        with open(os.path.join(grp, "orbbec.log"), "w",
                  encoding="utf-8") as fh:
            fh.write("fw")
        with open(os.path.join(grp, "app", "ego-viewer.log"), "w",
                  encoding="utf-8") as fh:
            fh.write("app")
        with open(os.path.join(grp, "sdk", "OrbbecSDK.log.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("sdk")
        return grp

    def test_public_download_dir_is_bundle_search_source(self):
        """App 1.0.9+ 公共目录 firmware_logs 里的导出 zip 自动参与搜索。"""
        self.assertEqual(mobile_adb.REMOTE_DIRS["firmware_logs"],
                         self.PUBLIC_DIR)
        self.assertIn(self.PUBLIC_DIR, mobile_adb.BUNDLE_SEARCH_DIRS)
        self.assertIn(self.LEGACY_DIR, mobile_adb.FIRMWARE_LOG_DIRS)

    def test_legacy_groups_merge_into_firmware_root_and_hoist_phone_logs(self):
        with tempfile.TemporaryDirectory() as d:
            payload = os.path.join(d, "payload")
            self._payload(payload)

            fw_root = os.path.join(d, "out", "firmware")
            phone_root = os.path.join(d, "out", "Pixel 7")
            pulls = []

            def fake_run(_adb, args, timeout=20.0, cancel_event=None):
                pulls.append(args[-2])
                if args[-2] == self.LEGACY_DIR:
                    shutil.copytree(payload, args[-1])
                    return subprocess.CompletedProcess(args, 0, b"", b"")
                return subprocess.CompletedProcess(
                    args, 1, b"", b"adb: error: remote object does not exist")

            with unittest.mock.patch.object(mobile_adb, "_run", fake_run):
                got = mobile_adb._pull_firmware_flat(
                    "adb", "SN", fw_root, phone_root, "Pixel 7",
                    lambda _t: None)

            self.assertEqual(pulls, [self.LEGACY_DIR])
            self.assertTrue(os.path.isfile(
                os.path.join(fw_root, "AZL9861004V", "orbbec.log")))
            self.assertFalse(os.path.exists(
                os.path.join(phone_root, "AZL9861004V")))
            self.assertTrue(os.path.isfile(
                os.path.join(phone_root, "app", "ego-viewer.log")))
            self.assertTrue(os.path.isfile(
                os.path.join(phone_root, "sdk日志", "OrbbecSDK.log.txt")))
            self.assertTrue(any(path.endswith("orbbec.log") for path in got))

    def test_missing_legacy_dir_is_skipped(self):
        """旧版目录不存在时静默返回空，不影响公共目录 zip 流程。"""
        def fake_run(_adb, args, timeout=20.0, cancel_event=None):
            return subprocess.CompletedProcess(
                args, 1, b"", b"adb: error: remote object does not exist")

        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(mobile_adb, "_run", fake_run):
                got = mobile_adb._pull_firmware_flat(
                    "adb", "SN", os.path.join(d, "firmware"),
                    os.path.join(d, "Pixel 7"), "Pixel 7", lambda _t: None)
        self.assertEqual(got, [])

    def test_flat_app_dir_at_firmware_logs_root_is_hoisted(self):
        """旧版 firmware_logs 根下直接放 app/ sdk/ 时也归到机型目录。"""
        with tempfile.TemporaryDirectory() as d:
            payload = os.path.join(d, "payload")
            os.makedirs(os.path.join(payload, "app"))
            os.makedirs(os.path.join(payload, "sdk"))
            with open(os.path.join(payload, "app", "ego-viewer.log"), "w",
                      encoding="utf-8") as fh:
                fh.write("app")
            with open(os.path.join(payload, "sdk", "OrbbecSDK.log.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write("sdk")
            phone_root = os.path.join(d, "out", "Pixel 7")

            def fake_run(_adb, args, timeout=20.0, cancel_event=None):
                if args[-2] == self.LEGACY_DIR:
                    shutil.copytree(payload, args[-1])
                    return subprocess.CompletedProcess(args, 0, b"", b"")
                return subprocess.CompletedProcess(
                    args, 1, b"", b"adb: error: remote object does not exist")

            with unittest.mock.patch.object(mobile_adb, "_run", fake_run):
                mobile_adb._pull_firmware_flat(
                    "adb", "SN", os.path.join(d, "out", "firmware"),
                    phone_root, "Pixel 7", lambda _t: None)

            self.assertTrue(os.path.isfile(
                os.path.join(phone_root, "app", "ego-viewer.log")))
            self.assertTrue(os.path.isfile(
                os.path.join(phone_root, "sdk日志", "OrbbecSDK.log.txt")))


class TestPublicBundleLayout(unittest.TestCase):
    """App 1.0.9 公共目录 zip：firmware/app|sdk|diagnostics + firmware/ 根下固件文件。"""

    PUBLIC_DIR = "/sdcard/Download/EgoViewer/firmware_logs"
    BUNDLE = "AZLV96100A7-20261219_161143_447-359a6ac9.zip"

    def _zip(self, path):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("firmware/app/ego-viewer-2026-12-19.log", "app")
            z.writestr("firmware/diagnostics/crash-diagnostics.zip", "diag")
            z.writestr("firmware/sdk/OrbbecSDK.log.txt", "sdk")
            z.writestr("firmware/orbbec_2026-12-19.log", "fw")
            z.writestr("firmware/ap_ctl.log", "fw2")
            z.writestr("firmware/.event.log.lock", "")

    def test_latest_zip_finds_public_device_bundle(self):
        mapping = {self.PUBLIC_DIR: [self.BUNDLE]}
        with unittest.mock.patch.object(
                mobile_adb, "_run", TestLatestZip()._fake_run_map(mapping)):
            got = mobile_adb.latest_zip("adb", "SN")
        self.assertEqual(got, f"{self.PUBLIC_DIR}/{self.BUNDLE}")

    def test_extract_flat_layout_uses_bundle_name_as_serial(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "手机导出包.zip")
            self._zip(zp)
            phone = os.path.join(d, "Pixel 7")
            out = mobile_adb.extract_bundle_devices(
                zp, phone, bundle_name=self.BUNDLE)
            self.assertEqual([os.path.basename(x) for x in out],
                             ["AZLV96100A7"])
            dev = os.path.join(d, "firmware", "AZLV96100A7")
            self.assertTrue(os.path.isfile(
                os.path.join(dev, "orbbec_2026-12-19.log")))
            self.assertTrue(os.path.isfile(os.path.join(dev, "ap_ctl.log")))
            for sub in ("app", "sdk", "diagnostics"):
                self.assertFalse(os.path.exists(os.path.join(dev, sub)))
            self.assertTrue(os.path.isfile(os.path.join(
                phone, "app", "ego-viewer-2026-12-19.log")))
            self.assertTrue(os.path.isfile(os.path.join(
                phone, "sdk日志", "OrbbecSDK.log.txt")))
            self.assertTrue(os.path.isfile(os.path.join(
                phone, "diagnostics", "crash-diagnostics.zip")))


class TestPullAllPublicLogs(unittest.TestCase):
    """勾选手机日志：从公共目录拉取 1.0.9 设备日志 zip 并展开 App/固件。"""

    def test_pull_all_pulls_public_device_zip(self):
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "out")
            zip_name = "AZLV96100A7-20261219_161143_447-359a6ac9.zip"
            zip_src = os.path.join(d, "src", zip_name)
            os.makedirs(os.path.dirname(zip_src))
            with zipfile.ZipFile(zip_src, "w") as z:
                z.writestr("firmware/app/ego-viewer-2026-12-19.log", "app")
                z.writestr("firmware/sdk/OrbbecSDK.log.txt", "sdk")
                z.writestr("firmware/diagnostics/crash-diagnostics.zip", "diag")
                z.writestr("firmware/orbbec_2026-12-19.log", "fw")
            public_dir = "/sdcard/Download/EgoViewer/firmware_logs"
            remote = f"{public_dir}/{zip_name}"
            pulls = []

            def fake_run(_adb, args, timeout=20.0, cancel_event=None):
                if list(args) == ["devices", "-l"]:
                    return subprocess.CompletedProcess(
                        args, 0, b"List of devices attached\nSN\tdevice\n", b"")
                if args and args[-1] == "ro.product.model":
                    return subprocess.CompletedProcess(
                        args, 0, b"Pixel_7\n", b"")
                if "ls" in args:
                    if args[-1] == public_dir:
                        return subprocess.CompletedProcess(
                            args, 0, f"{zip_name}\n".encode(), b"")
                    return subprocess.CompletedProcess(
                        args, 1, b"", b"ls: /x: No such file or directory")
                if "pull" in args:
                    pulls.append(args[-2])
                    if args[-2] == remote:
                        shutil.copyfile(zip_src, args[-1])
                        return subprocess.CompletedProcess(args, 0, b"", b"")
                    return subprocess.CompletedProcess(
                        args, 1, b"",
                        b"adb: error: remote object does not exist")
                return subprocess.CompletedProcess(args, 1, b"", b"unexpected")

            with unittest.mock.patch.object(mobile_adb, "_run", fake_run):
                res = mobile_adb.pull_all("adb", "SN", dest)

            self.assertIn(remote, pulls)
            self.assertEqual(len(res["app"]), 1)
            self.assertTrue(os.path.isfile(
                os.path.join(dest, "Pixel 7", "app",
                             "ego-viewer-2026-12-19.log")))
            self.assertTrue(os.path.isfile(
                os.path.join(dest, "Pixel 7", "sdk日志",
                             "OrbbecSDK.log.txt")))
            self.assertTrue(os.path.isfile(
                os.path.join(dest, "firmware", "AZLV96100A7",
                             "orbbec_2026-12-19.log")))


class TestLatestZip(unittest.TestCase):
    """手机可读目录会累积历史包，只应挑最新的一个；新版包可能在 Download。"""

    def _fake_run(self, names):
        import subprocess

        def _run(adb, args, timeout=20.0, cancel_event=None):
            if args[-2:] == ["ls", mobile_adb.REMOTE_DIRS["app-logs-zips"]]:
                return subprocess.CompletedProcess(
                    args, 0, chr(10).join(names).encode(), b"")
            return subprocess.CompletedProcess(args, 1, b"", b"no")
        return _run

    def _fake_run_map(self, mapping):
        import subprocess

        def _run(adb, args, timeout=20.0, cancel_event=None):
            remote = args[-1]
            if remote in mapping:
                return subprocess.CompletedProcess(
                    args, 0, chr(10).join(mapping[remote]).encode(), b"")
            return subprocess.CompletedProcess(args, 1, b"", b"no")
        return _run

    def test_picks_newest_by_timestamp(self):
        names = ["ego-logs-app-20261014_172139_115.zip",
                 "ego-logs-app-20261020_114243_322.zip",
                 "ego-logs-app-20261020_100422_962.zip"]
        with unittest.mock.patch.object(mobile_adb, "_run", self._fake_run(names)):
            got = mobile_adb.latest_zip("adb", "SN")
        self.assertTrue(got.endswith("ego-logs-app-20261020_114243_322.zip"))

    def test_finds_new_group_bundle_in_download(self):
        """新版 ego-logs-group-* 落在 Download，且比旧目录里的包新。"""
        mapping = {
            mobile_adb.REMOTE_DIRS["app-logs-zips"]:
                ["ego-logs-app-20261020_114243_322.zip"],
            "/sdcard/Download":
                ["ego-logs-group-20261124_170522_224.zip"],
        }
        with unittest.mock.patch.object(mobile_adb, "_run",
                                        self._fake_run_map(mapping)):
            got = mobile_adb.latest_zip("adb", "SN")
        self.assertEqual(
            got, "/sdcard/Download/ego-logs-group-20261124_170522_224.zip")

    def test_finds_zip_in_download_ego_viewer_subdir(self):
        """方案 1 若把 zip 放到 Download/EGOViewer/，也要能自动找到。"""
        mapping = {
            "/sdcard/Download/EGOViewer":
                ["ego-logs-group-20261124_170522_224.zip"],
        }
        with unittest.mock.patch.object(mobile_adb, "_run",
                                        self._fake_run_map(mapping)):
            got = mobile_adb.latest_zip("adb", "SN")
        self.assertEqual(
            got, "/sdcard/Download/EGOViewer/"
                 "ego-logs-group-20261124_170522_224.zip")

    def test_ignores_computer_export_zip_in_download(self):
        """Download 里的 EGO_export_*.zip 是电脑端导出，不是手机包。"""
        mapping = {"/sdcard/Download": ["EGO_export_20261119_104308.zip"]}
        with unittest.mock.patch.object(mobile_adb, "_run",
                                        self._fake_run_map(mapping)):
            self.assertEqual(mobile_adb.latest_zip("adb", "SN"), "")

    def test_empty_dir_returns_blank(self):
        with unittest.mock.patch.object(mobile_adb, "_run", self._fake_run([])):
            self.assertEqual(mobile_adb.latest_zip("adb", "SN"), "")

    def test_ignores_non_zip_files(self):
        names = ["notes.txt", "ego-logs-app-20261014_172139_115.zip"]
        with unittest.mock.patch.object(mobile_adb, "_run", self._fake_run(names)):
            got = mobile_adb.latest_zip("adb", "SN")
        self.assertTrue(got.endswith("ego-logs-app-20261014_172139_115.zip"))


class TestFlatten(unittest.TestCase):
    def test_removes_extra_nesting_layer(self):
        with tempfile.TemporaryDirectory() as d:
            # 模拟 adb pull 的结果：dest/x/x/file，剥掉那层与源目录同名的壳
            inner = os.path.join(d, "x", "x")
            os.makedirs(inner)
            with open(os.path.join(inner, "a.zip"), "w") as fh:
                fh.write("1")
            files = mobile_adb._flatten(os.path.join(d, "x"), "x")
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].endswith(os.path.join("x", "a.zip")))
            self.assertFalse(os.path.isdir(inner))

    def test_keeps_device_group_dir(self):
        """设备分组目录不是 adb 套的壳，不能被压平。"""
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "固件日志")
            grp = os.path.join(root, "AZLV961004Y-20261020_100206_680-x")
            os.makedirs(os.path.join(grp, "app"))
            with open(os.path.join(grp, "orbbec.log"), "w") as fh:
                fh.write("1")
            files = mobile_adb._flatten(root, "firmware_logs")
            self.assertTrue(os.path.isdir(grp), "设备分组目录应保留")
            self.assertEqual(len(files), 1)

    def test_flat_directory_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "y")
            os.makedirs(root)
            with open(os.path.join(root, "a.zip"), "w") as fh:
                fh.write("1")
            self.assertEqual(len(mobile_adb._flatten(root)), 1)


class TestSafe(unittest.TestCase):
    def test_device_model_used_as_folder_name(self):
        self.assertEqual(mobile_adb._safe("Pixel 7", "sn"), "Pixel 7")
        self.assertEqual(mobile_adb._safe("a/b:c", "sn"), "a_b_c")
        self.assertEqual(mobile_adb._safe("", "sn"), "sn")


class TestCancelDuringPull(unittest.TestCase):
    """点了「取消任务」后 adb pull 必须尽快中断，而不是等满 900 秒。

    早先 _run 用 subprocess.run 一次阻塞到命令结束，只在调用前后查取消标志，
    现场表现为：导出失败后点取消，进度条长时间不动。
    """

    def test_run_kills_process_when_cancelled(self):
        import subprocess
        import threading
        import time

        ev = threading.Event()
        # 用一个真会跑一会儿的子进程替代 adb，确认它被提前杀掉。
        cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
        started = []

        real_popen = subprocess.Popen

        def _popen(args, **kw):
            p = real_popen(cmd, **kw)
            started.append(p)
            return p

        ev.set()
        t0 = time.monotonic()
        with unittest.mock.patch.object(subprocess, "Popen", _popen):
            with self.assertRaises(mobile_adb.MobileExportError):
                mobile_adb._run("adb", ["pull"], timeout=900, cancel_event=ev)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(started and started[0].returncode is not None)

    def test_pull_all_aborts_before_touching_adb(self):
        import threading

        ev = threading.Event()
        ev.set()
        calls = []
        with unittest.mock.patch.object(
                mobile_adb, "_run",
                lambda *a, **k: calls.append(a)):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "SN", tempfile.gettempdir(),
                                    cancel_event=ev)
        self.assertIn("取消", str(ctx.exception))
        self.assertEqual(calls, [])


class TestDevicePreflight(unittest.TestCase):
    """导出前先核对序列号仍在 adb 列表；掉线时不能拿旧序列号去 pull。"""

    def _devices_text(self, states):
        lines = ["List of devices attached"]
        lines += [f"{serial}\t{state}" for serial, state in states.items()]
        return ("\n".join(lines) + "\n").encode()

    def _fake_adb(self, states_seq, getprop=(0, b"Pixel_7\n", b""),
                  pull_err="adb: error: remote object '/x' does not exist",
                  ls_err="ls: /x: No such file or directory"):
        calls = []
        state_seq = list(states_seq)
        index = {"n": 0}

        def _run(adb, args, timeout=20.0, cancel_event=None):
            calls.append(list(args))
            if list(args) == ["devices", "-l"]:
                states = state_seq[min(index["n"], len(state_seq) - 1)]
                index["n"] += 1
                return subprocess.CompletedProcess(
                    args, 0, self._devices_text(states), b"")
            if args and args[-1] == "ro.product.model":
                rc, out, err = getprop
                return subprocess.CompletedProcess(args, rc, out, err)
            if "reconnect" in args or "connect" in args:
                return subprocess.CompletedProcess(args, 0, b"", b"")
            if "pull" in args:
                return subprocess.CompletedProcess(args, 1, b"", pull_err.encode())
            if "ls" in args:
                return subprocess.CompletedProcess(args, 1, b"", ls_err.encode())
            return subprocess.CompletedProcess(args, 1, b"", b"unexpected")

        return _run, calls

    def test_missing_serial_fails_before_any_pull(self):
        fake, calls = self._fake_adb([{}])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir())
        message = str(ctx.exception)
        self.assertIn("不在 adb 设备列表", message)
        self.assertIn("OLD", message)
        self.assertFalse([call for call in calls if "pull" in call], calls)

    def test_unauthorized_serial_reports_authorization(self):
        fake, _calls = self._fake_adb([{"OLD": "unauthorized"}])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir())
        self.assertIn("未授权", str(ctx.exception))

    def test_offline_serial_tries_reconnect_then_reports(self):
        fake, calls = self._fake_adb([{"OLD": "offline"}, {"OLD": "offline"}])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir())
        self.assertIn("offline", str(ctx.exception))
        self.assertTrue(any("reconnect" in call for call in calls), calls)

    def test_getprop_failure_is_reported_not_silent(self):
        notes = []
        fake, _calls = self._fake_adb(
            [{"OLD": "device"}, {"OLD": "device"}],
            getprop=(1, b"", b"error: closed"))
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir(),
                                    note=notes.append)
        self.assertTrue(any("读取型号失败" in note for note in notes), notes)
        self.assertIn("App 日志", str(ctx.exception))

    def test_device_gone_mid_pull_gets_actionable_message(self):
        fake, _calls = self._fake_adb(
            [{"OLD": "device"}, {}],
            pull_err="adb: error: failed to get feature set: "
                     "device 'OLD' not found")
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir())
        self.assertIn("不在 adb 设备列表", str(ctx.exception))

    def test_latest_zip_raises_when_device_disappears(self):
        fake, _calls = self._fake_adb(
            [{}],
            ls_err="adb: error: failed to get feature set: "
                   "device 'OLD' not found")
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError) as ctx:
                mobile_adb.latest_zip("adb", "OLD")
        self.assertIn("不在 adb 设备列表", str(ctx.exception))


class TestWirelessAutoConnect(unittest.TestCase):
    """已配对无线调试设备：扫描/导出时自动连接，USB 同机不重复连。"""

    def _fake_adb(self, device_states_seq, mdns_services,
                  connect_results=None, getprop=(0, b"Pixel_7\n", b"")):
        calls = []
        state_seq = list(device_states_seq)
        index = {"n": 0}

        def _run(adb, args, timeout=20.0, cancel_event=None):
            calls.append(list(args))
            if list(args) == ["devices", "-l"]:
                states = state_seq[min(index["n"], len(state_seq) - 1)]
                index["n"] += 1
                lines = ["List of devices attached"]
                lines += [f"{serial}\t{state}"
                          for serial, state in states.items()]
                return subprocess.CompletedProcess(
                    args, 0, ("\n".join(lines) + "\n").encode(), b"")
            if list(args) == ["mdns", "services"]:
                lines = ["List of discovered mdns services"]
                lines += [f"{name}\t{kind}\t{endpoint}"
                          for name, kind, endpoint in mdns_services]
                return subprocess.CompletedProcess(
                    args, 0, ("\n".join(lines) + "\n").encode(), b"")
            if args and args[0] == "connect":
                endpoint = args[1]
                rc, text = (connect_results or {}).get(
                    endpoint, (0, f"connected to {endpoint}"))
                return subprocess.CompletedProcess(args, rc, text.encode(), b"")
            if args and args[-1] == "ro.product.model":
                rc, out, err = getprop
                return subprocess.CompletedProcess(args, rc, out, err)
            if "pull" in args:
                return subprocess.CompletedProcess(
                    args, 1, b"", b"adb: error: remote object does not exist")
            if "ls" in args:
                return subprocess.CompletedProcess(
                    args, 1, b"", b"ls: /x: No such file or directory")
            return subprocess.CompletedProcess(args, 1, b"", b"unexpected")

        return _run, calls

    def test_mdns_name_serial_is_parsed(self):
        self.assertEqual(
            mobile_adb._mdns_service_serial("adb-2B191FDH2001AA-ZQVh61"),
            "2B191FDH2001AA")

    def test_list_devices_connects_paired_wireless_only(self):
        fake, calls = self._fake_adb(
            [{}, {"192.168.1.105:41303": "device"}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp", "192.168.1.105:41303"),
             ("adb-OLD-ZQVh61", "_adb._tcp", "192.168.1.105:5555")])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            devices = mobile_adb.list_devices("adb")
        self.assertEqual([d["serial"] for d in devices],
                         ["192.168.1.105:41303"])
        connects = [call for call in calls if call and call[0] == "connect"]
        self.assertEqual([call[1] for call in connects],
                         ["192.168.1.105:41303"])

    def test_usb_connected_phone_is_not_duplicated(self):
        fake, calls = self._fake_adb(
            [{"OLD": "device"}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp",
              "192.168.1.105:41303")])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            devices = mobile_adb.list_devices("adb")
        self.assertEqual([d["serial"] for d in devices], ["OLD"])
        self.assertFalse([call for call in calls if call and call[0] == "connect"])

    def test_ensure_wireless_serial_matches_hardware_serial(self):
        fake, _calls = self._fake_adb(
            [{}, {"192.168.1.105:41303": "device"}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp",
              "192.168.1.105:41303")])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            got = mobile_adb.ensure_wireless_serial("adb", "OLD")
        self.assertEqual(got, "192.168.1.105:41303")

    def test_ensure_wireless_serial_returns_blank_when_connect_fails(self):
        fake, _calls = self._fake_adb(
            [{}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp",
              "192.168.1.105:41303")],
            connect_results={"192.168.1.105:41303":
                             (1, "failed to authenticate")})
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            got = mobile_adb.ensure_wireless_serial("adb", "OLD")
        self.assertEqual(got, "")

    def test_ensure_wireless_serial_handles_port_change_on_same_ip(self):
        old = "192.168.1.105:39273"
        new = "192.168.1.105:41303"
        fake, _calls = self._fake_adb(
            [{}, {new: "device"}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp", new)])
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            got = mobile_adb.ensure_wireless_serial("adb", old)
        self.assertEqual(got, new)

    def test_ensure_wireless_serial_reconnects_offline_endpoint(self):
        old = "192.168.1.105:39273"
        fake, _calls = self._fake_adb(
            [{old: "offline"}, {old: "device"}],
            [], connect_results={old: (0, f"connected to {old}")})
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            got = mobile_adb.ensure_wireless_serial("adb", old)
        self.assertEqual(got, old)

    def test_pull_all_switches_usb_serial_to_wireless(self):
        endpoint = "192.168.1.105:41303"
        fake, _calls = self._fake_adb(
            [{}, {}, {endpoint: "device"}, {endpoint: "device"}],
            [("adb-OLD-ZQVh61", "_adb-tls-connect._tcp", endpoint)])
        notes = []
        with unittest.mock.patch.object(mobile_adb, "_run", fake):
            with self.assertRaises(mobile_adb.MobileExportError):
                mobile_adb.pull_all("adb", "OLD", tempfile.gettempdir(),
                                    note=notes.append)
        self.assertTrue(any("已自动改连无线调试" in note for note in notes), notes)


if __name__ == "__main__":
    unittest.main()
