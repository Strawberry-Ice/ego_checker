"""data.discovery 的实现。"""
from ego_checker.domain.identity import _device_serial_from_path, _group_token, _imu_device_name, _part_token, _part_token_of, _session_device_keys, _session_role_key
from ego_checker.domain.constants import ROLE_LABELS, ROLE_ORDER
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from ego_checker.domain.constants import FRAMES_ROLE_MAP, FRAMES_SUFFIX


def _role_from_name(name: str) -> Optional[str]:
    """按文件名关键词分配角色 (可变相机数)."""
    n = name.lower()
    if "audio" in n:
        return None
    # 腕带相机 (WristCam-L / WristCam-R, 单目, 无 camera 关键字)
    if "wrist" in n:
        device_side = re.search(r'wristcam[-_](l|r)(?=[_.-]|$)', n)
        if device_side:
            return 'wrist_left' if device_side[1] == 'l' else 'wrist_right'
        if "left" in n or "-l" in n or "_l" in n:
            return "wrist_left"
        if "right" in n or "-r" in n:
            return "wrist_right"
        return None
    if "camera" not in n:
        return None
    if "side" in n:
        if "left" in n and "right" not in n:
            return "side_left"
        if "right" in n and "left" not in n:
            return "side_right"
    if "left" in n and "right" not in n:
        return "left_rgb"
    if "right" in n and "left" not in n:
        return "right_rgb"
    if "front" in n:
        return "front_rgb"
    if "back" in n or "rear" in n:
        return "back_rgb"
    if "top" in n:
        return "top_rgb"
    if "camera_depth" in n:    # 深度RGB 相机 (如 camera_depth_rgb)
        return "depth_rgb"
    if "camera_up" in n:       # 上目相机 (如 camera_up)
        return "up_rgb"
    numbered = re.search(r"(?:^|[_-])camera[_-]?(\d+)(?=[_.-]|$)", n)
    if numbered:
        return "camera" + str(int(numbered.group(1)))
    if "color" in n:           # 彩色相机 (如 camera_color)
        return "color_rgb"
    return None


def _role_from_frames_name(name: str) -> Optional[str]:
    """Ego/iPhone *_frames.csv 的传感器名 → 角色 (如 COLOR_SIDE_LEFT → side_left)."""
    n = Path(name).stem.lower().replace("_frames", "")
    for k, v in FRAMES_ROLE_MAP.items():
        if k in n:
            return v
    return None






def _mcap_aux_role(name: str) -> str:
    """mcap 作为额外相机源时的角色 (如 depth mcap → 'depth')."""
    n = name.lower()
    if "depth" in n:
        return "depth"
    return "camera_aux"












