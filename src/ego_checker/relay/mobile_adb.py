"""Android 手机 EGOViewer 日志导出（adb 通道）。

新版 EGOViewer（1.0.5+）把「导出日志」生成的 zip 放在应用私有缓存
`/data/user/0/com.egoviewer.app/cache/ego-log-package/`，只通过系统分享面板
交给用户保存；`/sdcard/Android/data/.../files/app-logs-zips/` 已不再生成。
adb 读不到私有缓存，因此本模块支持两条通道：

  1) 用户把 zip 保存到手机 Download / Documents 等可读目录时，自动拉最新包；
  2) zip 已保存到电脑时，调用方通过 ``bundle_zip`` 直接导入本地包。

新版 App 的「设备日志 → 写入外部路径」会把单台设备的日志打成 zip 发布到手机
公共目录 ``/sdcard/Download/EgoViewer/firmware_logs/``，文件名形如
``<SN>-<时间戳>-<hash>.zip``，adb 可直接拉取（Android 10+ 经 MediaStore 写入）。
旧版 App 的应用外部目录 ``files/firmware_logs/`` 作为兼容来源兜底。应用外部
目录的 ``sdk-logs/`` 仍可读时继续拉取实时 SDK 日志。

新版单设备导出包的结构是：

    firmware/
    ├── app/ego-viewer-YYYY-MM-DD.log       ← 手机 App 自身日志（Android）
    ├── diagnostics/crash-diagnostics.zip
    ├── sdk/OrbbecSDK.log.txt
    └── orbbec_*.log / dmesg.txt / ...      ← 设备固件日志（设备号取自 zip 文件名）

旧版导出包按设备分组，App 日志放在每个设备分组里：

    firmware/<SN>-<时间戳>-<hash>/
    ├── app/ego-viewer-YYYY-MM-DD.log       ← 手机 App 自身日志（Android）
    ├── diagnostics/crash-diagnostics.zip
    ├── sdk/OrbbecSDK.log.txt
    └── orbbec_*.log / dmesg.txt / ...      ← 设备固件日志

更旧的导出包则是顶层 ``app/ sdk/ diagnostics/`` + ``firmware/<SN>-…/``。

落地到电脑时**展开**这些分组，设备固件按序列号并入导出根目录的 firmware/：

    <导出目录>/
    ├── firmware/
    │   ├── AZL9861004V/                    ← 主设备，只放固件日志
    │   └── BF8LA60006M/                    ← 从设备，各自独立一份
    └── Pixel 7/
        ├── 手机导出包.zip                  ← 导出包原样保留一份备查
        ├── app/ego-viewer-YYYY-MM-DD.log   ← Android App 日志（只留最新快照）
        ├── diagnostics/...                 ← 只留最新快照
        └── sdk日志/OrbbecSDK.log.txt        ← 实时 sdk-logs（优先）或包内最新 sdk

只把 zip 原样搬回电脑时，读者要自己解压、自己翻 firmware/ 才能看到从设备日志，
现场表现为「勾了手机日志，但从设备的日志没被识别」。展开后每台设备在导出根
firmware/ 下各占一层，与 Orbbec SDK 实时拉取的固件日志共用同一目录；机型目录
只保留手机自身产物，不再混放设备固件。

平台区分：``<机型>/app/`` 是手机 Android App 日志；导出根目录的 ``app/`` 是
电脑端 Windows EGOViewer 日志（未勾选手机日志时才收集），两者文件名也不同
（``ego-viewer-*.log`` vs ``EGOViewer_*.log``）。
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from typing import Callable, Dict, List, Optional

PKG = "com.egoviewer.app"
REMOTE_FILES = f"/sdcard/Android/data/{PKG}/files"
# 新版 EGOViewer「设备日志 → 写入外部路径」把日志 zip 发布到公共下载目录
# Download/EgoViewer/firmware_logs/，Android 10+ 上 adb 也能直接读取。
PUBLIC_LOG_ROOT = "/sdcard/Download/EgoViewer"
PUBLIC_FIRMWARE_LOG_DIR = f"{PUBLIC_LOG_ROOT}/firmware_logs"
LEGACY_FIRMWARE_LOG_DIR = f"{REMOTE_FILES}/firmware_logs"
REMOTE_DIRS = {
    # 本地子目录名 -> 手机上的相对目录
    "app-logs-zips": f"{REMOTE_FILES}/app-logs-zips",
    "sdk-logs": f"{REMOTE_FILES}/sdk-logs",
    "firmware_logs": PUBLIC_FIRMWARE_LOG_DIR,
}
# 旧版 App 把未打包的设备分组目录写在应用外部目录；新版公共目录里是 zip，
# 由 BUNDLE_SEARCH_DIRS → latest_zip → extract_bundle_devices 处理。
FIRMWARE_LOG_DIRS = (LEGACY_FIRMWARE_LOG_DIR,)

# 导出包可能落在的位置。新版 App 发布到公共目录 firmware_logs；其他可读目录
# 继续兼容旧版导出包。按优先级列：公共/旧路径 → files 根/子目录 → Download/文档目录。
BUNDLE_SEARCH_DIRS = (
    PUBLIC_FIRMWARE_LOG_DIR,
    REMOTE_DIRS["app-logs-zips"],
    REMOTE_FILES,
    f"{REMOTE_FILES}/exports",
    f"{REMOTE_FILES}/ego-logs",
    LEGACY_FIRMWARE_LOG_DIR,
    "/sdcard/Download",
    "/sdcard/Download/EGOViewer",
    "/sdcard/Download/EGOViewer/logs",
    PUBLIC_LOG_ROOT,
    "/sdcard/Documents",
    "/sdcard/Documents/EGOViewer",
    f"/sdcard/Android/data/{PKG}/cache/ego-log-package",
)

# 手机导出包文件名：旧版 ego-logs-app-* / egoviewer-logs-*，新版 ego-logs-group-*，
# 私有 cache 里还有 ego-logs-YYYY….zip；App 1.0.9+ 的公共目录包名为
# <SN>-<YYYYMMDD>_<HHMMSS>_<ms>-<hash>.zip。只认 App 自己生成的包，避免把用户放到
# Download 里的 EGO_export_*.zip（电脑端导出）误当成手机包。
_BUNDLE_NAME_RE = re.compile(
    r"(?i)^(?:(?:ego-logs|egoviewer-logs)[-_].*"
    r"|[A-Za-z0-9]+-\d{8}_\d{6}.*)\.zip$")

# 新版把 App 自身日志 / 诊断 / SDK 放进每个设备分组；这些不该留在 <SN>/ 里，
# 否则三台设备会各带一份 1 MB 的相同 App 日志。统一提到 <机型>/ 下只留最新一份。
_GROUP_LOCAL_SUBDIRS = ("app", "diagnostics", "sdk")

# 安卓 data 目录在部分系统/机型上 adb 读不到（Android 11+ 对 /sdcard/Android/data
# 的限制因厂商而异），给出可执行的替代办法而不是一句“失败”。
_HINT = ("手机端「开发者选项 → USB 调试」需已授权本机；若提示 Permission denied，"
         "请在手机上用文件管理器把 EGOViewer 导出的 zip 拷到 下载 目录后再导出。")


class MobileExportError(RuntimeError):
    """adb 缺失、无设备、未授权、拉取失败等。"""


def find_adb() -> str:
    """返回可用的 adb 路径；找不到返回空串（PATH 里有就不用管）。"""
    exe = shutil.which("adb")
    if exe:
        return exe
    for pat in (
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
        os.path.expandvars(r"%USERPROFILE%\AppData\Local\Android\Sdk\platform-tools\adb.exe"),
        r"C:\platform-tools\adb.exe",
        r"C:\platform-tools\platform-tools\adb.exe",
    ):
        if os.path.isfile(pat):
            return pat
    return ""


def _run(adb: str, args: List[str], timeout: float = 20.0,
         cancel_event=None) -> subprocess.CompletedProcess:
    """执行 adb 命令；给了 cancel_event 时会被轮询，取消即杀进程。

    adb pull 单次最长等 900 秒，若只在调用前后检查取消标志，用户点了「取消任务」
    仍要干等整条命令跑完（进度条因此卡住不动）。这里改成
    Popen + 短间隔轮询，取消时直接 terminate，让 worker 立刻抛出取消。
    取消时返回 returncode=-1 的空结果，由调用方按"任务被取消"处理。
    """
    if cancel_event is None:
        return subprocess.run(
            [adb] + args, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    import time
    proc = subprocess.Popen(
        [adb] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.3)
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                raise MobileExportError("操作已取消")
            if time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise subprocess.TimeoutExpired(proc.args, timeout)


def list_devices(adb: str = "", auto_wireless: bool = True,
                 note: Optional[Callable[[str], None]] = None) -> List[Dict[str, str]]:
    """返回 [{"serial","state","model"}]，只含状态为 device 的已授权设备。

    ``auto_wireless`` 默认开启：扫描前先自动连接 mDNS 广播的、已配对的无线
    调试设备，避免无线端口变化后手机不在 ``adb devices`` 里而“扫描不到”。
    USB 已连的同一台手机按序列号跳过，不会出现 USB/无线两个重复条目。
    """
    adb = adb or find_adb()
    if not adb:
        raise MobileExportError(
            "未找到 adb。请安装 Android platform-tools 并加入 PATH，"
            "或放到 C:\\platform-tools\\ 下。")
    if auto_wireless:
        connect_paired_wireless_devices(adb, note=note)
    r = _run(adb, ["devices", "-l"])
    text = r.stdout.decode("utf-8", "replace")
    out = []
    for line in text.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state != "device":
            # unauthorized / offline 不列为可导出设备，由调用方汇总提示
            continue
        model = ""
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p.split(":", 1)[1]
        out.append({"serial": serial, "state": state, "model": model})
    return out


def device_status(adb: str = "") -> List[Dict[str, str]]:
    """列全部设备条目（含 unauthorized/offline），供提示用户去手机上点允许。"""
    adb = adb or find_adb()
    if not adb:
        return []
    r = _run(adb, ["devices", "-l"])
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2:
            out.append({"serial": parts[0], "state": parts[1]})
    return out


def _read_device_states(adb: str, timeout: float = 10.0,
                        cancel_event=None) -> Dict[str, str]:
    """读取 serial → adb state（含 unauthorized/offline）。

    adb 本身失败时抛可读错误：导出前的校验必须区分「手机不在列表」和
    「adb server 没起来」，不能把两者都说成设备丢失。
    """
    r = _run(adb, ["devices", "-l"], timeout=timeout,
             cancel_event=cancel_event)
    err = r.stderr.decode("utf-8", "replace").strip()
    if r.returncode != 0:
        raise MobileExportError(
            f"读取 adb 设备列表失败：{err or 'adb server 未就绪'}")
    states: Dict[str, str] = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2:
            states[parts[0]] = parts[1]
    return states


def device_state_map(adb: str = "", timeout: float = 8.0) -> Dict[str, str]:
    """serial → adb state；读取失败返回空表（界面只用来刷新设备列表）。

    ``pull_all`` 内部用严格的 ``_read_device_states``，这里放宽是为了让
    扫描/导出前的界面检查不因 adb 一时不可用而抛异常。
    """
    adb = adb or find_adb()
    if not adb:
        return {}
    try:
        return _read_device_states(adb, timeout=timeout)
    except (MobileExportError, subprocess.TimeoutExpired, OSError):
        return {}


def _visible_devices(states: Dict[str, str]) -> str:
    """把 serial→state 表排成一行，附在设备丢失提示里。"""
    return "、".join(f"{serial}（{state}）"
                     for serial, state in sorted(states.items())) or "无"


def device_problem_hint(serial: str,
                        states: Optional[Dict[str, str]] = None) -> str:
    """手机不是 ``device`` 状态时可操作的提示；界面与导出共用。"""
    states = states or {}
    state = states.get(serial, "")
    visible = _visible_devices(states)
    if state == "unauthorized":
        return (f"手机 {serial} 未授权 USB 调试。请在手机上点「允许 USB 调试」"
                f"（可勾选「始终允许」）后重试。\n当前 adb 可见：{visible}")
    if state == "offline":
        return (f"手机 {serial} 处于 offline 状态，连接已中断。\n"
                "请重新插拔 USB 线，或重新连接无线调试后点「扫描手机」重新选择。\n"
                f"当前 adb 可见：{visible}")
    return (f"手机 {serial} 当前不在 adb 设备列表中（USB 已断开、切到仅充电模式，"
            "或无线调试已断开）。\n"
            "请重新连接手机并在手机上允许 USB 调试，点「扫描手机」重新选择后再导出。\n"
            f"当前 adb 可见：{visible}")


def _device_gone_from_error(err: str) -> bool:
    """adb 报错是否表示设备根本不在/已掉线，而不是路径或权限问题。"""
    low = (err or "").lower()
    return any(marker in low for marker in (
        "not found", "no devices/emulators found", "device offline",
        "device unauthorized", "unauthorized"))


def _gone_hint(adb: str, serial: str, cancel_event=None) -> str:
    """设备掉线时生成提示；若复查发现它其实仍是 device 则返回空串。"""
    try:
        states = _read_device_states(adb, timeout=10, cancel_event=cancel_event)
    except (MobileExportError, subprocess.TimeoutExpired, OSError):
        states = {}
    if states.get(serial) == "device":
        return ""
    return device_problem_hint(serial, states)


# 无线调试的 TLS 连接服务：基于配对密钥，未配对设备连不上；
# 旧式 `_adb._tcp`（5555）不自动连，避免连接未配对的设备。
_MDNS_TLS_TYPE = "_adb-tls-connect._tcp"


def _mdns_service_serial(name: str) -> str:
    """`adb-<SN>-<随机后缀>` → 手机序列号；认不出时返回去掉 adb- 的原文。"""
    text = str(name or "").strip()
    if text.startswith("adb-"):
        text = text[4:]
    if "-" not in text:
        return text
    return text.rsplit("-", 1)[0]


def _mdns_wireless_endpoints(adb: str, timeout: float = 8.0,
                             cancel_event=None) -> List[Dict[str, str]]:
    """返回 mDNS 广播的无线调试 TLS 端点：[{name, serial, endpoint}]。"""
    try:
        r = _run(adb, ["mdns", "services"], timeout=timeout,
                 cancel_event=cancel_event)
    except MobileExportError:
        raise
    except (subprocess.TimeoutExpired, OSError):
        return []
    if r.returncode != 0:
        return []
    out: List[Dict[str, str]] = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = line.strip().split()
        if len(parts) < 3 or parts[1] != _MDNS_TLS_TYPE:
            continue
        out.append({"name": parts[0],
                    "serial": _mdns_service_serial(parts[0]),
                    "endpoint": parts[2]})
    return out


def _connect_endpoint(adb: str, endpoint: str, timeout: float,
                      cancel_event=None) -> bool:
    """连接一个无线调试端点；取消照常抛出，其余失败返回 False。"""
    try:
        r = _run(adb, ["connect", endpoint], timeout=timeout,
                 cancel_event=cancel_event)
    except MobileExportError:
        raise
    except (subprocess.TimeoutExpired, OSError):
        return False
    text = (r.stdout + b"\n" + r.stderr).decode("utf-8", "replace").lower()
    if r.returncode != 0:
        return False
    if "cannot" in text or "failed" in text or "error" in text:
        return False
    return "connected to" in text


def connect_paired_wireless_devices(adb: str = "", timeout: float = 6.0,
                                    cancel_event=None, note=None,
                                    max_devices: int = 3) -> List[str]:
    """自动连接当前广播的、已配对的无线调试设备，返回新连上的端点。

    扫描/导出前调用。只连 ``_adb-tls-connect._tcp``（需要配对密钥），
    不碰旧式 5555；同一台手机已通过 USB 连上时按序列号跳过，失败的端点
    静默忽略，不影响 USB 设备。
    """
    adb = adb or find_adb()
    if not adb:
        return []
    try:
        states = _read_device_states(adb, timeout=timeout,
                                     cancel_event=cancel_event)
    except MobileExportError:
        if cancel_event is not None and cancel_event.is_set():
            raise
        states = {}
    except (subprocess.TimeoutExpired, OSError):
        states = {}
    usb_serials = {serial.upper() for serial in states if ":" not in serial}
    connected: List[str] = []
    for item in _mdns_wireless_endpoints(adb, timeout=timeout,
                                         cancel_event=cancel_event):
        if len(connected) >= max_devices:
            break
        endpoint = item["endpoint"]
        serial = item["serial"]
        if endpoint in states:
            continue
        if serial and serial.upper() in usb_serials:
            continue
        if not _connect_endpoint(adb, endpoint, timeout, cancel_event):
            continue
        connected.append(endpoint)
        states[endpoint] = "device"
        if serial:
            usb_serials.add(serial.upper())
        if note:
            note(f"已自动连接无线调试设备 {serial or endpoint}（{endpoint}）")
    return connected


def ensure_wireless_serial(adb: str, serial: str, cancel_event=None,
                           note=None) -> str:
    """找回同一台手机当前可用的 adb 端点；找不到返回空串。

    - 硬件序列号（USB）：在 mDNS 服务名里找同一序列号的 TLS 端点；
    - IP:端口：先重连原端点，再找同一 IP 的新端口（无线调试端口会变）。
    只在已配对（TLS）端点上尝试，避免误连未配对设备。
    """
    if not serial:
        return ""
    adb = adb or find_adb()
    if not adb:
        return ""
    try:
        states = _read_device_states(adb, timeout=10, cancel_event=cancel_event)
    except MobileExportError:
        if cancel_event is not None and cancel_event.is_set():
            raise
        return ""
    except (subprocess.TimeoutExpired, OSError):
        return ""
    if states.get(serial) == "device":
        return serial

    def _recheck():
        try:
            return _read_device_states(adb, timeout=10,
                                       cancel_event=cancel_event)
        except MobileExportError:
            if cancel_event is not None and cancel_event.is_set():
                raise
            return {}
        except (subprocess.TimeoutExpired, OSError):
            return {}

    if ":" in serial:
        host = serial.rsplit(":", 1)[0]
        if states.get(serial) == "offline" and _connect_endpoint(
                adb, serial, 15, cancel_event):
            states = _recheck()
            if states.get(serial) == "device":
                if note:
                    note(f"手机 {serial} 已重新连接")
                return serial
        for item in _mdns_wireless_endpoints(adb, timeout=10,
                                             cancel_event=cancel_event):
            endpoint = item["endpoint"]
            if endpoint.rsplit(":", 1)[0] != host:
                continue
            if states.get(endpoint) == "device":
                return endpoint
            if not _connect_endpoint(adb, endpoint, 15, cancel_event):
                continue
            states = _recheck()
            if states.get(endpoint) == "device":
                if note:
                    note(f"手机 {serial} 的无线调试端口已变化，"
                         f"已自动改连 {endpoint}")
                return endpoint
        return ""

    for item in _mdns_wireless_endpoints(adb, timeout=10,
                                         cancel_event=cancel_event):
        if item["serial"].upper() != serial.upper():
            continue
        endpoint = item["endpoint"]
        if states.get(endpoint) == "device":
            return endpoint
        if not _connect_endpoint(adb, endpoint, 15, cancel_event):
            continue
        states = _recheck()
        if states.get(endpoint) == "device":
            if note:
                note(f"手机 {serial} 当前未连接，已自动改连无线调试 {endpoint}")
            return endpoint
    return ""


def pull_all(adb: str, serial: str, dest_root: str,
             note: Optional[Callable[[str], None]] = None,
             progress: Optional[Callable[[int], None]] = None,
             cancel_event=None, bundle_zip: str = "") -> Dict[str, list]:
    """把一台手机的日志拉到 `<dest_root>/<机型>/`，并把导出包里的**每台设备**展开。

    目标结构（设备固件统一并入导出根目录的 firmware/）：

        <dest_root>/
        ├── firmware/
        │   ├── AZL9861004V/                    ← 主设备（只放固件日志）
        │   │   ├── orbbec_2026-11-09.log
        │   │   ├── dmesg.txt
        │   │   └── ...
        │   └── BF8LA60006M/                    ← 从设备，各自独立一份
        └── Pixel 7/
            ├── 手机导出包.zip                  ← 最新那个导出包，原样保留一份备查
            ├── app/ego-viewer-2026-11-24.log   ← Android App 日志（只留最新快照）
            ├── diagnostics/crash-diagnostics.zip
            └── sdk日志/OrbbecSDK.log.txt

    bundle_zip：电脑上已有的手机导出包。新版 App 把 zip 生成在私有 cache 后
    走系统分享，手机侧不保留可读副本；此时由用户在界面选择本地 zip，传进来
    直接展开，不再依赖 adb 找包。给了 bundle_zip 时仍会通过 adb 拉实时
    sdk-logs（有手机连接时），保证 SDK 日志是最新版本。

    为什么展开：手机一次「导出日志」会把当时连接的**所有设备**（主设备 + 左右指环/
    手表等从设备）各打成一个 `firmware/<SN>-<时间戳>-<hash>/` 分组塞进同一个 zip。
    只把 zip 原样搬回电脑，读者要自己解压、自己翻 firmware/ 才能看到从设备日志，
    现场表现为「勾了手机日志，但从设备的日志没被识别」。现在直接解出全部设备分组，
    按序列号落到导出根目录的 firmware/<SN>/，与电脑端实时拉取的固件日志合在一起。

    手机侧日志：公共目录 `Download/EgoViewer/firmware_logs/` 里的最新 zip
    （`<SN>-<时间戳>-<hash>.zip`，内含 `firmware/app|diagnostics|sdk` 与设备
    固件日志）经步骤 1 拉取并展开；旧版 App 应用外部目录 `files/firmware_logs/`
    的未打包分组目录兼容兜底。按序列号并入导出根 firmware/；手机 App/SDK/诊断
    子目录仍归到机型目录。只拉最新 zip：可读目录里的历史包不重复拉，避免目录
    堆满重复内容。

    导出前先核对 ``serial`` 仍在 ``adb devices`` 里且状态为 device：扫描后拔线、
    切到仅充电、无线调试掉线或未授权时，直接给出可操作提示，不再拿旧序列号去
    pull 并抛出原始 adb 错误；USB 序列号断开但同一台手机已配对无线调试时，
    自动改连无线端点；offline 会先尝试一次 reconnect/connect。
    """
    emit = note or (lambda _t: None)
    prog = progress or (lambda _p: None)

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise MobileExportError("操作已取消")

    _check_cancel()
    has_adb = bool(adb and serial)
    states: Dict[str, str] = {}
    model = ""
    if has_adb:
        # 导出前先确认序列号仍在线：扫描后拔线/切到仅充电/无线调试掉线时，
        # 直接复用旧序列号只会得到 "device '...' not found" 的原始 adb 错误。
        states = _read_device_states(adb, timeout=10, cancel_event=cancel_event)
        if states.get(serial) != "device":
            # USB 序列号断开时，尝试改连同一台手机的无线调试（已配对才成功）。
            replacement = ensure_wireless_serial(
                adb, serial, cancel_event=cancel_event, note=emit)
            if replacement:
                serial = replacement
                states = _read_device_states(adb, timeout=10,
                                             cancel_event=cancel_event)
        if states.get(serial) == "offline":
            # 只对 offline 尝试一次恢复：USB 用 reconnect，无线用 connect。
            try:
                if ":" in serial:
                    _run(adb, ["connect", serial], timeout=15,
                         cancel_event=cancel_event)
                else:
                    _run(adb, ["reconnect", serial], timeout=15,
                         cancel_event=cancel_event)
            except subprocess.TimeoutExpired:
                pass
            states = _read_device_states(adb, timeout=10,
                                         cancel_event=cancel_event)
        if states.get(serial) != "device":
            raise MobileExportError(device_problem_hint(serial, states))

        try:
            r = _run(adb, ["-s", serial, "shell", "getprop", "ro.product.model"],
                     timeout=10, cancel_event=cancel_event)
            if r.returncode == 0:
                model = r.stdout.decode("utf-8", "replace").strip()
            else:
                err = r.stderr.decode("utf-8", "replace").strip()
                states = _read_device_states(adb, timeout=10,
                                             cancel_event=cancel_event)
                if states.get(serial) != "device":
                    raise MobileExportError(device_problem_hint(serial, states))
                emit(f"手机 {serial}：读取型号失败（{err or '未知错误'}），"
                     "目录名改用序列号")
        except MobileExportError:
            raise
        except subprocess.TimeoutExpired:
            states = _read_device_states(adb, timeout=10,
                                         cancel_event=cancel_event)
            if states.get(serial) != "device":
                raise MobileExportError(device_problem_hint(serial, states))
            emit(f"手机 {serial}：读取型号超时，目录名改用序列号")
        except Exception as exc:  # noqa: BLE001 - 型号只影响目录名
            emit(f"手机 {serial}：读取型号失败（{exc}），目录名改用序列号")
    # 目录名不能带下划线（adb pull 会当成路径分隔符），所以 Pixel_7 → Pixel 7；
    # 日志里则用同样可读的显示名。
    label = _folder_name(model, serial) if has_adb else "手机"
    dev_root = os.path.join(dest_root, label)
    firmware_root = os.path.join(dest_root, "firmware")
    result: Dict[str, list] = {"zip": [], "devices": [], "app": [],
                               "sdk": [], "firmware": []}

    # 1) 导出包：优先用用户选定的本地包；否则从手机可读目录找最新包
    _check_cancel()
    if bundle_zip:
        if not os.path.isfile(bundle_zip):
            raise MobileExportError(f"手机导出包不存在：{bundle_zip}")
        os.makedirs(dev_root, exist_ok=True)
        target = os.path.join(dev_root, "手机导出包.zip")
        if os.path.abspath(bundle_zip) != os.path.abspath(target):
            shutil.copy2(bundle_zip, target)
        result["zip"] = [target]
        emit(f"手机 {label}：使用本地导出包 {os.path.basename(bundle_zip)}")
        result["devices"] = extract_bundle_devices(
            target, dev_root, emit=emit, firmware_root=firmware_root,
            bundle_name=os.path.basename(bundle_zip))
        emit(f"手机 {label}：导出包内展开 {len(result['devices'])} 组设备日志")
    elif has_adb:
        latest = latest_zip(adb, serial, cancel_event=cancel_event)
        if latest:
            os.makedirs(dev_root, exist_ok=True)
            target = os.path.join(dev_root, "手机导出包.zip")
            _adb_pull_to(adb, serial, latest, target, "导出包", label,
                         cancel_event=cancel_event)
            result["zip"] = [target]
            emit(f"手机 {label}：拉取最新导出包 {os.path.basename(latest)}")
            result["devices"] = extract_bundle_devices(
                target, dev_root, emit=emit, firmware_root=firmware_root,
                bundle_name=os.path.basename(latest))
            emit(f"手机 {label}：导出包内展开 {len(result['devices'])} 组设备日志")
        else:
            emit(f"手机 {label}：没有找到导出包，跳过 App/固件分组")
    else:
        emit("未连接手机且未选择手机导出包，跳过手机日志")
    prog(34)

    # 2) sdk 日志（实时文件，优先于包内快照；没有 adb 时包内 sdk 已在展开时落盘）
    _check_cancel()
    if has_adb:
        result["sdk"] = _pull_one_dir(adb, serial, REMOTE_DIRS["sdk-logs"],
                                      os.path.join(dev_root, "sdk日志"), label,
                                      "sdk日志", emit, cancel_event=cancel_event)
    prog(67)

    # 3) 旧版未打包分组目录兜底（应用外部目录 files/firmware_logs/）；新版公共
    #    目录 Download/EgoViewer/firmware_logs/ 的 zip 已在步骤 1 拉取并展开。
    #    按设备序列号并入导出根 firmware/<SN>/，与导出包展开的固件日志同处一层。
    _check_cancel()
    if has_adb:
        result["firmware"] = _pull_firmware_flat(
            adb, serial, firmware_root, dev_root, label, emit,
            cancel_event=cancel_event)
    prog(100)

    result["app"] = _files_under(os.path.join(dev_root, "app"))
    if not result["app"]:
        # 这是「勾了手机日志却没有 Android App 日志」的直接原因，必须让调用方
        # 停下来并给出可操作的路径，不能只拉回一个 sdk 日志就报告成功。
        raise MobileExportError(
            f"文件缺失：手机 App 日志（Android/iOS）未导出（手机 {label}）。\n"
            "请先在手机 EGOViewer 里点设备日志「导出到内部」，再点「写入外部路径」"
            "发布到手机公共目录 Download/EgoViewer/firmware_logs/（旧版在应用外部"
            "目录 files/firmware_logs/），或将导出 zip 保存到手机 Download 等可读"
            "目录，再重新导出。")
    if not any(result.values()):
        raise MobileExportError(
            f"手机 {serial} 上没有任何可导出日志。请先在手机 EGOViewer 里点「导出日志」"
            "生成 zip 后再试。")
    return result


def _files_under(root: str) -> List[str]:
    """递归列出目录下所有文件；目录不存在返回空列表。"""
    if not os.path.isdir(root):
        return []
    return [os.path.join(dp, f) for dp, _ds, fs in os.walk(root) for f in fs]


def _unique_path(path: str) -> str:
    """目标已存在时追加 _2/_3…，不覆盖已有日志。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem}_{n}{ext}"):
        n += 1
    return f"{stem}_{n}{ext}"


