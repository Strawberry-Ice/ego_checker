"""Host transport and artifact validation; Windows guests skip these host-only checks."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import hashlib
import http.server
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import zipfile

if sys.platform != 'linux':
    raise unittest.SkipTest('Ubuntu VM host tests')
import tools.windows.host as vm
from ego_checker.runtime.version import APP_VERSION

EXE_NAME = 'EGOChecker.exe'


class VmBuildTests(unittest.TestCase):
    def test_answer_file_is_valid_and_installs_only_virtual_disk_zero(self):
        document = ET.fromstring(vm.make_answer({'admin_password': 'Temporary123!'}))
        ns = {'u': 'urn:schemas-microsoft-com:unattend'}
        self.assertEqual(document.find('.//u:DiskID', ns).text, '0')
        command = document.find('.//u:CommandLine', ns).text
        self.assertIn('FSYNCSEED', command)
        self.assertIn('vm_bootstrap.ps1', command)

    def test_result_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'result.zip'
            with zipfile.ZipFile(archive, 'w') as zipped:
                zipped.writestr('../escape', 'bad')
            with self.assertRaisesRegex(RuntimeError, 'Unexpected files'):
                vm.unpack_result(archive, Path(tmp) / 'output')
            self.assertFalse((Path(tmp) / 'escape').exists())

    def make_result(self, path, exit_code=0, corrupt=False, timing=None):
        exe = b'MZ' + b'test fixture, not a real application'
        from tools.build.identity import capture
        manifest = {'sha256': hashlib.sha256(exe).hexdigest(), 'release': capture(_REPOSITORY, 'EGOChecker')}
        if corrupt:
            manifest['sha256'] = '0' * 64
        with zipfile.ZipFile(path, 'w') as zipped:
            zipped.writestr('result.json', json.dumps({'exit_code': exit_code}))
            zipped.writestr('build.log', 'build fixture log')
            if timing is not None:
                zipped.writestr('build-timings.json', json.dumps(timing))
            if exit_code == 0:
                zipped.writestr(EXE_NAME, exe)
                zipped.writestr('build-manifest.json', json.dumps(manifest))

    def test_failed_build_never_reports_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'result.zip'
            self.make_result(archive, exit_code=1)
            with self.assertRaisesRegex(RuntimeError, 'Windows build failed'):
                vm.unpack_result(archive, Path(tmp) / 'output')

    def test_artifact_checksum_is_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'result.zip'
            self.make_result(archive, corrupt=True)
            with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
                vm.unpack_result(archive, Path(tmp) / 'output')

    def test_valid_artifact_is_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'result.zip'
            self.make_result(archive)
            self.assertTrue(vm.unpack_result(archive, Path(tmp) / 'output').is_file())

    def test_publish_uses_fixed_windows_directory_and_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'result.zip'
            self.make_result(archive)
            executable = vm.publish_result(archive, root / 'staging', root / 'install')
            self.assertEqual(executable.parent, root/'install')
            self.assertTrue(executable.name.startswith(f'EGOChecker_{APP_VERSION}_'))
            self.assertTrue(executable.name.endswith('_win_x64.zip'))
            self.assertTrue(executable.is_file())
            self.assertTrue((root / 'staging/build-manifest.json').is_file())
            self.assertFalse((root/'install/EGOChecker').exists())
            self.assertFalse((root / 'install' / EXE_NAME).exists())
            with zipfile.ZipFile(executable) as packaged:
                self.assertIn('EGOChecker/EGOChecker.exe', packaged.namelist())
                self.assertEqual({Path(p.filename).name for p in packaged.infolist() if not p.is_dir()},
                                 {EXE_NAME, '使用说明.md', '功能说明.md', '变更说明.md'})
                for relative, name in (('guides/使用说明.md', '使用说明.md'),
                                       ('功能说明.md', '功能说明.md'), ('变更记录.md', '变更说明.md')):
                    document = vm.ROOT / 'docs' / relative
                    self.assertTrue(document.is_file())
                    self.assertEqual(packaged.read('EGOChecker/' + name), document.read_bytes())

    def test_failed_publish_preserves_previous_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = root / 'install' / 'EGOChecker' / EXE_NAME
            previous.parent.mkdir(parents=True)
            previous.write_bytes(b'previous validated executable')
            archive = root / 'result.zip'
            self.make_result(archive, corrupt=True)
            with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
                vm.publish_result(archive, root / 'staging', root / 'install')
            self.assertEqual(previous.read_bytes(), b'previous validated executable')

    def completed_host_build(self, root, *, foreign=False, missing=False, cleanup_error=None):
        real_job = vm.BuildJob
        (root / 'main.py').touch()
        (root / 'config').mkdir()
        (root / 'config/version.toml').write_bytes((_REPOSITORY / 'config/version.toml').read_bytes())
        for relative in ('guides/使用说明.md', '功能说明.md', '变更记录.md'):
            document = root / 'docs' / relative
            document.parent.mkdir(parents=True, exist_ok=True)
            document.write_bytes((_REPOSITORY / 'docs' / relative).read_bytes())

        def completed_job(archive, token):
            job = real_job(archive, token)
            timing = dict(run_id='old-job' if foreign else job.id, platform='windows',
                          exit_code=0, total_seconds=2.5, test_seconds=.7,
                          test_modules=dict(jobs=1, wall_seconds=.5))
            self.make_result(job.result, timing=None if missing else timing)
            job.done.set()
            job.released.set()
            return job

        with patch.object(vm, 'ROOT', root), patch('tools.build.identity.verify'), patch('tools.build.identity.capture', return_value=__import__('tools.build.identity', fromlist=['capture']).capture(_REPOSITORY, 'EGOChecker')), patch.object(vm, 'STATE', root / 'state'), \
             patch.object(vm, 'load_config', return_value={'port': 0, 'token': 'test', 'installed': True}), \
             patch.object(vm, 'source_archive', side_effect=lambda target, job, identity: Path(target).write_bytes(b'source fixture')), patch.object(vm, 'start_vm') as startup, \
             patch.object(vm, 'BuildJob', side_effect=completed_job), \
             patch('tools.windows.maintenance.shutdown_vm', side_effect=cleanup_error):
            try:
                vm.build(type('Options', (), {'timeout': 10})())
            finally:
                # The actual VM startup is replaced, never boots a guest.
                self.assertLessEqual(startup.call_count, 1)

    def test_cleanup_failure_does_not_mark_the_run_as_safe_to_prune(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, 'injected maintenance failure'):
                self.completed_host_build(root, cleanup_error=RuntimeError('injected maintenance failure'))
            self.assertEqual(list((root / 'state/runs').rglob('verified.json')), [])
            self.assertTrue(any((root / 'state/runs').glob('*/source.zip')))
            self.assertTrue(any((root / 'state/runs').glob('*/result.zip')))

    def test_host_roundtrip_publishes_current_guest_test_timing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.completed_host_build(root)
            report = json.loads((root / 'build/windows/build-timings.json').read_text())
            self.assertEqual(report['exit_code'], 0)
            self.assertEqual(report['test_seconds'], .7)
            self.assertEqual(report['native_build']['total_seconds'], 2.5)
            self.assertEqual(report['test_modules']['jobs'], 1)
            self.assertTrue(any((root / 'state/runs').glob('*/output/build-timings.json')))
            self.assertFalse((root / 'install' / 'EGOChecker' /
                              'build-timings.json').exists())

    def test_host_rejects_missing_or_foreign_timing_before_publication(self):
        for options in ({'foreign': True}, {'missing': True}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                with self.assertRaises(RuntimeError):
                    self.completed_host_build(root, **options)
                self.assertFalse((root / 'install').exists())
                report = json.loads((root / 'build/windows/build-timings.json').read_text())
                self.assertEqual(report['exit_code'], 1)

    def test_local_protocol_requires_token_and_claims_job_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.zip'
            source.write_bytes(b'source fixture')
            job = vm.BuildJob(source, 'test-token')
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), vm.handler_for(job))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            try:
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(base + '/job')
                self.assertEqual(rejected.exception.code, 403)
                headers = {'X-Fsync-Token': 'test-token'}
                first = json.load(urlopen(Request(base + '/job', headers=headers)))
                second = json.load(urlopen(Request(base + '/job', headers=headers)))
                self.assertEqual(first['id'], job.id)
                self.assertEqual(second, {})
                delivered = urlopen(Request(base + '/source/' + job.id, headers=headers)).read()
                self.assertEqual(delivered, source.read_bytes())
                for invalid in (b'{"message":"\xff"}', b'not JSON', b'[]'):
                    with self.assertRaises(HTTPError) as malformed:
                        urlopen(Request(base + '/status/' + job.id, headers=headers, data=invalid))
                    self.assertEqual(malformed.exception.code, 400)
                message = {'message': '构建中', 'os': 'Windows'}
                urlopen(Request(base + '/status/' + job.id, headers=headers,
                                data=json.dumps(message, ensure_ascii=False).encode('utf-8'))).close()
                self.assertEqual(job.messages, ['构建中 [Windows]'])
                for invalid_length in ('invalid', '', '-1', '65536'):
                    with self.assertRaises(HTTPError) as malformed:
                        urlopen(Request(base + '/released/' + job.id,
                                        headers=dict(headers, **{'Content-Length': invalid_length}), data=b''))
                    self.assertEqual(malformed.exception.code, 400)
                    self.assertFalse(job.released.is_set())
                for invalid in (b'not JSON', b'[]', b'{}', b'{"error":123}', b'{"error":"\xff"}'):
                    with self.assertRaises(HTTPError) as malformed:
                        urlopen(Request(base + '/released/' + job.id, headers=headers, data=invalid))
                    self.assertEqual(malformed.exception.code, 400)
                    self.assertFalse(job.released.is_set())
                urlopen(Request(base + '/released/' + job.id, headers=headers,
                                data=b'{"error":"cleanup failed"}')).close()
                self.assertTrue(job.released.wait(1))
                self.assertEqual(job.release_error, 'cleanup failed')
                job.released.clear()
                with self.assertRaises(HTTPError):
                    urlopen(Request(base + '/released/' + job.id, headers=headers, data=b'{}'))
                self.assertFalse(job.released.is_set())
                self.assertEqual(job.release_error, 'cleanup failed')
                urlopen(Request(base + '/released/' + job.id, headers=headers, data=b'{"error":null}')).close()
                self.assertTrue(job.released.wait(1))
                self.assertIsNone(job.release_error)
                urlopen(Request(base + '/result/' + job.id, headers=headers, data=b'result fixture')).close()
                self.assertTrue(job.done.wait(1))
                self.assertEqual(job.result.read_bytes(), b'result fixture')
            finally:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