def _firmware_from_meta(part_dir: Path) -> str:
    """从目录 meta 或 MCAP 内嵌 metadata 读取固件版本。

    多设备会话的 part_dir 是会话根目录, 其下无 meta, meta 在各设备子目录里.
    只在当前目录 + 直接子目录 (设备目录) 找 meta, 不递归进 partNNNN 子目录 (提速).

    单设备录制时 part_dir 可能是分段目录 (part0001), meta 在上一级录制目录,
    因此本级与子目录都找不到时, 向内层目录名判定: 若自身是 part/rec/clip 分段目录,
    再向上查父目录 (录制根), 其下同样不递归进 partNNNN 子目录.
    """
    import json

    def _read_meta(d: Path):
        try:
            for f in d.glob("meta_*.json"):
                data = json.loads(f.read_text(encoding="utf-8"))
                dev = data.get("device", {})
                fw = dev.get("firmware_version")
                if fw:
                    return str(fw)
                devs = data.get("devices")
                if isinstance(devs, list) and devs:
                    fw = devs[0].get("firmware_version")
                    if fw:
                        return str(fw)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _find_in_dir(part_dir: Path) -> str:
        fw = _read_meta(part_dir)
        if fw:
            return fw
        # 直接子目录 (设备目录, 如 EGO_AZET... / WristCam-L...), 跳过 part/rec/clip 数据目录
        try:
            for d in part_dir.iterdir():
                if not d.is_dir() or _excluded_dir(d.name):
                    continue
                if re.match(r'^(part|rec|clip)_?\d+', d.name, re.IGNORECASE):
                    continue
                fw = _read_meta(d)
                if fw:
                    return fw
        except OSError:
            pass
        return ""

    for source in Path(part_dir).glob("*.mcap"):
        try:
            from ego_checker.data.crypto import CryptoError, looks_encrypted
            # 加密源在扫描阶段不读取内嵌元数据，避免为识别固件版本整文件解密。
            if looks_encrypted(source):
                continue
            from ego_checker.data.mcap_metadata import read_mcap_metadata
            data, _provenance = read_mcap_metadata(source)
            device = data.get("device", {}) if isinstance(data, dict) else {}
            if isinstance(device, dict) and device.get("firmware_version"):
                return str(device["firmware_version"])
        except (OSError, ValueError, TypeError, CryptoError):
            continue
    fw = _find_in_dir(part_dir)
    if fw:
        return fw
    # 单设备: part_dir 为分段目录 (part0001) 时, meta 位于上一级录制目录
    if re.match(r'^(part|rec|clip)_?\d+', part_dir.name, re.IGNORECASE):
        parent = part_dir.parent
        if parent != part_dir:
            fw = _find_in_dir(parent)
            if fw:
                return fw
            # 会话根目录下 meta 在设备子目录: 父目录的父级再查一层设备目录
            grand = parent.parent
            if grand != parent:
                try:
                    for d in grand.iterdir():
                        if not d.is_dir() or _excluded_dir(d.name):
                            continue
                        if re.match(r'^(part|rec|clip)_?\d+', d.name, re.IGNORECASE):
                            continue
                        fw = _read_meta(d)
                        if fw:
                            return fw
                except OSError:
                    pass
    return ""




def _excluded_dir(name: str) -> bool:
    n = name.lower()
    return (n.startswith('.') or n.startswith('frame_dumps')
            or 'sei_extracted' in n or n == '__pycache__'
            or 'output' in n or n.endswith('_output'))


_TIMELINE_BASIS_TOKENS = ('field1', 'timestamp_us', 'log_time',
                          'mixed', 'empty', 'unknown')
_TIMELINE_STREAM_NAME = re.compile(
    r'^(?P<source>.+)_(?P<stream>imu|grip|audio(?:_[0-9]+)?)$')


def _mcap_derived_timeline(stem: str, mcap_stems) -> bool:
    """IMU/音频/夹爪旁路时间戳命名 `{MCAP名}_{流}_{字段标识}.csv`.

    只有同目录确实存在同名 MCAP 时才排除，避免把真实输入 `*_imu.csv` 当成派生文件。
    """
    if not mcap_stems:
        return False
    for token in _TIMELINE_BASIS_TOKENS:
        suffix = '_' + token
        if not stem.endswith(suffix):
            continue
        match = _TIMELINE_STREAM_NAME.match(stem[:-len(suffix)])
        if match and match.group('source') in mcap_stems:
            return True
    return False


def _csv_source_kind(path: Path, mcap_stems=None) -> Optional[str]:
    """保留明确的数据流，排除传输包及辅助导出文件。"""
    low = path.name.lower()
    stem = path.stem.rstrip().lower()
    if path.suffix.lower() != ".csv":
        return None
    # iOS 汇总表也带 WristCam 前缀，但不包含逐帧时间戳。
    if re.search(r"(?:^|_)summary$", stem):
        return None
    # `*_field1.csv` 与按字段标识命名的 MCAP 旁路时间戳都不能再被当作输入。
    glove_export = re.fullmatch(r"(.+)_glove_[lr]_field1", stem)
    if ("sei" in low or stem.endswith("_field1")
            or (glove_export and glove_export.group(1) in mcap_stems)
            or _mcap_derived_timeline(stem, mcap_stems)
            or re.search(r"(?:^|_)packets(?:_|$)", stem)):
        return None
    if "audio" in low:
        return "audio" if low.endswith("_pts.csv") else None
    if "imu" in low:
        return "imu"
    # 夹爪位置流：通用 grip/gripper 命名与 UMI 固件 mag_encoder 命名同等识别，
    # 与 MCAP 路径 _is_grip_topic 口径一致；排除 _pts 辅助导出。
    if (("grip" in low or "mag_encoder" in low or "magencoder" in low)
            and "_pts" not in low):
        return "grip"
    if "camera" in low or _role_from_name(path.name) in ("wrist_left", "wrist_right"):
        return "camera"
    if low.endswith(FRAMES_SUFFIX) and _role_from_frames_name(path.name) is not None:
        return "camera"
    return None