def _merge_tree(src_dir: str, dst_dir: str, keep_existing: bool = False) -> List[str]:
    """把 src_dir 下的文件并入 dst_dir，保留相对子目录。

    keep_existing=True 时同名文件保留目标侧已有内容（手机 App/SDK/诊断以先
    落盘的最新快照为准）；否则同名文件追加 _2/_3 后缀，绝不覆盖。返回实际
    移动到的目标文件路径。
    """
    moved: List[str] = []
    for dirpath, _dirnames, filenames in os.walk(src_dir):
        rel = os.path.relpath(dirpath, src_dir)
        target_dir = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        for name in filenames:
            dest = os.path.join(target_dir, name)
            if os.path.exists(dest):
                if keep_existing:
                    continue
                dest = _unique_path(dest)
            os.makedirs(target_dir, exist_ok=True)
            shutil.move(os.path.join(dirpath, name), dest)
            moved.append(dest)
    return moved


def _pull_group_local(src_dir: str, phone_root: str) -> None:
    """把设备分组里的 app/diagnostics/sdk 归到手机机型目录。

    新版导出包在每个设备分组里各存一份相同的手机 App 日志；提到机型目录后
    只保留先落盘的一份，避免三台设备各带一份。设备分组随后只剩固件日志。
    """
    for sub, target in (("app", "app"), ("diagnostics", "diagnostics"),
                        ("sdk", "sdk日志")):
        src_sub = os.path.join(src_dir, sub)
        if not os.path.isdir(src_sub):
            continue
        _merge_tree(src_sub, os.path.join(phone_root, target),
                    keep_existing=True)
        shutil.rmtree(src_sub, ignore_errors=True)


