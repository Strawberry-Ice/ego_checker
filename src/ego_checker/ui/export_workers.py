"""QThread adapters for the device-log export page.

All business logic stays in :mod:`ego_checker.relay`; these classes only turn
callbacks into Qt signals.
"""
from __future__ import annotations

import os
import threading

from PySide6.QtCore import QThread, Signal

from ego_checker.relay import exporter


class ExportWorker(QThread):
    progress = Signal(int)
    status = Signal(str)
    done = Signal(object)          # exporter.ExportOutcome
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, request, parent=None):
        super().__init__(parent)
        self.request = request
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        try:
            outcome = exporter.run_one_click_export(
                self.request,
                status=self.status.emit,
                progress=self.progress.emit,
                should_cancel=self.cancel_event.is_set,
            )
            self.done.emit(outcome)
        except exporter.ExportCancelled:
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - surface the message in the GUI
            self.failed.emit(str(exc))


class PackWorker(QThread):
    progress = Signal(int)
    status = Signal(str)
    done = Signal(str)             # zip path
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, request, parent=None):
        super().__init__(parent)
        self.request = request
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        try:
            self.done.emit(exporter.run_pack_export(
                self.request,
                status=self.status.emit,
                progress=self.progress.emit,
                should_cancel=self.cancel_event.is_set,
            ))
        except exporter.ExportCancelled:
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class RootScanWorker(QThread):
    result = Signal(list)
    failed = Signal(str)

    def __init__(self, deep=True, parent=None):
        super().__init__(parent)
        self.deep = bool(deep)

    def run(self):
        try:
            from ego_checker.relay import evlog_pack
            self.result.emit(evlog_pack.find_ego_viewer_roots(deep=self.deep))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class DiscoverWorker(QThread):
    result = Signal(object)
    failed = Signal(str)

    def __init__(self, root, keys, parent=None):
        super().__init__(parent)
        self.root, self.keys = root, list(keys)

    def run(self):
        try:
            from ego_checker.relay import evlog_pack
            self.result.emit(evlog_pack.discover(self.root, self.keys))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class CountWorker(QThread):
    """按当前筛选统计 app/SDK 会实际收集的文件数，供导出页显示。"""

    result = Signal(dict)
    failed = Signal(str)

    def __init__(self, root, filters, incremental_keys, incremental_enabled,
                 parent=None):
        super().__init__(parent)
        self.root = root
        self.filters = dict(filters)
        self.incremental_keys = list(incremental_keys)
        self.incremental_enabled = bool(incremental_enabled)

    def run(self):
        try:
            from ego_checker.relay import evlog_pack
            filters = self.filters
            if self.incremental_enabled and self.incremental_keys:
                filters, _ctx = exporter.apply_incremental(
                    filters, self.incremental_keys, self.root, True,
                    status=lambda _text: None)
            counts = {}
            if self.root and os.path.isdir(self.root):
                collected = evlog_pack.collect(
                    self.root, ["app", "sdk"], **filters)
                counts = {key: len(items) for key, items in collected.items()}
            self.result.emit(counts)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class WifiScanWorker(QThread):
    result = Signal(dict)
    failed = Signal(str)

    def run(self):
        try:
            from ego_checker.relay import wifi
            self.result.emit(wifi.scan_with_status())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class BleScanWorker(QThread):
    result = Signal(list)
    failed = Signal(str)
    note = Signal(str)

    def run(self):
        try:
            from ego_checker.relay import ble_provision
            if not ble_provision.dll_available():
                self.failed.emit(
                    "未找到 EgoLowBle.dll。请安装 EGOViewer，或把 "
                    "EgoLowBle.dll 放到程序目录的 lib\\ 下。")
                return
            self.result.emit(ble_provision.scan_devices_robust(status_cb=self.note.emit))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class BleProvisionWorker(QThread):
    status = Signal(str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, address, ssid, password, parent=None):
        super().__init__(parent)
        self.address, self.ssid, self.password = address, ssid, password

    def run(self):
        try:
            from ego_checker.relay import ble_provision
            result = ble_provision.connect_and_provision(
                self.address, self.ssid, self.password,
                status_cb=self.status.emit)
            ip = str((result or {}).get("ip") or "").strip()
            if ip and (result or {}).get("connected"):
                self.done.emit(ip)
                return
            self.failed.emit(
                "等待设备联网超时：设备已接受 Wi-Fi 配置，但未在限时内上报 IP。\n"
                "请检查路由器是否允许该设备接入，或在 EGOViewer 中确认设备信息。")
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class MobileScanWorker(QThread):
    result = Signal(list)
    failed = Signal(str)
    note = Signal(str)

    def run(self):
        try:
            from ego_checker.relay import mobile_adb
            adb = mobile_adb.find_adb()
            if not adb:
                self.failed.emit("未找到 adb，请安装 Android platform-tools 并加入 PATH。")
                return
            devices = mobile_adb.list_devices(adb, note=self.note.emit)
            if devices:
                self.result.emit(devices)
                return
            statuses = mobile_adb.device_status(adb)
            if statuses:
                self.note.emit("检测到手机但未授权，请在手机上允许 USB 调试后重试。")
            self.result.emit([])
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class FirmwareScanWorker(QThread):
    result = Signal(list)
    failed = Signal(str)

    def __init__(self, sdk_root="", parent=None):
        super().__init__(parent)
        self.sdk_root = sdk_root

    def run(self):
        try:
            from ego_checker.relay import orbbec_sdk
            self.result.emit(orbbec_sdk.list_devices(self.sdk_root))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


__all__ = [
    "ExportWorker", "PackWorker", "RootScanWorker", "DiscoverWorker",
    "CountWorker", "WifiScanWorker", "BleScanWorker", "BleProvisionWorker",
    "MobileScanWorker", "FirmwareScanWorker",
]
