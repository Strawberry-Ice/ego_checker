#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ============================================================================
# runtime/version.py — 标题栏 / 报告 / 打包的版本与构建日期
# ============================================================================

from pathlib import Path
from datetime import datetime
from ego_checker.runtime.paths import PACKAGE_ROOT, SOURCE_ROOT, resource_path
import re

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def load_version(path=None):
    """读取 version.toml 中的 version 字段 (非空字符串).

    源码默认读取仓库 config/version.toml，安装与冻结环境读取随包派生版本；缺失或非法配置直接报错，
    避免 GUI、报告和打包目录悄悄使用不同版本。Python < 3.11 使用 tomli。
    """
    p = Path(path) if path else (SOURCE_ROOT / "config/version.toml"
        if PACKAGE_ROOT.parent.name == "src" and (SOURCE_ROOT / "main.py").is_file()
        else resource_path("version.toml"))
    with p.open("rb") as stream:
        version = tomllib.load(stream).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"{p}: version 必须是非空字符串")
    return version.strip()


APP_VERSION = load_version()


def load_build_date(path=None):
    """构建日期来自内嵌版本资源；源码运行不借用旧构建或当前日期。"""
    if path is None and PACKAGE_ROOT.parent.name == 'src' and (SOURCE_ROOT / 'main.py').is_file():
        return '源码运行'
    p = Path(path) if path is not None else resource_path('version.toml')
    with p.open('rb') as stream:
        value = tomllib.load(stream).get('build_date')
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{8}', value):
        raise ValueError(f'{p}: build_date 必须为 YYYYMMDD 日期字符串')
    datetime.strptime(value, '%Y%m%d')
    return value


BUILD_DATE = load_build_date()


def application_title():
    return f"数采分析工具      {APP_VERSION} {BUILD_DATE}"


def package_directory_name(version=APP_VERSION):
    """校验版本格式，返回包含版本号的交付目录名。"""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version):
        raise ValueError("打包版本只能包含字母、数字、点、下划线和短横线")
    return f"EGOChecker_{version}"


__all__ = ["load_version", "APP_VERSION", "load_build_date", "BUILD_DATE", "application_title", "package_directory_name"]