def _pull_firmware_flat(adb: str, serial: str, firmware_root: str, phone_root: str,
                        label: str, emit, cancel_event=None) -> List[str]:
    """拉旧版未打包的 firmware_logs 目录，按序列号并入 `<firmware_root>/<SN>/`。

    新版公共目录 `Download/EgoViewer/firmware_logs/` 里是 zip，已在
    `latest_zip` / `extract_bundle_devices` 流程处理；这里兼容旧版 App 写在
    应用外部目录 `files/firmware_logs/` 的分组目录。分组名形如
    `<SN>-<时间戳>-<hash>`；落到 firmware/<SN>/ 时去掉时间戳层，与导出包展开、
    Orbbec SDK 实时拉取的同一设备日志合在一个目录。分组内的 app/、
    diagnostics/、sdk/ 属于手机 App 自身产物，仍归到 `<phone_root>/`。

    先拉到纯 ASCII 临时目录，再按分组挪位，避免 Windows adb 对中文路径的
    转码问题。目录不存在/为空时静默跳过。
    """
    for remote in FIRMWARE_LOG_DIRS:
        got = _pull_firmware_from(adb, serial, remote, firmware_root,
                                  phone_root, label, emit, cancel_event)
        if got:
            return got
    return []


def _pull_firmware_from(adb: str, serial: str, remote: str, firmware_root: str,
                        phone_root: str, label: str, emit,
                        cancel_event=None) -> List[str]:
    """从单个手机目录拉取 firmware_logs 并落盘，返回并入 firmware/ 的文件。"""
    tmp_root = tempfile.mkdtemp(prefix="adbfw_")
    try:
        tmp_target = os.path.join(tmp_root, "payload")
        r = _run(adb, ["-s", serial, "pull", remote, tmp_target], timeout=900,
                 cancel_event=cancel_event)
        err = r.stderr.decode("utf-8", "replace").strip()
        if r.returncode != 0:
            if "does not exist" in err or "No such file" in err:
                return []
            if "Permission denied" in err:
                emit(f"手机 {label}：读取固件日志被拒绝，跳过")
                return []
            raise MobileExportError(f"手机 {label} 拉取固件日志失败：{err or '未知错误'}")
        src = tmp_target if os.path.isdir(tmp_target) else tmp_root
        got: List[str] = []
        for name in sorted(os.listdir(src)):
            src_dir = os.path.join(src, name)
            if not os.path.isdir(src_dir):
                continue
            if name in _GROUP_LOCAL_SUBDIRS:
                # 兼容直接把 app/ sdk/ diagnostics/ 放在 firmware_logs 根下的
                # 目录排布：属于手机 App 自身产物，仍归到机型目录。
                target = {"app": "app", "diagnostics": "diagnostics",
                          "sdk": "sdk日志"}[name]
                _merge_tree(src_dir, os.path.join(phone_root, target),
                            keep_existing=True)
                shutil.rmtree(src_dir, ignore_errors=True)
                continue
            _pull_group_local(src_dir, phone_root)
            if not _files_under(src_dir):
                continue
            sn = _serial_of_group(name)
            dst_dir = os.path.join(firmware_root, _safe(sn, name))
            os.makedirs(dst_dir, exist_ok=True)
            got.extend(_merge_tree(src_dir, dst_dir))
        if got:
            emit(f"手机 {label}：固件日志缓存并入 firmware/ {len(got)} 个文件")
        return got
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _bundle_stamp(name: str) -> str:
    """导出包文件名里的时间戳：YYYYMMDD_HHMMSS[_mmm] → 可比较的字符串。"""
    m = re.search(r"(\d{8})[_](\d{6})(?:[_](\d{3}))?", name)
    return (m.group(1) + m.group(2) + (m.group(3) or "")) if m else ""


