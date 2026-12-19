"""Validate actual VM source ZIP contents without downloads or a running guest."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from pathlib import Path
import sys
import tempfile
import shutil
import unittest
from unittest.mock import patch
import zipfile
import json
import hashlib
import subprocess
import os

if sys.platform != 'linux':
    raise unittest.SkipTest('Ubuntu VM host source/archive tests; native Windows does not import fcntl')

import tools.windows.host as vm


def copy_required(root, omit=()):
    for name in vm.REQUIRED_SOURCE_PATHS:
        if name not in omit:
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(vm.ROOT / name, destination)


class ResourcesTests(unittest.TestCase):
    def test_ignored_local_data_and_custom_vm_state_are_not_archived(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'fixture'], check=True)
            (root / '.gitignore').write_text('/local-recordings/\n')
            copy_required(root)
            for folder in ('local-recordings', 'private-vm'):
                (root / folder).mkdir()
                (root / folder / 'credentials.txt').write_text('private fixture')
            (root / 'test_new.py').write_text('# valid uncommitted source\n')
            archive = root / 'source.zip'
            with patch.object(vm, 'ROOT', root), patch.object(vm, 'STATE', root / 'private-vm'), \
                 patch.object(vm, 'ffmpeg_files', return_value=(b'MZfixture', b'license')):
                vm.source_archive(archive)
            with zipfile.ZipFile(archive) as source:
                self.assertIn('test_new.py', source.namelist())
                self.assertNotIn('local-recordings/credentials.txt', source.namelist())
                self.assertNotIn('private-vm/credentials.txt', source.namelist())

    def test_incomplete_result_cannot_reuse_old_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / 'out'
            output.mkdir()
            old = b'MZprevious executable'
            (output / 'EGOChecker.exe').write_bytes(old)
            archive = root / 'bad.zip'
            with zipfile.ZipFile(archive, 'w') as result:
                result.writestr('result.json', json.dumps({'exit_code': 0}))
                result.writestr('build.log', 'fixture')
                result.writestr('build-manifest.json', json.dumps({'sha256': hashlib.sha256(old).hexdigest()}))
            with self.assertRaises(RuntimeError):
                vm.unpack_result(archive, output)
            self.assertEqual((output / 'EGOChecker.exe').read_bytes(), old)

    def test_missing_icon_fails_before_download_or_job_submission(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copy_required(root, omit=('src/ego_checker/resources/app_icon.png',))
            with patch.object(vm, 'ROOT', root), patch.object(vm, 'ffmpeg_files') as download:
                with self.assertRaisesRegex(RuntimeError, 'app_icon.png'):
                    vm.source_archive(root / 'source.zip')
                download.assert_not_called()
            self.assertFalse((root / 'source.zip').exists())

    def test_required_symlink_is_not_silently_omitted_from_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copy_required(root, omit=('src/ego_checker/resources/app_icon.png',))
            (root / 'src/ego_checker/resources/app_icon.png').symlink_to(vm.ROOT / 'src/ego_checker/resources/app_icon.png')
            with patch.object(vm, 'ROOT', root), patch.object(vm, 'ffmpeg_files') as download:
                with self.assertRaisesRegex(RuntimeError, 'app_icon.png'):
                    vm.source_archive(root / 'source.zip')
                download.assert_not_called()

    def test_success_without_current_executable_is_rejected_in_fresh_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'bad.zip'
            with zipfile.ZipFile(archive, 'w') as result:
                result.writestr('result.json', json.dumps({'exit_code': 0}))
                result.writestr('build.log', 'fixture')
                result.writestr('build-manifest.json', '{"sha256":"absent"}')
            with self.assertRaisesRegex(RuntimeError, 'Missing successful'):
                vm.unpack_result(archive, root / 'out')
            self.assertEqual(list((root / 'out').iterdir()), [])

    def test_icons_helpers_and_exact_binary_license_cross_the_source_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / 'source.zip'
            with patch.object(vm, 'ffmpeg_files', return_value=(b'MZfixture', b'binary-license')):
                vm.source_archive(archive, 'fixture-job')
            with zipfile.ZipFile(archive) as source:
                names = source.namelist()
                self.assertTrue({vm.SOURCE_ARCHIVE_ALIASES.get(name, name) for name in vm.REQUIRED_SOURCE_PATHS}.issubset(names))
                self.assertFalse(any(Path(name).suffix == '.md' for name in names))
                for name in ('src/ego_checker/resources/app_icon.png', 'src/ego_checker/resources/app_icon.ico', 'src/ego_checker/resources/app_icon.svg',
                             'tools/windows/env_paths.py', 'tools/build/windows.ps1', 'tools/build/metrics.py'):
                    self.assertIn(name, names)
                self.assertEqual(len(names), len(set(names)))
                self.assertEqual(source.read('FFmpeg-LICENSE.txt'), b'binary-license')
                self.assertEqual(source.read('licenses/FFmpeg-LICENSE-source.txt'),
                                 (vm.ROOT / 'licenses/FFmpeg-LICENSE.txt').read_bytes())
                self.assertEqual(source.read('build-job-id.txt'), b'fixture-job')
                self.assertFalse(any('.git' in Path(name).parts for name in names))
                extracted = Path(temporary) / 'extracted'
                source.extractall(extracted)
            process = subprocess.run([sys.executable, '-B', str(extracted / 'main.py'), '--cli', '--help'],
                                     cwd=temporary, capture_output=True, text=True,
                                     env=dict(os.environ, PYTHONPATH=''), timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr)


    def test_installed_worker_payload_is_self_contained_and_missing_backend_fails_early(self):
        payloads = vm.installation_payloads()
        for data in payloads.values():
            self.assertNotIn(b'Join-Path $PSScriptRoot', data)
        self.assertIn(b'C:\\FsyncBuild', payloads['vm_worker.ps1'])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copy_required(root, omit=('tools/build/ego_checker.spec',))
            with patch.object(vm, 'ROOT', root), patch.object(vm, 'ffmpeg_files') as download:
                with self.assertRaisesRegex(RuntimeError, 'ego_checker.spec'):
                    vm.source_archive(root / 'source.zip')
                download.assert_not_called()
            self.assertFalse((root / 'source.zip').exists())

    def test_duplicate_executable_result_is_rejected_before_extraction(self):
        import warnings
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'bad.zip'
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', UserWarning)
                with zipfile.ZipFile(archive, 'w') as result:
                    result.writestr('EGOChecker.exe', b'first')
                    result.writestr('EGOChecker.exe', b'second')
            with self.assertRaisesRegex(RuntimeError, 'Duplicate'):
                vm.unpack_result(archive, root / 'out')
            self.assertFalse((root / 'out/EGOChecker.exe').exists())


if __name__ == '__main__':
    unittest.main()