def _recording_directories(root, checkpoint=None):
    """Post-order scan with cached DirEntry stats and explicit link-cycle errors."""
    pending = [(root, None)]
    visited = {}
    while pending:
        if checkpoint:
            checkpoint()
        directory, files = pending.pop()
        if files is not None:
            yield directory, files
            continue
        try:
            actual = directory.resolve(strict=True)
            if actual in visited:
                raise OSError(f"目录重复引用（可能形成环路）：{directory} → {visited[actual]}")
            visited[actual] = directory
            files, children = [], []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if checkpoint:
                        checkpoint()
                    if entry.is_file():
                        files.append(directory / entry.name)
                    elif entry.is_dir() and not _excluded_dir(entry.name):
                        children.append(directory / entry.name)
        except OSError as exc:
            raise OSError(f"目录读取异常：{directory}：{exc}") from exc
        pending.append((directory, sorted(files, key=lambda p: p.name)))
        pending.extend((child, None) for child in sorted(children, key=lambda p: p.name, reverse=True))


def discover_parts(root: Path, input_mode: str = "single", *, checkpoint=None,
                   layout_mode: str = "separate", pairing_level: str = "meta",
                   private_key: Optional[str] = None) -> Tuple[List[Dict], str]:
    """递归发现所有 part (录制段).

    返回 (parts, error); 每个 part 为 dict:
      {"name", "path", "cameras": {role: [csv_path,...]}, "imu": [csv_path,...]}

    规则:
      - 递归扫描 root 下所有含 camera / imu 的 CSV。
      - 相机文件按 (所在目录, _group_token) 分组 => 一个 part。
      - IMU 文件同理并入同 part。
      - 单个目录内无 part 编号 => 整个目录视为一个 part。
      - layout_mode='flat' 时，同一设备目录并存多次录制会按 meta 声明拆成多个会话。
    """
    if input_mode not in ("single", "multi"):
        return [], "会话数据类型仅支持 single（单设备）或 multi（多设备）"
    if layout_mode not in ("separate", "flat"):
        return [], "落盘格式仅支持 separate（录制独立目录）或 flat（多次录制平铺）"
    if pairing_level not in ("meta", "parent"):
        return [], "配对等级仅支持 meta（meta校验配对）或 parent（父目录配对）"
    root = Path(root).absolute()
    parts: List[Dict] = []
    seen: Dict[Tuple[str, str], Dict] = {}

    def scan_dir(d: Path, source_files):
        if checkpoint:
            checkpoint()
        files = []
        mcap_files = []
        jd_groups = {}
        from ego_checker.data.jd import camera_file, CAMERA_ROLES, BASE_PATTERN
        # 先收集本目录的 MCAP 名，用于识别同目录派生时间戳 CSV（避免误当输入）。
        mcap_stems = {f.stem.lower() for f in source_files
                      if f.suffix.lower() == ".mcap"}
        for f in source_files:
            if checkpoint:
                checkpoint()
            jd_camera = camera_file(f.name)
            if jd_camera is not None:
                base, camera = jd_camera
                jd_groups.setdefault(base, {})[CAMERA_ROLES[camera]] = [f]
            elif _csv_source_kind(f, mcap_stems) is not None:
                files.append(f)
            elif f.suffix.lower() == ".mcap":
                mcap_files.append(f)
        for base, cameras in sorted(jd_groups.items()):
            imu = d / (base + "_imu.csv")
            parts.append({"name": base, "path": d, "cameras": cameras,
                          "imu": [imu], "extra": {}, "mcap": None, "jd": True})
        if jd_groups:
            # IMU already belongs to its exact file group, not the whole Task.
            files = [f for f in files if not any(f.name == base + "_imu.csv" for base in jd_groups)]
        # 目录含 .mcap: 若同时有 CSV 相机 (如 4路RGB pts.csv + depth mcap), 不劫持;
        # 仅当无 CSV 相机时才视为纯 mcap part (相机视频在 mcap 里).
        has_csv_cam = any(_csv_source_kind(f, mcap_stems) == "camera" for f in files)
        if mcap_files and not has_csv_cam:
            for mc in mcap_files:
                parts.append({"name": mc.stem if re.fullmatch(BASE_PATTERN, mc.stem) else d.name, "path": d,
                              "cameras": {}, "imu": [], "extra": {}, "mcap": mc})
            return
        for f in files:
            kind = _csv_source_kind(f, mcap_stems)
            # 必需流格式错误须进入分析并报告，不能被嗅探静默隐藏。
            gkey = _group_token(f.name)
            key = (str(d), gkey)
            part = seen.get(key)
            if part is None:
                # 单设备: part 列显示 part 目录名 (如 part0001); 仅当组标识与目录名
                # 不同 (同目录存在多个 part) 时才叠加后缀区分
                pname = d.name
                if gkey and gkey != d.name:
                    pname = f"{d.name}_{gkey}"
                part = {"name": pname,
                        "path": d, "cameras": {}, "imu": [], "extra": {}, "mcap": None}
                seen[key] = part
                parts.append(part)
            if kind == "grip":
                part.setdefault("extra", {}).setdefault("grip", []).append(f)
            elif kind == "audio":
                part.setdefault("extra", {}).setdefault("audio", []).append(f)
            elif kind == "imu":
                part["imu"].append(f)
            else:
                role = _role_from_frames_name(f.name) if f.name.lower().endswith(FRAMES_SUFFIX) else None
                if role is None:
                    role = _role_from_name(f.name)
                if role is None:
                    role = "camera" + str(len(part["cameras"]) + 1)
                part["cameras"].setdefault(role, []).append(f)
        # 目录同时有 CSV 相机与 mcap (如 4路RGB + depth mcap): 把 mcap 作为额外相机源
        if mcap_files:
            for mc in mcap_files:
                role = _mcap_aux_role(mc.name)
                gkey = _group_token(mc.name)
                key = (str(d), gkey)
                part = seen.get(key)
                if part is None:
                    pname = d.name
                    if gkey and gkey != d.name:
                        pname = f"{d.name}_{gkey}"
                    part = {"name": pname, "path": d,
                            "cameras": {}, "imu": [], "extra": {}, "mcap": None}
                    seen[key] = part
                    parts.append(part)
                part["cameras"].setdefault(role, []).append(mc)

    try:
        for directory, source_files in _recording_directories(root, checkpoint):
            scan_dir(directory, source_files)
    except OSError as exc:
        return [], str(exc)
    if not parts:
        return [], f"在 {root} 下未找到任何含 camera / imu 的 CSV 或 .mcap 文件"

    if layout_mode == "flat":
        # 同一设备目录并存多次录制：按文件名时间戳拆分，单/多设备均生效。
        from ego_checker.data.sessions import split_flat_recordings
        parts = split_flat_recordings(root, parts, checkpoint=checkpoint)
    if input_mode == "multi":
        from ego_checker.data.sessions import group_explicit_sessions
        parts = group_explicit_sessions(root, parts, checkpoint=checkpoint,
                                        pairing_level=pairing_level)
    elif layout_mode == "flat":
        from ego_checker.data.sessions import annotate_single_flat_sessions
        parts = annotate_single_flat_sessions(root, parts, checkpoint=checkpoint)

    # 加密源：登记解密同伴文件或按需解密条件；扫描阶段不生成整文件副本，
    # 读取层经 resolve_source 在首次读取时解密到输出目录缓存。原始路径保持不变
    # （SEI 等伴随产物仍写在源文件旁）。
    from ego_checker.data.crypto import prepare_part_sources
    prepare_part_sources(parts, root, private_key=private_key)

    # 若只有孤立的相机而无 IMU, 仍保留 (IMU 检查标注无数据)
    return parts, ""