def _list_bundle_zips(adb: str, serial: str, remote: str,
                      cancel_event=None) -> List[str]:
    """列某个手机目录下的 EGOViewer 导出包；目录不存在/无权限返回空。"""
    r = _run(adb, ["-s", serial, "shell", "ls", remote], timeout=30,
             cancel_event=cancel_event)
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip()
        if _device_gone_from_error(err):
            hint = _gone_hint(adb, serial, cancel_event)
            if hint:
                raise MobileExportError(hint)
        return []
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        name = line.strip()
        if not name or not _BUNDLE_NAME_RE.match(name):
            continue
        out.append(f"{remote.rstrip('/')}/{name}")
    return out


def latest_zip(adb: str, serial: str, cancel_event=None) -> str:
    """返回手机可读目录里最新的 EGOViewer 导出包路径；没有则空串。

    新版 App 不再写 `files/app-logs-zips/`，导出包可能被用户保存到 Download /
    Documents / files 根目录；逐个目录 ls，按文件名里的时间戳挑最新。目录不存在
    直接跳过，不把「某个候选目录没有」当成整体失败。
    """
    best_key = None
    best_path = ""
    for remote in BUNDLE_SEARCH_DIRS:
        for path in _list_bundle_zips(adb, serial, remote, cancel_event=cancel_event):
            name = path.rsplit("/", 1)[-1]
            key = (_bundle_stamp(name), path)
            if best_key is None or key > best_key:
                best_key, best_path = key, path
    return best_path


