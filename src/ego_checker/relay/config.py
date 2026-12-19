"""Configuration for the device-log export module.

Ported from EGO Courier's ``ego_relay/config.py``.  Only the export-related
settings are kept; analysis thresholds stay in the EGOChecker engine and are
not duplicated here.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ego_checker.runtime.user_data import data_directory

DATA_ROOT = data_directory()
EXPORT_DIR = DATA_ROOT / "exports"
IMPORT_TMP = DATA_ROOT / "tmp_import"

# Firmware devices previously exported from: used to prefer familiar devices
# before falling back to latency ordering.
FIRMWARE_DEVICE_MEMORY = DATA_ROOT / "firmware_devices.json"

# 上次选择的 EGOViewer 安装目录；重启后恢复，避免回落到旧版本。
EXPORT_SETTINGS = DATA_ROOT / "export_settings.json"

# Extra EGOViewer installation roots.  The normal discovery in evlog_pack
# already covers the tool drive, its parent and common install directories;
# this list is only for site-specific additions.
EGO_VIEWER_SEARCH_ROOTS: list[str] = []

# Device connection placeholders.  The SSH/SFTP channel is not wired in
# v0.1.9; values stay empty so no machine-specific address is shipped.
DEVICE_IP = ""
SSH_USER = ""
SSH_PASSWORD = ""
SSH_PORT = 22

# Orbbec SDK firmware-log export.  Empty means discovery starts from the
# selected EGOViewer root, which carries OrbbecSDK.dll.
ORBBEC_SDK_ROOT = ""
ORBBEC_SDK_PORT = 8090

# BLE provisioning (EgoLowBle.dll ships with EGOViewer).
EGOLOWBLE_DLL = ""
BLE_WIFI_MAX_BYTES = 32
BLE_CONNECT_TIMEOUT_S = 15
BLE_SCAN_TIMEOUT_S = 2.0
# 白名单已把列表限定为 EGO 设备，默认不再按距离淘汰：现场设备在工装/机架上
# 时 RSSI 可低到 -80 dBm 左右，-70 会把它滤掉，而列表里只要还有其它 EGO
# 设备，scan_devices_robust 就不会再放宽下限。仍按 RSSI 降序展示。
BLE_SCAN_RSSI_MIN = -100
BLE_NETWORK_JOIN_TIMEOUT_S = 40

# Upper bound for Ethernet/Wi-Fi devices during a firmware pull.  USB devices
# are not limited.  Zero or negative means unlimited.
FIRMWARE_MAX_NETWORK_DEVICES = 3


def ensure_export_directory() -> Path:
    """Create and return the default export directory."""
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    return EXPORT_DIR


def load_export_settings() -> dict:
    """读取导出页设置；文件缺失/损坏时返回空表，不影响启动。"""
    try:
        value = json.loads(EXPORT_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_export_settings(values: dict) -> None:
    """原子保存导出页设置；失败不阻断界面操作。"""
    if not isinstance(values, dict):
        raise TypeError("导出页设置必须是对象")
    try:
        EXPORT_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        temporary = EXPORT_SETTINGS.with_name(EXPORT_SETTINGS.name + ".tmp")
        temporary.write_text(
            json.dumps(values, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        os.replace(temporary, EXPORT_SETTINGS)
    except OSError:
        pass


__all__ = [
    "DATA_ROOT", "EXPORT_DIR", "IMPORT_TMP", "FIRMWARE_DEVICE_MEMORY",
    "EXPORT_SETTINGS", "EGO_VIEWER_SEARCH_ROOTS", "DEVICE_IP", "SSH_USER",
    "SSH_PASSWORD", "SSH_PORT", "ORBBEC_SDK_ROOT", "ORBBEC_SDK_PORT",
    "EGOLOWBLE_DLL", "BLE_WIFI_MAX_BYTES", "BLE_CONNECT_TIMEOUT_S",
    "BLE_SCAN_TIMEOUT_S", "BLE_SCAN_RSSI_MIN", "BLE_NETWORK_JOIN_TIMEOUT_S",
    "FIRMWARE_MAX_NETWORK_DEVICES", "ensure_export_directory",
    "load_export_settings", "save_export_settings",
]
