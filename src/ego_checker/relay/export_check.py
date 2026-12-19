"""导出产物的文件完整性检查（只读）。

导出完成后按本次勾选的分类检查落盘结果，给 UI 提供「文件缺失」清单：

  · 手机 App 日志：统一看 <机型>/app/ 下是否有日志。Android 当前走 adb；
    未来 iOS 通道只要沿用同一个 app/ 目录，这里无需改判据。
  · 电脑端 app/sdk：看导出根目录的 app/、sdk/。
  · 设备固件：统一看导出根目录的 firmware/；手机导出包展开的设备日志也并入
    该目录，机型目录只保留手机自身产物。

手机 App 日志缺失属于「这次导出不可用」，由导出线程在拉取阶段直接中止并
提示；本模块负责完成阶段的清单与 ``缺失文件.txt``，两者文案保持一致。
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Iterable, List, Optional


def _files_under(root: str) -> List[str]:
    """递归列出目录下所有文件；目录不存在返回空列表。"""
    if not os.path.isdir(root):
        return []
    return [os.path.join(dp, f) for dp, _ds, fs in os.walk(root) for f in fs]


def missing_items(export_dir: str, keys: Iterable[str],
                  mobile_summary: Optional[dict] = None) -> List[str]:
    """返回本次导出缺失的文件项（面向用户的中文描述）。

    keys 是本次实际勾选的分类（含 "mobile"）；mobile_summary 是手机导出汇总，
    结构见 mobile_adb.summarize（phones[].app_files）；设备固件不再从手机汇总
    计数，而是以实际落盘到 firmware/ 的文件为准。
    只读，不创建/修改任何文件。
    """
    selected = set(keys or [])
    missing: List[str] = []
    phones = list((mobile_summary or {}).get("phones") or [])

    if "mobile" in selected:
        if not phones:
            missing.append("手机 App 日志（Android/iOS）：未找到手机导出包")
        for ph in phones:
            if not int(ph.get("app_files") or 0):
                name = str(ph.get("phone") or "手机")
                missing.append(f"{name} 的 App 日志（Android/iOS）")

    # 勾了手机日志时 app 日志取手机端，电脑端 app/ 本来就不收集，不能误报。
    if "app" in selected and "mobile" not in selected:
        if not _files_under(os.path.join(export_dir, "app")):
            missing.append("电脑端 App 日志（app/）")

    if "sdk" in selected:
        if not _files_under(os.path.join(export_dir, "sdk")):
            missing.append("电脑端 SDK 日志（sdk/）")

    if "firmware" in selected:
        if not _files_under(os.path.join(export_dir, "firmware")):
            missing.append("设备固件日志（firmware/）")

    return missing


def write_missing_report(export_dir: str, missing: Iterable[str]) -> str:
    """把缺失清单写到 <导出目录>/缺失文件.txt，返回文件路径；无缺失返回空串。

    放在压缩之前调用，清单会一起进 zip，避免用户只转发 zip 时看不到缺失说明。
    """
    items = [str(m) for m in (missing or []) if str(m).strip()]
    if not items or not export_dir:
        return ""
    try:
        os.makedirs(export_dir, exist_ok=True)
        path = os.path.join(export_dir, "缺失文件.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("数采分析工具 导出缺失文件\n")
            fh.write("=" * 28 + "\n")
            fh.write(f"导出时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n")
            fh.write(f"导出目录：{os.path.abspath(export_dir)}\n\n")
            fh.write("缺失项：\n")
            for item in items:
                fh.write(f"  - {item}\n")
            fh.write(
                "\n说明：勾选手机日志时，App 日志缺失会中止本次导出；\n"
                "其他分类缺失只提示，不影响已导出的其它文件。\n")
        return path
    except OSError:
        # 缺失清单写不进去不能影响导出本身；调用方仍会弹窗提示。
        return ""