def _pull_one_dir(adb: str, serial: str, remote: str, local: str,
                  label: str, what: str, emit, cancel_event=None) -> List[str]:
    """拉一个手机目录到 local；不存在视为空，权限问题给出可操作提示。

    _adb_pull_to 已经保证 local 就是源目录的内容本身（不再多套一层），
    所以这里直接用，不能再做压平——那会把 firmware_logs 下的设备分组目录
    （AZLV961004Y-.../）也抹掉。
    """
    try:
        _adb_pull_to(adb, serial, remote, local, what, label,
                     cancel_event=cancel_event)
    except MobileExportError as e:
        if "不存在" in str(e):
            emit(f"手机 {label}：{what} 不存在，跳过")
            return []
        raise
    files = [os.path.join(dp, f) for dp, _d, fs in os.walk(local) for f in fs]
    emit(f"手机 {label}：{what} 拉取 {len(files)} 个文件")
    return files


def _adb_pull_to(adb: str, serial: str, remote: str, target: str,
                 what: str, label: str, cancel_event=None) -> None:
    """把手机上的文件/目录拉到 target（可含中文），返回后 target 已就位。

    Windows 版 adb 用 GBK 转码目标路径，直接给中文目录会报
    "Illegal byte sequence" / "Not a directory"。所以统一先拉到纯 ASCII
    临时目录，再用 Python 挪到最终位置；Python 处理中文路径没有这个问题。
    """
    tmp_root = tempfile.mkdtemp(prefix="adbpull_")
    try:
        tmp_target = os.path.join(tmp_root, "payload")
        r = _run(adb, ["-s", serial, "pull", remote, tmp_target], timeout=900,
                 cancel_event=cancel_event)
        err = r.stderr.decode("utf-8", "replace").strip()
        if r.returncode != 0:
            if "does not exist" in err or "No such file" in err:
                raise MobileExportError("不存在")
            if "Permission denied" in err:
                raise MobileExportError(f"手机 {label} 读取 {remote} 被拒绝。{_HINT}")
            if _device_gone_from_error(err):
                hint = _gone_hint(adb, serial, cancel_event)
                if hint:
                    raise MobileExportError(hint)
            raise MobileExportError(f"手机 {label} 拉取 {what} 失败：{err or '未知错误'}")
        if not os.path.exists(tmp_target):
            raise MobileExportError(f"手机 {label} 拉取 {what} 失败：目标不存在")
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        elif os.path.exists(target):
            os.remove(target)
        shutil.move(tmp_target, target)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def extract_bundle_devices(zip_path: str, phone_root: str,
                           emit=None, firmware_root: str = "",
                           bundle_name: str = "") -> List[str]:
    """把导出包里的**每台设备**解到 `<firmware_root>/<SN>/`。

    这就是「多设备导出」的落地：手机一次导出会把主设备和所有从设备各打一个分组
    进同一个 zip，这里逐组解压，按序列号落到导出根目录的 firmware/，与电脑端
    Orbbec SDK 实时拉取的固件日志同一层；读者打开 firmware/ 即可看到全部设备。

    也支持 App 1.0.9+ 公共目录 ``Download/EgoViewer/firmware_logs/`` 里的单设备
    导出包（``<SN>-<时间戳>-<hash>.zip``）：包内 ``firmware/`` 下直接是设备固件
    日志文件，设备号取自 zip 文件名（被改名为 ``手机导出包.zip`` 时由
    ``bundle_name`` 传入原名）；``firmware/app|diagnostics|sdk`` 仍是手机自身
    产物，归到机型目录。

    firmware_root 为空时取 `phone_root` 同级的 `firmware/`（即导出根目录的
    firmware/）。手机 App 自身日志按平台单独归位到机型目录，避免和 Windows
    端 app 日志混淆：

        <firmware_root>/<SN>/                   每台设备只放固件日志
        <phone_root>/app/ego-viewer-*.log       Android App 日志（只留最新快照）
        <phone_root>/diagnostics/...            诊断包（只留最新快照）
        <phone_root>/sdk日志/OrbbecSDK.log.txt  包内 sdk 快照（有实时 sdk 时会被覆盖）

    旧版包的顶层 app/ sdk/ diagnostics/、设备分组里的 app/ sdk/ diagnostics/ 与
    新版 ``firmware/app|diagnostics|sdk`` 都兼容；同一份 App 日志在多处出现时
    按优先级只取一处。

    返回解出的设备分组目录绝对路径列表。zip 损坏/无设备分组时不抛异常。
    """
    announce = emit or (lambda _t: None)
    if not os.path.isfile(zip_path):
        return []
    out_dirs: List[str] = []
    root = os.path.abspath(phone_root)
    fw_root = (os.path.abspath(firmware_root) if firmware_root
               else os.path.join(os.path.dirname(root), "firmware"))
    try:
        with zipfile.ZipFile(zip_path) as z:
            members = z.infolist()
            fw_prefixes = _bundle_device_prefixes(members)
            flat_members = ([] if fw_prefixes
                            else _bundle_flat_firmware_members(members))
            # 同一台设备在包里可能有多个快照（AZL…-20260804、AZL…-20261109_150910、
            # AZL…-20261109_153234）：它们是历次导出累积的历史副本，内容高度重叠。
            # 全解出来会让目录里出现三份几乎一样的日志（现场表述「三份日志一样吗」）。
            # 因此按设备序列号归并，只保留**时间戳最新**的那一份快照。
            latest_by_sn = _latest_prefix_per_sn(fw_prefixes)
            for sn, prefix in sorted(latest_by_sn.items()):
                group = prefix.rstrip("/").split("/")[-1]
                # 目录名统一用设备序列号（与 USB 侧 <SN> 一致），不再拼整段分组名，
                # 避免「AZL9861004V-20261109_153234_206-6f342b60」这种长目录。
                dst_dir = os.path.join(fw_root, _safe(sn, group))
                os.makedirs(dst_dir, exist_ok=True)
                base_len = len(prefix)
                for m in members:
                    name = m.filename
                    if not name.startswith(prefix) or m.is_dir():
                        continue
                    rel = name[base_len:]
                    if rel.split("/", 1)[0] in _GROUP_LOCAL_SUBDIRS:
                        # App 日志/诊断/SDK 是手机 App 自身产物，不属于这台设备的
                        # 固件日志；统一提到 <机型>/ 下只留最新一份，避免三台设备
                        # 各带一份 1 MB 的相同 App 日志。
                        continue
                    dest = os.path.join(dst_dir, *rel.split("/"))
                    _safe_extract_member(z, m, _unique_path(dest))
                out_dirs.append(dst_dir)
            dropped = len(fw_prefixes) - len(latest_by_sn)
            if dropped:
                announce(f"导出包内 {len(fw_prefixes)} 个设备快照中，"
                         f"{dropped} 个是同一设备的旧副本，已只保留最新一份")
            if flat_members:
                stem = _zip_stem(zip_path, bundle_name)
                sn = _sn_from_group(stem)
                dst_dir = os.path.join(fw_root, _safe(sn, stem or "firmware"))
                os.makedirs(dst_dir, exist_ok=True)
                for m in flat_members:
                    rel = m.filename[len("firmware/"):]
                    dest = os.path.join(dst_dir, *rel.split("/"))
                    _safe_extract_member(z, m, _unique_path(dest))
                out_dirs.append(dst_dir)

            # 手机 App 自身日志：优先旧版顶层 app/；否则从时间戳最新的设备分组
            # 里取；新版单设备包在 firmware/app/ 下。目标是 <机型>/app/，与
            # Windows 端根目录的 app/ 分属不同层级，文件名 ego-viewer-*.log 也
            # 天然区分。
            if _extract_local_subdir(z, members, fw_prefixes, "app", root):
                announce("导出包内 App 日志已解到 <机型>/app/（Android）")

            # 诊断包同样只留最新一份
            _extract_local_subdir(z, members, fw_prefixes, "diagnostics", root)

            # 包内 SDK：旧版在顶层，新版在设备分组里或 firmware/sdk/。统一落到
            # <机型>/sdk日志/；若随后从手机拉到实时 sdk-logs，_pull_one_dir 会
            # 整目录替换成更新版本，所以这里不会和实时日志形成两份。本地导入
            # （没有 adb）时它就是唯一来源。
            _extract_local_subdir(z, members, fw_prefixes, "sdk", root,
                                  dest_name="sdk日志")
    except zipfile.BadZipFile:
        announce(f"导出包不是有效的 zip，跳过解包：{os.path.basename(zip_path)}")
        return out_dirs
    groups = sorted(os.path.basename(d) for d in out_dirs)
    if groups:
        announce("导出包内设备：" + "、".join(groups))
    return out_dirs


