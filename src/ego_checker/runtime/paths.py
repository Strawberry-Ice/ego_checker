"""源码、安装包及冻结运行的路径职责。"""
from pathlib import Path
import sys

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PACKAGE_ROOT.parent.parent


def repository_root():
    if PACKAGE_ROOT.parent.name != 'src' or not (SOURCE_ROOT / 'main.py').is_file():
        raise RuntimeError('This operation requires a source checkout')
    return SOURCE_ROOT


def resource_path(name):
    path = PACKAGE_ROOT / 'resources' / name
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def application_directory():
    if getattr(sys, 'frozen', False):
        return Path(sys._MEIPASS)
    if PACKAGE_ROOT.parent.name == 'src' and (SOURCE_ROOT / 'main.py').is_file():
        return SOURCE_ROOT
    return Path(sys.executable).resolve().parent