def _device_meta_files(d: Path) -> List[Path]:
    """返回设备元数据；兼容设备根目录及 UMI 的 calib/ 子目录布局。"""
    try:
        files = list(d.glob("meta_*.json"))
        calib = d / "calib"
        if calib.is_dir():
            files.extend(calib.glob("meta_*.json"))
        return sorted(set(files), key=lambda path: str(path))
    except OSError:
        return []


def _device_recording_identity(d: Path) -> Optional[Tuple[str, str]]:
    """读取录制会话的 (UUID, 开始时间)，两项均保留用于多机配对。"""
    import json
    for meta in _device_meta_files(d):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        recording = data.get("recording", {})
        if not isinstance(recording, dict):
            continue
        uuid = str(recording.get("uuid") or "").strip()
        start_time = str(recording.get("start_time") or "").strip()
        if uuid or start_time:
            return uuid, start_time
    return None


def _device_recording_group_id(d: Path) -> str:
    """读取明确的跨设备录制组 ID；该证据优先于目录名和近似时间。"""
    import json

    for meta in _device_meta_files(d):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        session = data.get("session", {})
        recording = data.get("recording", {})
        candidates = []
        if isinstance(session, dict):
            candidates.append(session.get("recording_group_id"))
        if isinstance(recording, dict):
            candidates.append(recording.get("recording_group_id"))
        for value in candidates:
            group_id = str(value or "").strip()
            if group_id:
                return group_id
    return ""