def _zip_stem(zip_path: str, bundle_name: str = "") -> str:
    """导出包去掉 .zip 后缀的名字；拉回后文件名被统一改写时用原名。"""
    name = (bundle_name or os.path.basename(zip_path)).strip()
    return name[:-4] if name.lower().endswith(".zip") else name


def _bundle_flat_firmware_members(members) -> list:
    """新版单设备包里 firmware/ 根下的设备固件文件（排除手机自身子目录）。"""
    out = []
    for m in members:
        name = m.filename
        if m.is_dir() or not name.startswith("firmware/"):
            continue
        rel = name[len("firmware/"):]
        if not rel or rel.split("/", 1)[0] in _GROUP_LOCAL_SUBDIRS:
            continue
        out.append(m)
    return out


def _extract_local_subdir(z, members, fw_prefixes: List[str], sub: str,
                          dest_root: str, dest_name: str = "") -> bool:
    """把手机 App 自身产物解到机型目录；顶层、设备分组内、firmware/ 根下依次兼容。"""
    if _has_prefix(members, sub + "/"):
        _extract_prefixed(z, members, "", sub, dest_root, dest_name=dest_name)
        return True
    prefix = _latest_prefix_with(members, fw_prefixes, sub)
    if prefix:
        _extract_prefixed(z, members, prefix, sub, dest_root,
                          dest_name=dest_name)
        return True
    if _has_prefix(members, "firmware/" + sub + "/"):
        _extract_prefixed(z, members, "firmware/", sub, dest_root,
                          dest_name=dest_name)
        return True
    return False


