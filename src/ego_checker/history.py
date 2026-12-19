"""会话记录（分析历史）登记簿：每次分析完成后写一条 JSON。

历史库只保存指向报告、数据目录和统计结果的元信息，不复制报告内容。
报告或数据目录被手动删除/移动后，记录保留并标记为“报告缺失”或“数据目录缺失”。
存储位置：``<data>/history/sessions.json``（原子写入，损坏时自动归档）。

本模块与 ``ego_checker.data.sessions`` 无关：后者负责发现录制会话，本模块
只记录本工具跑过的分析任务。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ego_checker.runtime.user_data import data_directory

HISTORY_DIR = data_directory() / "history"
SESSIONS_JSON = HISTORY_DIR / "sessions.json"

_MUTABLE_FIELDS = {
    "status", "note", "kind", "root", "out_root", "html_path", "html_paths",
    "updated_at", "summary", "parts", "device_labels", "duration_s",
}


class HistoryError(Exception):
    """登记簿读写失败（文件损坏且无法归档、无权限等）。"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=1)
    with open(tmp, "w", encoding="utf-8") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def load_sessions() -> List[Dict[str, Any]]:
    """读取全部记录（新→旧）。文件不存在返回空表。"""
    if not SESSIONS_JSON.exists():
        return []
    try:
        raw = json.loads(SESSIONS_JSON.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        bad = SESSIONS_JSON.with_name(
            f"sessions.bad-{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        try:
            os.replace(SESSIONS_JSON, bad)
        except OSError as archive_error:
            raise HistoryError(f"历史登记簿损坏且无法归档：{exc}") from archive_error
        return []
    if isinstance(raw, dict):
        raw = raw.get("sessions", [])
    rows = [row for row in raw if isinstance(row, dict) and row.get("id")]
    rows.sort(key=lambda row: row.get("created_at") or "", reverse=True)
    return rows


def _save_all(rows: List[Dict[str, Any]]) -> None:
    _atomic_write(SESSIONS_JSON, {"version": 1, "sessions": rows})


def _normalized_paths(html_path: str, html_paths: Optional[List[str]]) -> List[str]:
    paths: List[str] = []
    for value in list(html_paths or []) + ([html_path] if html_path else []):
        text = _norm_path(value)
        if text and text not in paths:
            paths.append(text)
    return paths


def record_analysis(
    *,
    kind: str,
    root: str,
    out_root: str,
    html_path: str = "",
    html_paths: Optional[List[str]] = None,
    status: str,
    summary: Optional[Dict[str, Any]] = None,
    parts: Optional[List[Dict[str, Any]]] = None,
    device_labels: Optional[List[str]] = None,
    duration_s: Optional[float] = None,
    created_at: Optional[str] = None,
    note: str = "",
) -> Dict[str, Any]:
    """写入一条分析记录并返回该记录。

    同一输出目录 + 同一状态 + 数据目录在 3 秒内重复登记视为重复回调，
    直接返回已有记录不新增。
    """
    rows = load_sessions()
    now = created_at or _now_iso()
    norm_root = _norm_path(root)
    saved_paths = _normalized_paths(html_path, html_paths)
    for row in rows[:5]:
        if (row.get("status") == status and _norm_path(row.get("root")) == norm_root
                and _norm_path(row.get("out_root")) == _norm_path(out_root)):
            if _within_seconds(row.get("created_at"), now, 3.0):
                return row
    entry = {
        "id": uuid.uuid4().hex,
        "created_at": now,
        "updated_at": now,
        "status": status,          # finished / partial / failed
        "kind": kind,              # single / multi / flat
        "root": norm_root,
        "out_root": _norm_path(out_root),
        "html_path": saved_paths[0] if saved_paths else "",
        "html_paths": saved_paths,
        "summary": summary or {},
        "parts": parts or [],
        "device_labels": device_labels or [],
        "duration_s": duration_s,
        "note": note or "",
    }
    rows.insert(0, entry)
    _save_all(rows)
    return entry


def update_session(session_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    """修改备注/标签等可变字段。"""
    unknown = set(fields) - _MUTABLE_FIELDS
    if unknown:
        raise ValueError(f"不支持修改的字段：{sorted(unknown)}")
    rows = load_sessions()
    for row in rows:
        if row.get("id") == session_id:
            row.update(fields)
            row["updated_at"] = _now_iso()
            _save_all(rows)
            return row
    return None


def _report_paths(row: Dict[str, Any]) -> List[str]:
    paths = row.get("html_paths")
    if not isinstance(paths, list):
        paths = []
    if row.get("html_path"):
        paths = [row["html_path"], *paths]
    result: List[str] = []
    for path in paths:
        text = str(path or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def delete_session(session_id: str, *, delete_files: bool = False) -> bool:
    """删除记录；``delete_files`` 为真时一并删除其引用的报告文件。

    永不删除数据目录。
    """
    rows = load_sessions()
    kept, removed = [], None
    for row in rows:
        if row.get("id") == session_id:
            removed = row
            continue
        kept.append(row)
    if removed is None:
        return False
    if delete_files:
        for path in _report_paths(removed):
            try:
                Path(path).unlink()
            except OSError:
                pass
    _save_all(kept)
    return True


def prune_missing(rows: Optional[List[Dict[str, Any]]] = None) -> int:
    """标记报告/数据目录是否仍存在，返回“报告缺失”条数（不删记录）。"""
    rows = rows if rows is not None else load_sessions()
    missing = 0
    for row in rows:
        paths = _report_paths(row)
        row["_html_missing"] = not any(path and Path(path).is_file() for path in paths)
        row["_missing_report_count"] = sum(
            1 for path in paths if not (path and Path(path).is_file()))
        root = (row.get("root") or "").strip()
        row["_root_missing"] = not (root and Path(root).is_dir())
        if row["_html_missing"]:
            missing += 1
    return missing


def find_sessions(root: Optional[str] = None, out_root: Optional[str] = None,
                  status: Optional[str] = None) -> List[Dict[str, Any]]:
    """按数据目录/输出目录/状态过滤，供其他页面反查。"""
    want_root = _norm_path(root) if root else None
    want_out = _norm_path(out_root) if out_root else None
    result = []
    for row in load_sessions():
        if want_root is not None and _norm_path(row.get("root")) != want_root:
            continue
        if want_out is not None and _norm_path(row.get("out_root")) != want_out:
            continue
        if status is not None and row.get("status") != status:
            continue
        result.append(row)
    return result


# --------------------------------------------------------------------- helpers
def _norm_path(value: Optional[str]) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _within_seconds(left: Optional[str], right: str, limit: float) -> bool:
    try:
        first = datetime.fromisoformat(str(left))
        second = datetime.fromisoformat(str(right))
    except (TypeError, ValueError):
        return False
    return abs((second - first).total_seconds()) <= limit


def summarize_results(results) -> Dict[str, Any]:
    """从 PartResult 列表抽取记录用统计，与 HTML 报告首页口径一致。"""
    from ego_checker.reporting import outputs as rep

    stats = rep.compute_stats(results)
    summary = {
        "total": stats["total"],
        "normal": stats["normal"],
        "abnormal": stats["abnormal"],
        "errors": stats["errors"],
        "unverified": stats["unverified"],
        "whitelisted": stats["whitelisted"],
        "pass_s": round(float(stats["pass_s"]), 1),
        "fail_s": round(float(stats["fail_s"]), 1),
        "collect_s": round(float(stats["collect_s"]), 1),
    }
    for key in ("audio_unverified", "audio_suspected"):
        if key in stats:
            summary[key] = stats[key]
    return summary


def summarize_parts(results) -> List[Dict[str, Any]]:
    """每个 Part 一行的精简信息，用于详情面板的 Part 表。"""
    rows: List[Dict[str, Any]] = []
    for result in results:
        roles = "/".join(
            (camera.label or role) for role, camera in result.cameras.items()) or "-"
        devices = list(dict.fromkeys(
            str(value) for value in
            (getattr(result, "camera_device_by_role", {}) or {}).values() if value))
        for name in getattr(result, "device_labels", []) or []:
            text = str(name or "").strip()
            if text and text not in devices:
                devices.append(text)
        if not devices:
            devices = list(getattr(result, "device_metadata_by_device", {}) or {})
        rows.append({
            "name": getattr(result, "name", "") or "",
            "data_folder": getattr(result, "data_folder", "") or "",
            "data_path": str(getattr(result, "path", "") or ""),
            "data_dirs": list(getattr(result, "data_dirs", []) or []),
            "status": getattr(result, "business_status", "") or "",
            "cameras": roles,
            "devices": devices,
            "fps": round(float(getattr(result, "fps", 0) or 0), 1),
            "duration_s": round(float(getattr(result, "duration_s", 0) or 0), 1),
            "firmware": getattr(result, "firmware", "") or "",
        })
    return rows


def device_labels_of(results) -> List[str]:
    """结果中出现过的设备名（去重，保持出现顺序）。"""
    labels: List[str] = []
    for result in results:
        candidates = list((getattr(result, "camera_device_by_role", {}) or {}).values())
        candidates += list(getattr(result, "device_labels", []) or [])
        candidates += list(getattr(result, "device_metadata_by_device", {}) or {})
        for name in candidates:
            text = str(name or "").strip()
            if text and text not in labels:
                labels.append(text)
    return labels


__all__ = [
    "HistoryError", "SESSIONS_JSON", "load_sessions", "record_analysis",
    "update_session", "delete_session", "prune_missing", "find_sessions",
    "summarize_results", "summarize_parts", "device_labels_of",
]