def _session_firmware_summary(part: Dict, device_keys: Dict[Path, str]) -> str:
    """按设备标识稳定显示固件，避免合并行只保留首台设备版本。"""
    entries = []
    for directory in part.get("device_dirs", []):
        directory = Path(directory)
        prefix = str(directory.resolve()) + os.sep
        owners = list(dict.fromkeys(
            owner for source, owner in device_keys.items()
            if str(Path(source).resolve()).startswith(prefix)
        ))
        owner = owners[0] if len(owners) == 1 else _device_role(directory)
        firmware = _firmware_from_meta(directory)
        if firmware:
            entries.append(f"{owner}:{firmware}")
    return "；".join(sorted(entries))


def _device_role(d: Path) -> str:
    """返回设备目录的设备角色 (归一化小写字母数字).

    优先读 meta_*.json 的 device.name (EGO / WristCam-L / WristCam-R / EGO_Pro...),
    否则从目录名取首个字母数字词兜底.
    """
    import json
    try:
        for m in _device_meta_files(d):
            data = json.loads(m.read_text(encoding="utf-8"))
            dev = data.get("device", {})
            name = dev.get("name") if isinstance(dev, dict) else None
            if name:
                return re.sub(r"[^a-z0-9]", "", str(name).lower())
    except Exception:  # noqa: BLE001
        pass
    m = re.match(r"^([A-Za-z][A-Za-z0-9]*)", d.name)
    return m.group(1).lower() if m else ""


def _is_ego_device(device: object) -> bool:
    """仅用于报告中将EGO产品排在前面，不作为会话准入条件。"""
    normalized = re.sub(r"[^A-Z0-9]", "", str(device or "").upper())
    return normalized.startswith("EGO")


def _device_session_order(device: object) -> int:
    """稳定排列主设备、左右腕带和 UMI，保证报告相机顺序可复现。"""
    name = str(device)
    if _is_ego_device(name):
        return 0
    if name == "WristCam-L":
        return 1
    if name == "WristCam-R":
        return 2
    if name.upper().startswith("UMI["):
        return 3
    return 9


def _mcap_recording_group_id(reader) -> str:
    """读取 MCAP Metadata 中的跨设备录制组 ID。"""
    values = set()
    for metadata in reader.iter_metadata():
        fields = metadata.metadata if isinstance(metadata.metadata, dict) else {}
        for key, value in fields.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized == "recordinggroupid" and str(value).strip():
                values.add(str(value).strip())
    if len(values) > 1:
        raise ValueError("MCAP recording_group_id 冲突")
    return next(iter(values), "")