def _has_prefix(members, prefix: str) -> bool:
    """zip 内是否有非目录成员位于 prefix 下（prefix 以 / 结尾）。"""
    return any(m.filename.startswith(prefix) and not m.is_dir() for m in members)


def _latest_prefix_with(members, prefixes: List[str], sub: str) -> str:
    """返回包含 sub/ 成员、且分组时间戳最新的 firmware 前缀；没有则空串。"""
    candidates = [p for p in prefixes if _has_prefix(members, p + sub + "/")]
    if not candidates:
        return ""
    return max(candidates, key=_prefix_stamp)


def _prefix_stamp(prefix: str) -> str:
    """从 firmware/<SN>-<YYYYMMDD>_<HHMMSS>/ 取时间戳，用于挑选最新快照。"""
    group = prefix.rstrip("/").split("/")[-1]
    m = _GROUP_SN_RE.match(group)
    return (m.group(2) + m.group(3)) if m else ""


def _extract_prefixed(z, members, prefix: str, sub: str, dest_root: str,
                      dest_name: str = "") -> None:
    """把 prefix+sub/ 下的成员解到 dest_root/<dest_name 或 sub>/，保留相对子目录。"""
    start = f"{prefix}{sub}/"
    target_name = dest_name or sub
    for m in members:
        name = m.filename
        if not name.startswith(start) or m.is_dir():
            continue
        rel = name[len(start):]
        if not rel:
            continue
        dest = os.path.join(dest_root, target_name, *rel.split("/"))
        if not os.path.exists(dest):
            _safe_extract_member(z, m, dest)


# 设备分组名：<SN>-<YYYYMMDD>_<HHMMSS>(-<hash>)?，取出 SN 与时间戳用于挑最新
_GROUP_SN_RE = re.compile(r"^([A-Za-z0-9]+?)-(\d{8})_(\d{6})")


def _sn_from_group(group: str) -> str:
    """从 `<SN>-<时间戳>` 分组名取原始大小写的序列号；认不出时返回原名。"""
    m = _GROUP_SN_RE.match(group or "")
    return m.group(1) if m else str(group or "")


def _serial_of_group(group: str) -> str:
    """从分组名/裸序列号目录名取设备序列号（统一大写，用于去重）。"""
    return _sn_from_group(group).upper()


def _latest_prefix_per_sn(prefixes: List[str]) -> Dict[str, str]:
    """按设备序列号归并快照，返回 {SN: 时间戳最新的那个分组前缀}。

    分组名形如 AZL9861004V-20261109_153234_206-6f342b60：
    SN=AZL9861004V，时间戳=20261109_153234。按 (时间戳) 取最大者。
    认不出 SN 的分组退化为用整段目录名做键（各算各的，不影响其它设备）。
    """
    best: Dict[str, tuple] = {}
    for prefix in prefixes:
        group = prefix.rstrip("/").split("/")[-1]
        m = _GROUP_SN_RE.match(group)
        if m:
            sn, stamp = m.group(1), m.group(2) + m.group(3)
            key = sn.upper()
        else:
            stamp, key = "", group
        if key not in best or stamp > best[key][0]:
            best[key] = (stamp, prefix)
    return {k: v[1] for k, v in best.items()}


def _bundle_device_prefixes(members) -> List[str]:
    """返回 zip 内所有 `firmware/<设备分组>-<时间戳>/` 的成员前缀（含末尾 /）。"""
    prefixes = set()
    for m in members:
        name = m.filename
        if not name.startswith("firmware/") or name.count("/") < 2:
            continue
        parts = name.split("/")
        idx = 1
        if len(parts) > 3 and parts[1] in _FW_SOURCE_DIRS:
            idx = 2
        if idx >= len(parts):
            continue
        group = parts[idx]
        if not _GROUP_RE.match(group):
            continue
        prefixes.add("/".join(parts[:idx + 1]) + "/")
    return sorted(prefixes)


def _safe_extract_member(z: zipfile.ZipFile, member, dest: str) -> None:
    """把单个成员写到 dest，拒绝逃逸出目标目录的路径（zip slip）。"""
    root = os.path.dirname(os.path.abspath(dest))
    os.makedirs(root, exist_ok=True)
    target = os.path.abspath(dest)
    if not (target == root or target.startswith(root + os.sep)):
        raise ValueError(f"压缩包包含不安全路径: {member.filename}")
    with z.open(member) as src, open(target, "wb") as fh:
        shutil.copyfileobj(src, fh)


def _flatten(local_dir: str, source_name: str = "") -> List[str]:
    """把 `adb pull <源目录> <local>` 多套出来的那一层剥掉。

    adb 的行为：目标不存在时，会把内容放进 `<local>/`；目标已存在时
    会再套一层以源目录名命名的子目录。剥壳只在**那一层名字等于源目录名**时才做，
    否则会把本该保留的设备分组目录（如 firmware_logs/AZLV.../）也压平。

    注：现行 pull_all 走「先拉 ASCII 临时目录再按设备分组挪位」，不再需要本函数；
    保留它是给手工排查/外部脚本处理 adb 多套层时用（有对应单测守行为）。
    """
    if not os.path.isdir(local_dir):
        return []
    if source_name:
        inner = os.path.join(local_dir, source_name)
        if os.path.isdir(inner):
            for name in os.listdir(inner):
                src = os.path.join(inner, name)
                dst = os.path.join(local_dir, name)
                if not os.path.exists(dst):
                    shutil.move(src, dst)
            try:
                os.rmdir(inner)
            except OSError:
                pass
    found = []
    for dirpath, _dirs, files in os.walk(local_dir):
        for f in files:
            found.append(os.path.join(dirpath, f))
    return found


def _folder_name(model: str, serial: str) -> str:
    """手机显示名 → 可用作目录名：Pixel_7 → Pixel 7。"""
    base = (model or "").replace("_", " ").strip() or serial
    return _safe(base, serial)


