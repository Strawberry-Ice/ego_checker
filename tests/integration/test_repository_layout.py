"""Exercise relocated entrypoints, resources and developer tools without building products."""
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ego_checker.runtime.version import load_version


def execute(arguments, cwd, source):
    return subprocess.run([sys.executable, '-B', *arguments], cwd=cwd,
                          env=dict(os.environ, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE='1',
                                   QT_QPA_PLATFORM='offscreen'),
                          text=True, encoding='utf-8', capture_output=True, timeout=15)


class RepositoryLayoutTests(unittest.TestCase):
    def test_absolute_source_entry_and_invalid_input_from_another_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / '中文源码 with spaces'
            root.mkdir()
            shutil.copy2(ROOT / 'main.py', root / 'main.py')
            (root / 'config').mkdir()
            shutil.copy2(ROOT / 'config/version.toml', root / 'config/version.toml')
            shutil.copytree(ROOT / 'src', root / 'src', ignore=shutil.ignore_patterns('__pycache__'))
            result = execute([str(root / 'main.py'), '--cli', '--help'], Path(temporary), '')
            self.assertEqual(result.returncode, 0, result.stderr)
            result = execute([str(root / 'main.py'), '--cli', str(root / 'missing')], Path(temporary), '')
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('数据路径不存在', result.stdout)
            result = execute(['-m', 'ego_checker', '--cli', '--help'], Path(temporary), root / 'src')
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_non_gui_imports_have_no_process_or_gui_side_effects(self):
        code = "import sys\nfrom unittest.mock import patch\nwith patch('subprocess.run', side_effect=AssertionError('unexpected child process')):\n    import ego_checker\n    import ego_checker.app.workflow\n    import tools.build.metrics\nassert not any(name.startswith('PySide6') for name in sys.modules)\nassert not any(name.startswith('fsync_') for name in sys.modules)\n"
        result = execute(['-c', code], ROOT, os.pathsep.join([str(ROOT / 'src'), str(ROOT)]))
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Ubuntu VM host only')
    def test_vm_import_and_help_do_not_resolve_or_modify_shared_environment(self):
        code = 'import tools.windows.host as host; assert host.STATE is None'
        result = execute(['-c', code], ROOT, os.pathsep.join([str(ROOT / 'src'), str(ROOT)]))
        self.assertEqual(result.returncode, 0, result.stderr)
        with patch.dict(os.environ, WINDOWS_BUILD_VM_DIR='invalid-relative-path'):
            result = execute([str(ROOT / 'tools/windows/host.py'), '--help'], ROOT.parent, '')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_version_preparation_and_installed_resources_are_independent_of_checkout(self):
        spec = importlib.util.spec_from_file_location('ego_version_setup', ROOT / 'setup.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'config').mkdir()
            (root / 'config/version.toml').write_text('# packaging fixture\nversion = "V7.2.3"\n', encoding='utf-8', newline='\n')
            self.assertEqual(module.prepare_version(root, '20261026'), 'V7.2.3')
            derived = root / 'src/ego_checker/resources/version.toml'
            self.assertEqual(derived.read_bytes(), b'build_date = "20261026"\n' +
                             (root / 'config/version.toml').read_bytes())
            installed = root / 'site-packages'
            shutil.copytree(ROOT / 'src/ego_checker', installed / 'ego_checker',
                            ignore=shutil.ignore_patterns('__pycache__'))
            target = installed / 'ego_checker/resources/version.toml'
            shutil.copy2(derived, target)
            result = execute(['-c', 'from ego_checker.runtime.version import APP_VERSION, BUILD_DATE; '
                              'from ego_checker.runtime.paths import resource_path; '
                              'assert resource_path("app_icon.png").is_file(); print(APP_VERSION, BUILD_DATE)'],
                             root, installed)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'V7.2.3 20261026')
            target.unlink()
            result = execute(['-c', 'import ego_checker.runtime.version'], root, installed)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FileNotFoundError', result.stderr)
            before = derived.read_bytes()
            (root / 'config/version.toml').write_text('version = 42\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                module.prepare_version(root)
            self.assertEqual(derived.read_bytes(), before)

    def test_frozen_resource_and_ffmpeg_directory_contract(self):
        import ego_checker.runtime.paths as paths
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, '_MEIPASS', temporary, create=True):
                self.assertEqual(paths.application_directory(), Path(temporary))
        self.assertEqual(paths.resource_path('app_icon.png'), ROOT / 'src/ego_checker/resources/app_icon.png')
        with self.assertRaises(FileNotFoundError):
            paths.resource_path('missing.png')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux desktop entry command')
    def test_source_desktop_script_survives_checkout_directory_move(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'source checkout'
            root.mkdir()
            script = root / 'tools/desktop/launcher.py'
            script.parent.mkdir(parents=True)
            shutil.copy2(ROOT / 'tools/desktop/launcher.py', script)
            icon = root / 'src/ego_checker/resources/app_icon.png'
            icon.parent.mkdir(parents=True)
            shutil.copy2(ROOT / 'src/ego_checker/resources/app_icon.png', icon)
            (root / 'main.py').write_text('pass\n')
            program = root / '.venv/bin/python'
            program.parent.mkdir(parents=True)
            program.write_text('#!/bin/sh\nexit 5\n')
            program.chmod(0o755)
            destination = Path(temporary) / 'desktop'
            for directory in (root, root.with_name('moved source checkout')):
                if directory != root:
                    root.rename(directory)
                result = execute([str(directory / 'tools/desktop/launcher.py'), '--source',
                                  '--output', str(destination)],
                                 Path(temporary), '')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Terminal=false', destination.read_text(encoding='utf-8'))
                self.assertIn(str(directory), destination.read_text(encoding='utf-8'))

    def test_spec_paths_and_gui_subsystem_without_invoking_pyinstaller(self):
        records = {}
        def analysis(*args, **kwargs):
            records.update(kwargs)
            return type('AnalysisResult', (), dict(pure=[], scripts=[], binaries=[], datas=[]))()
        def executable(*args, **kwargs):
            records['executable'] = kwargs
        spec = ROOT / 'tools/build/ego_checker.spec'
        bundled = ('lib/EgoLowBle.dll', 'lib/msvcp140.dll', 'lib/vcruntime140.dll',
                   'lib/vcruntime140_1.dll')
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary).resolve()
            for relative in ('setup.py', 'main.py', 'config/version.toml',
                             'src/ego_checker/resources/app_icon.png', 'src/ego_checker/resources/app_icon.ico',
                             *bundled):
                destination = fixture / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination)
            spec_directory = fixture / 'tools/build'
            spec_directory.mkdir(parents=True)
            exec(compile(spec.read_text(encoding='utf-8'), str(spec), 'exec'),
                 dict(SPECPATH=str(spec_directory), Analysis=analysis, PYZ=lambda *args: None, EXE=executable))
            self.assertEqual(records['pathex'], [str(fixture / 'src')])
            self.assertFalse(records['executable']['console'])
            self.assertEqual(records['executable']['name'], 'EGOChecker')
            for source, target in records['datas']:
                self.assertTrue(Path(source).is_file(), source)
                if Path(source).name in {'version.toml', 'app_icon.png'}:
                    self.assertEqual(target, 'ego_checker/resources')
            destinations = {Path(source).name: target for source, target in records['datas']}
            for relative in bundled:
                self.assertEqual(destinations[Path(relative).name], 'lib')
            from ego_checker.runtime.version import load_build_date
            self.assertRegex(load_build_date(fixture / 'src/ego_checker/resources/version.toml'), r'^[0-9]{8}$')

    def test_spec_rejects_missing_bundled_library_without_packaging(self):
        """缺 DLL 时 spec 直接失败，不能产出不能配网的交付包。"""
        spec = ROOT / 'tools/build/ego_checker.spec'
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary).resolve()
            for relative in ('setup.py', 'main.py', 'config/version.toml',
                             'src/ego_checker/resources/app_icon.png',
                             'src/ego_checker/resources/app_icon.ico'):
                destination = fixture / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination)
            (fixture / 'lib').mkdir()
            for name in ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'):
                shutil.copy2(ROOT / 'lib' / name, fixture / 'lib' / name)
            spec_directory = fixture / 'tools/build'
            spec_directory.mkdir(parents=True)
            with self.assertRaises(SystemExit) as raised:
                exec(compile(spec.read_text(encoding='utf-8'), str(spec), 'exec'),
                     dict(SPECPATH=str(spec_directory), Analysis=lambda *args, **kwargs: None,
                          PYZ=lambda *args: None, EXE=lambda *args, **kwargs: None))
            self.assertIn('EgoLowBle.dll', str(raised.exception))

    def test_windows_packaging_entries_bundle_ble_libraries(self):
        """两个 Windows 打包入口都要携带 BLE/VC++ 库，构建源清单也要传输它们。"""
        libraries = ('EgoLowBle.dll', 'msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')
        for name in libraries:
            self.assertTrue((ROOT / 'lib' / name).is_file(), name)
        spec = (ROOT / 'tools/build/ego_checker.spec').read_text(encoding='utf-8')
        script = (ROOT / 'tools/build/windows.ps1').read_text(encoding='utf-8')
        host = (ROOT / 'tools/windows/host.py').read_text(encoding='utf-8')
        for name in libraries:
            self.assertIn(name, spec)
            self.assertIn(name, script)
            self.assertIn(f'lib/{name}', host)
        self.assertIn('--ble-dll-check', script)


if __name__ == '__main__':
    unittest.main()
