"""Qt-free orchestration for the device-log export page.

The collection, packaging and device-pull logic lived inside EGOCourier's
``ego_gui/device_tab.py`` QThreads.  It is extracted here so the EGOChecker
GUI can own only widgets and signal plumbing.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import config, evlog_pack, export_check, export_state, mobile_adb, orbbec_sdk
from .export_progress import PROGRESS_STAGES, ProgressMeter, stage_map, sub_progress

_FW_SUBDIR = "firmware"

_FIRMWARE_ERR_HINTS = {
    "dll":
        "未找到 OrbbecSDK.dll。\n"
        "该 DLL 由 EGOViewer 自带，位于其安装目录下。请确认"
        "「EGOViewer 根目录」选中的是本机安装目录（含 EGOViewer.exe 的那一层）。",
    "no_device":
        "Orbbec SDK 没有枚举到任何设备。\n"
        "请检查：\n"
        "  1) 设备是否已上电、USB 线是否插好；\n"
        "  2) 若设备刚配网（只走 Wi-Fi），确认它与本机在同一网段且能 ping 通；\n"
        "  3) 关闭 EGOViewer 后重试（两者会争抢设备）。",
    "busy":
        "设备正被其它程序占用。\n"
        "最常见的是 EGOViewer 正在使用该设备 —— 请先完全退出 EGOViewer 再重试。",
    "fw_disabled":
        "设备端未开启固件日志功能（SDK 报 Firmware log disabled）。\n"
        "请在 EGOViewer 中连接该设备，确认「设备信息」页的固件日志可正常导出；\n"
        "若那边也拉不到，需要先在设备侧打开日志开关。",
    "timeout":
        "等待设备回传固件日志超时。\n"
        "可能是日志文件过大或链路不稳定（USB 线接触不良 / Wi-Fi 干扰）。\n"
        "建议改为单台设备重试，并靠近路由器。",
    "unresponsive":
        "设备能枚举到，但读不动它（SDK 回包 0 字节，典型的 IO 失败）。\n"
        "这台设备大概率已经掉线或固件卡住：它仍留在枚举列表里，但实际已不响应。\n"
        "建议：\n"
        "  1) 重新插拔该设备的 USB 线，或给设备断电重启后重试；\n"
        "  2) 确认 EGOViewer 没有正连着它（两者会争抢设备）；\n"
        "  3) 若它只能走网线/Wi-Fi，确认该 IP 能 ping 通、交换机口正常。\n"
        "其它设备的日志不受影响。",
    "canceled":
        "操作已取消。",
}


class ExportCancelled(Exception):
    """User requested cancellation; the UI treats it as 'cancelled', not failure."""


@dataclass
class ExportRequest:
    root: str
    out_dir: str
    keys: list[str]
    stage_kwargs: dict = field(default_factory=dict)
    device_host: str = ""
    sdk_port: Optional[int] = None
    sdk_root: str = ""
    mobile_serials: list[str] = field(default_factory=list)
    mobile_bundle: str = ""
    firmware_serials: list[str] = field(default_factory=list)
    zip_first: bool = False
    incremental_since: Optional[float] = None
    prefix: str = "EGOViewer_logs"


@dataclass
class ExportOutcome:
    export_dir: str
    zip_path: str = ""
    mobile_summary: dict = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    collected_files: int = 0
    size_bytes: int = 0


def _want(should_cancel: Optional[Callable[[], bool]]) -> bool:
    return bool(should_cancel and should_cancel())


class _CancelEvent:
    """Adapt a callable cancellation predicate to the Event-like API used by
    ``mobile_adb`` / ``orbbec_sdk`` (``is_set`` / ``wait``)."""

    def __init__(self, should_cancel: Optional[Callable[[], bool]]):
        self._should_cancel = should_cancel

    def is_set(self) -> bool:
        return _want(self._should_cancel)

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout or 0))
        while time.monotonic() < deadline:
            if self.is_set():
                return True
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        return self.is_set()


def _check_cancel(should_cancel) -> None:
    if _want(should_cancel):
        raise ExportCancelled("操作已取消")


def _safe_leaf(name: str) -> str:
    cleaned = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name)
    return cleaned.strip(" .") or "device"


def _max_network_devices() -> Optional[int]:
    raw = getattr(config, "FIRMWARE_MAX_NETWORK_DEVICES", 3)
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return 3
    return number if number > 0 else None


def _firmware_error_hint(err) -> str:
    kind = getattr(err, "kind", "other")
    head = _FIRMWARE_ERR_HINTS.get(kind)
    if head:
        return f"{head}\n\n（原始错误：{err}）"
    return f"固件日志导出失败：{err}"


def _human_size(value) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024.0
    return f"{size:.1f}GB"


def _fmt_dur(seconds) -> str:
    seconds = max(0.0, float(seconds or 0))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _diag(log_dir: str, text: str) -> None:
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "export_diag.log"), "a",
                  encoding="utf-8") as stream:
            stream.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")
    except Exception:  # noqa: BLE001 - diagnostics must never break an export
        pass


def _resolve_device_dir(export_root: str, serial: str, mobile_ok: bool = True,
                        fw_subdir: str = "") -> str:
    """Find an existing device folder for ``serial`` under ``export_root``."""
    sn = (serial or "").strip()
    if not sn:
        return ""
    root = os.path.abspath(export_root)
    if fw_subdir:
        direct = os.path.join(root, fw_subdir, _safe_leaf(sn))
        if os.path.isdir(direct):
            return direct
    else:
        direct = os.path.join(root, _safe_leaf(sn))
        if os.path.isdir(direct):
            return direct
    if not mobile_ok:
        return ""
    want = _safe_leaf(sn).upper()
    try:
        for name in sorted(os.listdir(root)):
            if fw_subdir and name.lower() == fw_subdir.lower():
                continue
            sub = os.path.join(root, name)
            if not os.path.isdir(sub):
                continue
            cand_exact = os.path.join(sub, _safe_leaf(sn))
            if os.path.isdir(cand_exact):
                return cand_exact
            try:
                leaves = os.listdir(sub)
            except OSError:
                continue
            for leaf in sorted(leaves):
                if not leaf.upper().startswith(want + "-"):
                    continue
                candidate = os.path.join(sub, leaf)
                if os.path.isdir(candidate):
                    return candidate
    except OSError:
        pass
    return ""


def _pull_firmware_from_device(fw_root, at, sdk_root, status=None, progress=None,
                               cancel_event=None, device_host="", port=None,
                               prefer_ip="", skip_serials=(), only_serials=(),
                               skip_mobile_serials=True) -> list:
    """Pull firmware logs from every reachable device into ``fw_root/firmware/<SN>``."""
    emit = status or (lambda _text: None)
    prog = progress or (lambda _pct: None)

    def label_of(info, leaf):
        return " · ".join(p for p in (info.get("name"), info.get("serial"),
                                      info.get("connection") or "") if p) or leaf

    emit("通过 Orbbec SDK 从设备实时拉取固件日志（与 EGOViewer「导出日志」一致）…"
         "（保持设备连接）")
    target_ip = (prefer_ip or device_host or "").strip()
    if target_ip:
        emit(f"优先设备 IP：{target_ip}（先拉这台，其余设备同样会拉）")

    stage_root = os.path.join(fw_root, "_staging")
    os.makedirs(stage_root, exist_ok=True)
    try:
        result = orbbec_sdk.export_all_firmware_logs(
            stage_root, sdk_root=sdk_root,
            cancel_event=cancel_event,
            note_cb=emit,
            progress_cb=lambda pct, name: prog(pct),
            include_network=False,
            prefer_ip=target_ip,
            prefer_port=int(port or 0),
            skip_serials=skip_serials,
            max_network=_max_network_devices(),
            only_serials=only_serials)
    except orbbec_sdk.OrbbecSdkError as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelled("操作已取消") from exc
        shutil.rmtree(stage_root, ignore_errors=True)
        raise RuntimeError(_firmware_error_hint(exc)) from exc

    out = []
    try:
        for folder, info in result.get("ok", {}).items():
            serial = (info.get("serial") or "").strip()
            leaf = _safe_leaf(serial) if serial else _safe_leaf(folder)
            dest_dir = (_resolve_device_dir(fw_root, serial,
                                            mobile_ok=skip_mobile_serials,
                                            fw_subdir=_FW_SUBDIR)
                        or os.path.join(fw_root, _FW_SUBDIR, leaf))
            os.makedirs(dest_dir, exist_ok=True)
            for path in info.get("paths", []):
                base = os.path.basename(path)
                dest = os.path.join(dest_dir, base)
                if os.path.exists(dest):
                    stem, ext = os.path.splitext(base)
                    base = f"{stem}_{int(at)}{ext}"
                    dest = os.path.join(dest_dir, base)
                shutil.move(path, dest)
                out.append((dest, f"{_FW_SUBDIR}/{leaf}/{base}"))
            emit(f"设备 {label_of(info, leaf)}：{len(info.get('paths', []))} 个文件")
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)

    errors = result.get("errors") or []
    if not out:
        by_kind = {}
        for error in errors:
            by_kind.setdefault(error.get("kind", "other"), []).append(
                str(error.get("name") or "未知设备"))
        parts = []
        for kind, names in by_kind.items():
            head = _FIRMWARE_ERR_HINTS.get(kind, "").splitlines()
            parts.append(f"{head[0] if head else kind}：{'、'.join(names)}")
        detail = "；".join(parts)
        raise RuntimeError(
            "所有设备均未拉取到固件日志" + (f"（{detail}）" if detail else ""))
    if errors:
        def why(error):
            kind = error.get("kind") or "other"
            head = _FIRMWARE_ERR_HINTS.get(kind, "").splitlines()
            return head[0] if head else str(error.get("error") or "")
        emit(f"有 {len(errors)} 台设备拉取失败，其余设备产物已保留："
             + "；".join(f"{error.get('name') or '未知设备'}（{why(error)}）"
                        for error in errors))
    return out


def precheck_firmware(sdk_root: str = "", device_ip: str = "") -> str:
    """Return a user-facing blocking error, or '' when the firmware pull may run."""
    try:
        dll = orbbec_sdk.find_sdk_dll(sdk_root)
    except Exception:  # noqa: BLE001
        dll = ""
    if not dll:
        return ("已勾选「设备固件日志」，但未找到 OrbbecSDK.dll。\n"
                "OrbbecSDK.dll 由 EGOViewer 自带；请确认「EGOViewer 根目录」"
                "选中的是含 EGOViewer.exe 的安装目录。")
    host = (device_ip or "").strip()
    if not host:
        return ""
    try:
        from . import wifi as wifi_mod
        if wifi_mod.ping(host, timeout_ms=1500):
            return ""
    except Exception:  # noqa: BLE001
        return ""
    return f"Ping {host} 不通。设备固件日志需要能经网络访问该 IP；仍可继续尝试导出。"


def apply_incremental(filters: dict, keys: Iterable[str], root: str,
                      enabled: bool, *, status=None) -> tuple[dict, Optional[dict]]:
    """Merge the last successful export watermark into ``start``.

    Returns ``(filters, ctx)``; ``ctx`` is set only when the watermark really
    applies and must be committed after a successful export.
    """
    emit = status or (lambda _text: None)
    if not enabled:
        return filters, None
    if "manual" in filters:
        emit("[增量] 手动勾选模式不适用增量，按手动选择导出")
        return filters, None
    local_keys = [key for key in keys if key in export_state.LOCAL_KEYS]
    if not local_keys:
        emit("[增量] 本次未选 app/SDK 日志，增量不生效")
        return filters, None
    if not root or not os.path.isdir(root):
        return filters, None
    watermark = export_state.effective_watermark(root, local_keys)
    user_start = filters.get("start")
    user_end = filters.get("end")
    stamp = float(user_end) if user_end is not None else time.time()
    ctx = {"root": root, "keys": local_keys, "stamp": stamp, "since": watermark}
    if watermark is None:
        emit("[增量] 当前分类还没有导出记录，本次先全量导出并记录起点")
        return filters, ctx
    if user_start is not None and float(user_start) > watermark + 1:
        emit(f"[增量] 开始时间晚于上次增量起点 "
             f"{export_state.format_stamp(watermark)}，保留原起点")
        return filters, None
    filters = dict(filters)
    filters["start"] = watermark
    emit(f"[增量] 只导出 {export_state.format_stamp(watermark)} 之后新增的 app/SDK 日志")
    return filters, ctx


def commit_incremental(ctx: Optional[dict], export_path: str, *, status=None) -> None:
    emit = status or (lambda _text: None)
    if not ctx:
        return
    try:
        export_state.set_watermarks(
            ctx["root"], ctx["keys"], ctx["stamp"], export_dir=export_path)
    except OSError as exc:
        emit(f"[增量] 记录导出起点失败：{exc}")
        return
    emit(f"[增量] 已把 {export_state.format_stamp(ctx['stamp'])} 记为新的增量起点"
         "（下次只导此后的新增日志）")


def _mobile_covered_serials(mobile_summary: Optional[dict],
                            export_dir: str = "") -> set[str]:
    serials: set[str] = set()
    pattern = getattr(mobile_adb, "_GROUP_SN_RE", None)
    for phone in (mobile_summary or {}).get("phones", []):
        for bundle in phone.get("bundles", []):
            for device in bundle.get("devices", []):
                group = str(device.get("group") or "").strip()
                if not group:
                    continue
                match = pattern.match(group) if pattern else None
                serials.add((match.group(1) if match else group).upper())
    # 手机侧 firmware_logs 兜底已并入导出根 firmware/<SN>/，但这类目录不在
    # mobile_summary 的机型分组里；扫一遍实际落盘的设备目录，避免 SDK 重复拉同一台。
    fw_root = os.path.join(export_dir, "firmware") if export_dir else ""
    if fw_root and os.path.isdir(fw_root):
        try:
            names = sorted(os.listdir(fw_root))
        except OSError:
            names = []
        for name in names:
            path = os.path.join(fw_root, name)
            if not os.path.isdir(path):
                continue
            if not any(files for _dp, _ds, files in os.walk(path)):
                continue
            match = pattern.match(name) if pattern else None
            serials.add((match.group(1) if match else name).upper())
    return serials


def _collect_mobile(request: ExportRequest, export_dir: str, mobile_summary,
                    status, progress, should_cancel) -> dict:
    if _want(should_cancel):
        raise ExportCancelled("操作已取消")
    status("拉取手机日志（adb / 本地导出包）…")
    adb = mobile_adb.find_adb()
    if not adb:
        if request.mobile_serials and not request.mobile_bundle:
            raise RuntimeError(
                "未找到 adb，请安装 Android platform-tools 并加入 PATH，"
                "或选择手机导出的 zip 后重试")
        status("未找到 adb：只导入本地手机导出包，无法拉取手机实时 sdk 日志")
    started = time.monotonic()
    if request.mobile_serials:
        count = len(request.mobile_serials)
        for index, serial in enumerate(request.mobile_serials):
            status(f"[{index + 1}/{count}] 拉取手机 {serial} 的日志…")
            progress(stage_map("mobile", index * 100 / count,
                               reserve=PROGRESS_STAGES["import"][0]))
            mobile_adb.pull_all(
                adb or "", serial, export_dir,
                note=status,
                progress=lambda pct, _i=index: progress(
                    stage_map("mobile",
                              (_i * 100 + min(float(pct or 0), 100.0)) / count,
                              reserve=PROGRESS_STAGES["import"][0])),
                cancel_event=_CancelEvent(should_cancel),
                bundle_zip=request.mobile_bundle if index == 0 else "")
    else:
        status("导入本地手机导出包…")
        mobile_adb.pull_all(
            adb or "", "", export_dir, note=status,
            progress=lambda pct: progress(
                stage_map("mobile", pct,
                          reserve=PROGRESS_STAGES["import"][0])),
            cancel_event=_CancelEvent(should_cancel),
            bundle_zip=request.mobile_bundle)
    summary = mobile_adb.summarize(export_dir)
    # 设备固件已按序列号并入导出根 firmware/，可能不在机型分组里；
    # 用实际落盘目录与导出包分组合并去重后报数。
    device_count = len(_mobile_covered_serials(summary, export_dir))
    app_count = sum(int(phone.get("app_files") or 0)
                    for phone in summary.get("phones", []))
    status(f"手机日志拉取结束：{device_count} 个设备分组、"
           f"{app_count} 个 Android App 日志，耗时 "
           f"{_fmt_dur(time.monotonic() - started)}")
    if not app_count:
        raise RuntimeError(
            "文件缺失：手机 App 日志（Android/iOS）未导出。\n"
            "请先在手机上 EGOViewer 的设备日志页点「导出到内部」，再点「写入外部路径」"
            "发布到手机公共目录 Download/EgoViewer/firmware_logs/（旧版在应用外部"
            "目录 files/firmware_logs/），或将导出 zip 保存到手机的 Download 等"
            "可读目录，再重新导出。")
    return summary


def _pull_firmware(request: ExportRequest, export_dir: str, pull_at: float,
                   mobile_summary, status, progress, should_cancel) -> list:
    start = request.stage_kwargs.get("start")
    end = request.stage_kwargs.get("end")
    pull_name = datetime.fromtimestamp(pull_at).strftime("%Y%m%d-%H%M%S")
    if _want(should_cancel):
        raise ExportCancelled("操作已取消")
    _kept, _stamp, within = evlog_pack.filter_firmware_pull(
        [], pull_at, start=start, end=end)
    if not within:
        status(f"本次固件日志拉取时间 {pull_name} 早于所选时间段起点，跳过 firmware"
               "（如需包含请把时间段起点往前调）")
        return []
    mobile_ok = ("mobile" in request.keys
                 and (bool(request.mobile_serials) or bool(request.mobile_bundle)))
    return _pull_firmware_from_device(
        export_dir, pull_at, request.sdk_root,
        status=status,
        progress=lambda pct: progress(stage_map("firmware", pct)),
        cancel_event=_CancelEvent(should_cancel),
        device_host=request.device_host, port=request.sdk_port,
        skip_serials=_mobile_covered_serials(mobile_summary, export_dir),
        only_serials=request.firmware_serials,
        skip_mobile_serials=mobile_ok)


def _zip_export(export_dir: str, status, progress, should_cancel) -> str:
    import zipfile
    zip_path = export_dir.rstrip("\\/") + ".zip"
    base = os.path.basename(export_dir.rstrip("\\/"))
    files = []
    for dirpath, _dirnames, filenames in os.walk(export_dir):
        for name in filenames:
            files.append(os.path.join(dirpath, name))
    total = len(files)
    status(f"先压缩再导出：把 {total} 个文件打包为 {os.path.basename(zip_path)}…")
    written = 0
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for full in files:
                if _want(should_cancel):
                    raise ExportCancelled("操作已取消")
                rel = os.path.relpath(full, export_dir).replace("\\", "/")
                archive.write(full, f"{base}/{rel}")
                written += 1
                if total:
                    progress(stage_map("pack", written * 100 / total))
    except BaseException:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except OSError:
            pass
        raise
    status(f"压缩完成：{zip_path}（{_human_size(os.path.getsize(zip_path))}）")
    try:
        shutil.rmtree(export_dir)
        status(f"已清理导出目录：{os.path.basename(export_dir)}（仅保留 zip）")
    except OSError as exc:
        status(f"提示：未能清理导出目录（{exc}）：{export_dir}")
    return zip_path


def _discard_partial(export_dir: str, zip_path: str = "", status=None) -> None:
    emit = status or (lambda _text: None)
    if zip_path and os.path.isfile(zip_path):
        try:
            os.remove(zip_path)
        except OSError:
            pass
    if not export_dir or not os.path.isdir(export_dir):
        return
    shutil.rmtree(export_dir, ignore_errors=True)
    emit(f"已清理本次未完成的导出目录：{os.path.basename(export_dir)}")


def run_one_click_export(request: ExportRequest, *, status=None, progress=None,
                         should_cancel=None) -> ExportOutcome:
    """Run a one-click export and return its on-disk outcome.

    Callbacks must be thread-safe; the GUI adapters forward them as Qt signals.
    """
    emit = status or (lambda _text: None)
    prog = progress or (lambda _pct: None)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    export_dir = os.path.join(request.out_dir, f"EGO_export_{ts}")
    zip_path = ""
    clock = {"t": time.monotonic()}
    try:
        if any(key not in ("firmware", "mobile") for key in request.keys):
            emit(f"识别 EGOViewer 根目录：{request.root}")
        os.makedirs(export_dir, exist_ok=True)
        _diag(request.out_dir,
              f"开始导出 keys={','.join(request.keys)}"
              + (f" 设备IP={request.device_host}" if request.device_host else "")
              + f" SDK={request.sdk_root or '(未指定)'}")
        _diag(request.out_dir,
              f"输出根目录 {request.out_dir}（本次目录 {os.path.basename(export_dir)}）")
        try:
            usage = shutil.disk_usage(request.out_dir)
            _diag(request.out_dir,
                  f"输出盘剩余 {_human_size(usage.free)} / 总 {_human_size(usage.total)}")
        except Exception:  # noqa: BLE001
            pass

        collected: dict = {}
        mobile_summary = None
        mobile_covers_firmware = (
            "mobile" in request.keys
            and (bool(request.mobile_serials) or bool(request.mobile_bundle)))
        if "mobile" in request.keys and (request.mobile_serials or request.mobile_bundle):
            clock["t"] = time.monotonic()
            mobile_summary = _collect_mobile(request, export_dir, mobile_summary,
                                              emit, prog, should_cancel)
            _diag(request.out_dir,
                  f"手机日志拉取结束：耗时 {_fmt_dur(time.monotonic() - clock['t'])}")

        if "firmware" in request.keys:
            if _want(should_cancel):
                raise ExportCancelled("操作已取消")
            pull_at = time.time()
            clock["t"] = time.monotonic()
            try:
                firmware_items = _pull_firmware(request, export_dir, pull_at,
                                                mobile_summary, emit, prog,
                                                should_cancel)
            except RuntimeError as exc:
                if not mobile_covers_firmware:
                    raise
                emit(f"电脑端未拉到固件日志（{exc}）；本次以手机导出包为准继续")
                firmware_items = []
            firmware_bytes = sum(os.path.getsize(path) for path, _rel in firmware_items
                                 if os.path.exists(path))
            _diag(request.out_dir,
                  f"固件日志拉取结束：{len(firmware_items)} 个文件，"
                  f"{_human_size(firmware_bytes)}，耗时 "
                  f"{_fmt_dur(time.monotonic() - clock['t'])}")
            if firmware_items:
                collected["firmware"] = [
                    {"abs": path, "rel": rel, "from_name": True}
                    for path, rel in firmware_items]
            elif mobile_covers_firmware:
                emit("固件日志由手机导出包提供（firmware/<SN>/），电脑端无可用设备")

        app_sdk = [key for key in request.keys if key not in ("firmware", "mobile")]
        if "mobile" in request.keys and "app" in app_sdk:
            app_sdk.remove("app")
            emit("已勾选手机日志：App 日志取手机 Android 端（<机型>/app/），"
                 "跳过电脑端 Windows App 日志")
        if app_sdk:
            emit("收集本机 SDK 日志…" if app_sdk == ["sdk"]
                 else "收集本机 app/SDK 日志…")
            clock["t"] = time.monotonic()
            _staged, collected_local = evlog_pack.stage(
                request.root, export_dir, app_sdk,
                progress_cb=lambda pct: prog(stage_map("stage", pct)),
                should_cancel=lambda: _want(should_cancel),
                **request.stage_kwargs)
            collected.update(collected_local)
            _diag(request.out_dir,
                  "本机日志收集结束："
                  + "、".join(f"{key} {len(value)} 个"
                              for key, value in collected.items())
                  + f"，耗时 {_fmt_dur(time.monotonic() - clock['t'])}")

        file_count = sum(len(items) for items in collected.values())
        has_mobile = bool(
            mobile_summary and any(
                phone.get("app_files")
                or any(bundle.get("devices") or bundle.get("app_files")
                       for bundle in phone.get("bundles", []))
                for phone in mobile_summary.get("phones", [])))
        if file_count == 0 and not has_mobile:
            if request.incremental_since:
                raise RuntimeError(
                    f"自 {export_state.format_stamp(request.incremental_since)} 以来"
                    "没有新增的 app/SDK 日志。如需重新全量导出，请取消"
                    "「只导新增日志」或点「清除记录」。")
            start = request.stage_kwargs.get("start")
            end = request.stage_kwargs.get("end")
            if start is not None or end is not None:
                def fmt(value):
                    return (datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
                            if value else "不限")
                raise RuntimeError(
                    f"在所选时间段（{fmt(start)} ～ {fmt(end)}）内未找到任何日志。"
                    "请把「时间段」放宽（起点可往前调），或改用「手动勾选文件」。")
            raise RuntimeError("按所选分类未找到任何日志，请检查 EGOViewer 安装目录")

        summary = mobile_summary or {"phones": []}
        missing = export_check.missing_items(export_dir, request.keys, summary)
        if missing:
            export_check.write_missing_report(export_dir, missing)
            emit("文件缺失：" + "；".join(missing))
        summary["missing"] = missing
        emit(f"已导出 {file_count} 个电脑端日志文件"
             + ("（另含手机日志）" if has_mobile else "")
             + f"到：{export_dir}")
        if request.zip_first:
            zip_path = _zip_export(export_dir, emit, prog, should_cancel)
        prog(100)
        size = 0
        if zip_path and os.path.isfile(zip_path):
            size = os.path.getsize(zip_path)
        elif os.path.isdir(export_dir):
            size = sum(os.path.getsize(os.path.join(dp, name))
                       for dp, _dirs, names in os.walk(export_dir)
                       for name in names)
        return ExportOutcome(export_dir=export_dir, zip_path=zip_path,
                             mobile_summary=summary, missing=missing,
                             collected_files=file_count, size_bytes=size)
    except (ExportCancelled, evlog_pack.OperationCancelled):
        emit("一键导出已取消")
        _discard_partial(export_dir, zip_path, emit)
        raise ExportCancelled("操作已取消")
    except Exception as exc:
        import traceback
        _diag(request.out_dir, f"导出失败：{type(exc).__name__}: {exc}")
        _diag(request.out_dir, "堆栈：\n" + traceback.format_exc())
        _discard_partial(export_dir, zip_path, emit)
        raise


def run_pack_export(request: ExportRequest, *, status=None, progress=None,
                    should_cancel=None) -> str:
    """Collect, optionally pull firmware, and package logs into a zip."""
    emit = status or (lambda _text: None)
    prog = progress or (lambda _pct: None)
    work = tempfile.mkdtemp(prefix="evlog_")
    pull_work = tempfile.mkdtemp(prefix="evlog_fw_")
    staged_share = 60 if ("app" in request.keys or "sdk" in request.keys) else 0
    pack_cb = sub_progress([("stage", staged_share), ("pack", 40)])
    try:
        external = {}
        if "firmware" in request.keys:
            pull_at = time.time()
            fw_root = os.path.join(pull_work, "firmware")
            started = time.monotonic()
            paths = _pull_firmware_from_device(
                fw_root, pull_at, request.sdk_root,
                status=emit,
                progress=lambda pct: prog(stage_map("firmware", pct)),
                cancel_event=_CancelEvent(should_cancel),
                device_host=request.device_host, port=request.sdk_port,
                only_serials=request.firmware_serials,
                skip_mobile_serials=False)
            emit(f"固件日志拉取结束：{len(paths)} 个文件，耗时 "
                 f"{_fmt_dur(time.monotonic() - started)}")
            if paths:
                # stage() prefixes the category directory itself; strip the
                # firmware/ prefix already present in the pull result.
                external["firmware"] = [
                    (path, rel.split("/", 1)[1]
                     if rel.startswith("firmware/") else rel)
                    for path, rel in paths]
        emit("收集并筛选日志…")
        _staged, collected = evlog_pack.stage(
            request.root, work, request.keys,
            progress_cb=lambda pct: prog(stage_map("stage", pct)),
            should_cancel=lambda: _want(should_cancel),
            external=external,
            **request.stage_kwargs)
        count = sum(len(items) for items in collected.values())
        if count == 0:
            if request.incremental_since:
                raise RuntimeError(
                    f"自 {export_state.format_stamp(request.incremental_since)} 以来"
                    "没有新增的 app/SDK 日志。如需重新全量导出，请取消"
                    "「只导新增日志」或点「清除记录」。")
            raise RuntimeError("按当前筛选未找到任何日志，请调整筛选范围")
        emit(f"共收集 {count} 个日志文件，开始压缩…")
        zip_path = evlog_pack.pack_staged(
            work, request.out_dir, request.root, collected, prefix=request.prefix,
            max_age_days=request.stage_kwargs.get("max_age_days"),
            start=request.stage_kwargs.get("start"),
            end=request.stage_kwargs.get("end"),
            progress_cb=lambda pct: prog(pack_cb(pct)),
            should_cancel=lambda: _want(should_cancel))
        emit(f"打包完成：{zip_path}"
             f"（{_human_size(os.path.getsize(zip_path))}）")
        prog(100)
        return zip_path
    except evlog_pack.OperationCancelled as exc:
        emit("打包已取消")
        raise ExportCancelled("操作已取消") from exc
    except ExportCancelled:
        raise
    except Exception as exc:
        import traceback
        _diag(request.out_dir, f"打包导出失败：{type(exc).__name__}: {exc}\n"
               + traceback.format_exc())
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(pull_work, ignore_errors=True)


__all__ = [
    "ExportCancelled", "ExportRequest", "ExportOutcome",
    "run_one_click_export", "run_pack_export",
    "_pull_firmware_from_device", "precheck_firmware",
    "apply_incremental", "commit_incremental",
]