def _safe(name: str, fallback: str) -> str:
    keep = "-_.() abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    cleaned = "".join(c if c in keep else "_" for c in name).strip() or fallback
    return cleaned


# zip 内固件日志有两种排布，实测都出现过：
#   firmware/<SN>-<时间戳>-<hash>/...              （直接挂设备）
#   firmware/persisted/<SN>-<时间戳>-<hash>/...    （挂在 persisted 下）
# `persisted` 是来源类别，不是设备名，报成设备会误导。
_FW_SOURCE_DIRS = {"persisted"}

# 设备分组名形如 AZLV961004Y-20261020_100206_680-66437f2d：
# 大写序列号开头 + 时间戳。zip 里 firmware/ 下还可能有 app/ sdk/ diagnostics/
# 这类固定子目录，它们不是设备，不能混进设备分组。
_GROUP_RE = re.compile(r"^[A-Za-z0-9]+-\d{8}_\d{6}")
# 新版展开后的设备目录直接用裸序列号（AZLV96100A7），不再带时间戳。
_PLAIN_SN_RE = re.compile(r"^[A-Za-z0-9]{6,}$")


def _device_group_of(zip_name: str) -> str | None:
    """从 `firmware/...` 成员路径取出真实设备分组名；不是设备目录返回 None。"""
    parts = zip_name.split("/")
    idx = 1
    if len(parts) > 2 and parts[1] in _FW_SOURCE_DIRS:
        idx = 2
    if idx >= len(parts):
        return None
    name = parts[idx]
    return name if _GROUP_RE.match(name) else None


def summarize(dest_root: str) -> Dict[str, object]:
    """盘点 `<dest_root>/<机型>/` 下的手机产物，解析设备分组。

    结构（见 pull_all）：

        <dest_root>/firmware/<SN>/...           每台设备固件日志（与 SDK 实时拉取合并）
        <dest_root>/Pixel 7/手机导出包.zip      手机导出包（原样保留一份备查）
        <dest_root>/Pixel 7/app/ego-viewer-*.log Android App 日志（只留最新快照）
        <dest_root>/Pixel 7/diagnostics/...
        <dest_root>/Pixel 7/sdk日志/OrbbecSDK.log.txt

    设备固件按序列号放在导出根 firmware/，机型目录只保留手机自身产物；仍兼容
    历史导出目录（<机型>/<SN>、<机型>/firmware/、<机型>/固件日志/ 下的分组），
    避免旧目录无法清点。zip 仍会读一遍，用于补报未展开的设备分组与手机 App
    自身日志数量。

    返回 {"phones": [{"phone", "app_files", "bundles": [{"source", "zip"|"dir",
    "devices":[{group,files}], "app_files"}]}]}；只读，不改动任何文件。
    """
    root = dest_root
    phones = []
    if not os.path.isdir(root):
        return {"phones": phones}
    # 电脑端的 app/ sdk/ firmware/ 与本函数的手机目录同级，
    # 只认带手机产物特征的目录（导出包、手机日志或历史设备分组），其余跳过。
    pc_dirs = {"app", "sdk", "firmware", "sdk日志", "diagnostics"}
    for phone in sorted(os.listdir(root)):
        phone_dir = os.path.join(root, phone)
        if not os.path.isdir(phone_dir) or phone in pc_dirs:
            continue
        has_zip = bool(glob.glob(os.path.join(phone_dir, "*.zip")))
        device_dirs = _device_dirs_under(phone_dir)
        has_phone_logs = any(
            _files_under(os.path.join(phone_dir, sub))
            for sub in ("app", "diagnostics", "sdk日志"))
        if not (has_zip or device_dirs or has_phone_logs):
            continue
        bundles = []
        seen_groups = set()
        seen_serials = set()

        # 1) 已平铺展开的设备目录：每台设备一个分组
        for grp_dir in device_dirs:
            grp = os.path.basename(grp_dir)
            files = sum(len(fs) for _dp, _ds, fs in os.walk(grp_dir))
            bundles.append({
                "source": "dir",
                "dir": grp_dir,
                "devices": [{"group": grp, "files": files}],
                "app_files": 0,
            })
            seen_groups.add(grp)
            seen_serials.add(_serial_of_group(grp))

        # 2) 手机导出包（本次只拉最新那一个；补报尚未展开的设备分组）
        for zp in sorted(glob.glob(os.path.join(phone_dir, "*.zip"))):
            entry = {"source": "zip", "zip": zp, "devices": [], "app_files": 0}
            try:
                with zipfile.ZipFile(zp) as z:
                    names = z.namelist()
            except zipfile.BadZipFile:
                entry["error"] = "不是有效的 zip"
                bundles.append(entry)
                continue
            # 新版把 app/ 放在每个设备分组里，同一份日志有多份快照；按文件名去重，
            # 报「1 个 App 日志」而不是 3 个。旧版顶层 app/ 同样适用。
            entry["app_files"] = len({
                n.rsplit("/", 1)[-1] for n in names
                if (n.startswith("app/") or "/app/" in n) and not n.endswith("/")
            })
            groups: Dict[str, int] = {}
            for n in names:
                if not n.startswith("firmware/") or n.count("/") < 2:
                    continue
                g = _device_group_of(n)
                if not g or g in seen_groups or _serial_of_group(g) in seen_serials:
                    continue
                groups[g] = groups.get(g, 0) + 1
            entry["devices"] = [{"group": g, "files": c} for g, c in sorted(groups.items())]
            bundles.append(entry)

        # 3) 实际落盘的 Android App 日志数（<机型>/app/）。zip 里有但没解出来时
        #    仍以 zip 计数兜底，方便调用方判断「包里有 App 日志，但落地失败」。
        app_files = len(_files_under(os.path.join(phone_dir, "app")))
        if not app_files:
            app_files = max((int(b.get("app_files") or 0) for b in bundles), default=0)
        phones.append({"phone": phone, "app_files": app_files, "bundles": bundles})
    return {"phones": phones}


def _device_dirs_under(phone_dir: str) -> List[str]:
    """机型目录下的历史设备分组目录（兼容旧导出结构）。

    新导出的设备固件在导出根 firmware/<SN>/，不在机型目录。这里保留对旧结构
    <机型>/<SN>、<SN>-<时间戳>-<hash>、<机型>/firmware/ 与 <机型>/固件日志/
    的识别，避免历史导出目录清点不到。app/、diagnostics/、sdk日志/ 是手机 App
    自身产物，不是设备目录。
    """
    found: List[str] = []
    local_dirs = {"app", "sdk", "sdk日志", "diagnostics", "firmware", "固件日志"}
    for name in sorted(os.listdir(phone_dir)):
        p = os.path.join(phone_dir, name)
        if not os.path.isdir(p):
            continue
        if name in ("firmware", "固件日志"):
            for sub in sorted(os.listdir(p)):
                sp = os.path.join(p, sub)
                if os.path.isdir(sp) and (_GROUP_RE.match(sub) or _PLAIN_SN_RE.match(sub)):
                    found.append(sp)
                elif name == "firmware" and sub in _FW_SOURCE_DIRS:
                    for sub2 in sorted(os.listdir(sp)):
                        sp2 = os.path.join(sp, sub2)
                        if os.path.isdir(sp2) and _GROUP_RE.match(sub2):
                            found.append(sp2)
            continue
        if name in local_dirs:
            continue
        if _GROUP_RE.match(name) or _PLAIN_SN_RE.match(name):
            found.append(p)
    return found
