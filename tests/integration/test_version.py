"""Verify the GUI uses the configured version and reject invalid version data."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from pathlib import Path
import json
import importlib.util
from datetime import datetime, timezone
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel
from ego_checker.ui.application import _destroy_main_window
import ego_checker.ui.window as fsync_gui
import ego_checker.reporting.outputs as fsync_report
import ego_checker.runtime.version as version_info
from ego_checker.runtime.version import APP_VERSION, load_version, load_build_date, package_directory_name


class VersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_application_identity_is_ascii_with_chinese_display_name(self):
        code = (
            'import json; import ego_checker.ui.window as fsync_gui; app=fsync_gui.create_application(["数采分析工具"]); '
            'print(json.dumps([app.applicationName(),app.applicationDisplayName(),'
            'app.desktopFileName(),app.arguments()[0]]))'
        )
        result = subprocess.run([sys.executable, '-B', '-c', code],
                                cwd=Path(__file__).resolve().parents[2],
                                env=dict(os.environ, QT_QPA_PLATFORM='offscreen',
                                         PYTHONPATH=os.pathsep.join([str(_REPOSITORY / 'src'), str(_REPOSITORY)])),
                                capture_output=True, text=True, encoding='utf-8',
                                check=True, timeout=15)
        self.assertEqual(json.loads(result.stdout),
                         ['EGOChecker', version_info.application_title(), 'EGOChecker', 'EGOChecker'])

    def test_configured_version_matches_file(self):
        self.assertEqual(APP_VERSION, load_version())

    def test_package_directory_includes_configured_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "version.toml"
            for version in ("V6", "V7", "V7.1", "V0.1.2"):
                with self.subTest(version=version):
                    path.write_text(f'version = "{version}"\n')
                    self.assertEqual(package_directory_name(load_version(path)),
                                     f"EGOChecker_{version}")

    def test_package_directory_rejects_unsafe_version(self):
        for version in ("", "../V7", "V7/extra", "V7\\extra", " V7", ".."):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    package_directory_name(version)

    def test_gui_title_shows_version_and_build_date_without_status_bar_version(self):
        with patch.object(version_info, "APP_VERSION", "V7.1"), \
             patch.object(version_info, "BUILD_DATE", "20261020"):
            window = fsync_gui.MainWindow()
            try:
                self.assertEqual(window.windowTitle(), "数采分析工具      V7.1 20261020")
                self.assertEqual(window.statusBar().currentMessage(), '就绪')
                self.assertFalse(any('V7.1' in label.text() for label in window.statusBar().findChildren(QLabel)))
                window._on_progress('part0001', 0, 2)
                self.assertIn('分析中', window.statusBar().currentMessage())
                self.assertEqual(window.windowTitle(), "数采分析工具      V7.1 20261020")
            finally:
                window.close()
                _destroy_main_window(window)

    def test_source_title_is_explicit_without_reusing_build_date(self):
        self.assertEqual(load_build_date(), '源码运行')
        window = fsync_gui.MainWindow()
        try:
            self.assertEqual(window.windowTitle(), f'数采分析工具      {APP_VERSION} 源码运行')
        finally:
            window.close()
            _destroy_main_window(window)

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('xvfb-run') and shutil.which('xprop'),
                         'Native X11 title requires Linux Xvfb and xprop')
    def test_native_x11_title_does_not_append_the_application_name(self):
        code = (
            'import json,subprocess; from ego_checker.ui.application import create_application; '
            'from ego_checker.ui.window import MainWindow; '
            'app=create_application(["EGOChecker"]); window=MainWindow(); window.show(); app.processEvents(); '
            'native=subprocess.check_output(["xprop","-id",hex(int(window.winId())),"_NET_WM_NAME"],text=True,encoding="utf-8"); '
            'print(json.dumps(dict(title=window.windowTitle(),display=app.applicationDisplayName(),native=native))); '
            'window.close()'
        )
        result = subprocess.run(['xvfb-run', '-a', sys.executable, '-B', '-c', code],
                                cwd=_REPOSITORY, capture_output=True, text=True, encoding='utf-8',
                                env=dict(os.environ, QT_QPA_PLATFORM='xcb',
                                         PYTHONPATH=os.pathsep.join([str(_REPOSITORY / 'src'), str(_REPOSITORY)])),
                                check=True, timeout=20)
        data = json.loads(result.stdout)
        self.assertEqual(data['title'], version_info.application_title())
        self.assertEqual(data['display'], data['title'])
        self.assertIn('= "' + data['title'] + '"', data['native'])
        self.assertEqual(data['native'].count('数采分析工具'), 1)

    def test_build_date_resource_rejects_missing_invalid_and_non_date_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'version.toml'
            for value in ('20261026', '20240229'):
                path.write_text(f'version = "V1"\nbuild_date = "{value}"\n', encoding='utf-8')
                self.assertEqual(load_build_date(path), value)
            for content in ('version = "V1"\n', 'build_date = 20261026',
                            'build_date = "20260229"', 'build_date = "20261301"',
                            'build_date = "2026102"', 'build_date = " 20261026"'):
                with self.subTest(content=content):
                    path.write_text(content, encoding='utf-8')
                    with self.assertRaises(ValueError):
                        load_build_date(path)
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                load_build_date(path)

    def test_generated_build_date_is_stable_and_invalid_input_preserves_resource(self):
        spec = importlib.util.spec_from_file_location('version_preparation', _REPOSITORY / 'setup.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'config').mkdir()
            source = root / 'config/version.toml'
            source.write_text('version = "V1.2"\n[extra]\nname = "fixture"\n', encoding='utf-8')
            original = source.read_bytes()
            module.prepare_version(root, '20261026')
            resource = root / 'src/ego_checker/resources/version.toml'
            self.assertEqual(load_version(resource), 'V1.2')
            self.assertEqual(load_build_date(resource), '20261026')
            before = resource.read_bytes()
            for value in ('20260229', '2026-10-26', 20261026):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    module.prepare_version(root, value)
                self.assertEqual(resource.read_bytes(), before)
            self.assertEqual(source.read_bytes(), original)
            source.write_text('version = "V1.2"\nbuild_date = "20261025"\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'build_date'):
                module.prepare_version(root, '20261026')
            self.assertEqual(resource.read_bytes(), before)

    def test_build_date_uses_beijing_calendar_at_the_utc_day_boundary(self):
        spec = importlib.util.spec_from_file_location('version_clock', _REPOSITORY / 'setup.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2026, 10, 25, 16, 30, tzinfo=timezone.utc)
                return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'config').mkdir()
            (root / 'config/version.toml').write_text('version = "V1"\n', encoding='utf-8')
            with patch.object(module, 'datetime', FixedClock):
                module.prepare_version(root)
            self.assertEqual(load_build_date(root / 'src/ego_checker/resources/version.toml'), '20261026')

    def test_version_file_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "version.toml"
            for content in ('version = "V8"\n', 'version = " V8 "\n'):
                path.write_text(content)
                self.assertEqual(load_version(path), "V8")
            for content in ('version = ""\n', 'version = 6\n', 'name = "app"\n'):
                with self.subTest(content=content):
                    path.write_text(content)
                    with self.assertRaises(ValueError):
                        load_version(path)

    def test_report_uses_the_loaded_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.html"
            with patch.object(fsync_report, "APP_VERSION", "V7.1"):
                fsync_report.generate_html([], path, Path(directory))
            report = path.read_text(encoding="utf-8")
            self.assertIn("<title>Ego同步帧测试报告 V7.1</title>", report)
            self.assertIn("Ego同步帧测试报告 V7.1</h1>", report)


if __name__ == "__main__":
    unittest.main()
