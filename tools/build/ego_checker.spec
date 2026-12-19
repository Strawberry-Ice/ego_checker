# -*- mode: python ; coding: utf-8 -*-
import os
import runpy
from pathlib import Path
ROOT = Path(SPECPATH).resolve().parents[1]
runpy.run_path(str(ROOT / 'setup.py'))['prepare_version'](ROOT)

# version.toml 随包 (GUI/报告读版本)，PNG 供 Qt 运行时窗口图标使用。
_datas = [(str(ROOT / 'src/ego_checker/resources/version.toml'), 'ego_checker/resources'),
          (str(ROOT / 'src/ego_checker/resources/app_icon.png'), 'ego_checker/resources')]
# BLE 配网依赖及 VC++ 运行库：必须放进 onefile 的 lib/，目标电脑没有
# EGOViewer 也能扫描设备。缺失时直接失败，避免产出不能配网的交付包。
for _name in ('EgoLowBle.dll', 'msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'):
    _library = ROOT / 'lib' / _name
    if not _library.is_file():
        raise SystemExit(f'Missing required bundled library: {_library}')
    _datas.append((str(_library), 'lib'))
# 可选: 若项目目录存在 ffmpeg.exe 则捆绑 (用户无需自装)
if (ROOT / 'ffmpeg.exe').is_file():
    _datas.append((str(ROOT / 'ffmpeg.exe'), '.'))

a = Analysis(
    [str(ROOT / 'main.py')],
    pathex=[str(ROOT / 'src')],
    binaries=[],
    datas=_datas,
    hiddenimports=['mcap.reader', 'mcap.writer', 'lz4.frame', 'zstandard'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pandas'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='EGOChecker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / 'src/ego_checker/resources/app_icon.ico'),
)
