"""Windows 任务栏图标身份：源码运行时不使用解释器图标。"""
import ctypes
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from ego_checker.ui.application import (  # noqa: E402
    APP_USER_MODEL_ID, _set_windows_taskbar_identity,
)


@unittest.skipUnless(sys.platform == "win32", "仅 Windows 验证任务栏身份")
class WindowsTaskbarIdentityTests(unittest.TestCase):
    def test_identity_is_applied_to_current_process(self):
        _set_windows_taskbar_identity()
        app_id = ctypes.c_wchar_p()
        result = ctypes.windll.shell32.GetCurrentProcessExplicitAppUserModelID(
            ctypes.byref(app_id))
        self.assertEqual(0, result)
        self.assertEqual(APP_USER_MODEL_ID, app_id.value)


if __name__ == "__main__":
    unittest.main()
