#!/usr/bin/env python3
"""保持源码启动入口，GUI与CLI实现位于应用包。"""
from pathlib import Path
import sys

if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
from ego_checker.app.cli import main

if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(main())
