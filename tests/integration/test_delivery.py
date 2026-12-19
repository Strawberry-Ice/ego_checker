"""Real output cleanup, archive content and failed-publication rollback."""
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
import hashlib
import os
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from tools.build import delivery


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        import functools
        self.identity = dict(tool='EGOChecker', version='0.1.2', timestamp='202610311200', git_hash='a'*40)
        original = delivery.publish_directory
        wrapper = patch.object(delivery, 'publish_directory', functools.partial(original, expand=True, identity=self.identity))
        wrapper.start()
        self.addCleanup(wrapper.stop)

    def archive(self, directory, platform):
        return directory/delivery.archive_name(self.identity, 'win_x64' if platform == 'windows' else 'linux_x86_64')

    @unittest.skipIf(os.name == 'nt', 'POSIX process/window fixture')
    def test_onefile_launcher_and_gui_close_only_verified_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root/'install/EGOChecker'
            destination.mkdir(parents=True)
            (destination/'EGOChecker').write_bytes(b'program')
            processes = [root/'proc/101', root/'proc/102']
            for proc in processes:
                proc.mkdir(parents=True)
                (proc/'exe').symlink_to(destination/'EGOChecker')
                (proc/'stat').write_text(proc.name+' (EGOChecker) S '+'0 '*18+'123')
            original = Path.iterdir
            def iterdir(path):
                return iter(processes) if str(path) == '/proc' else original(path)
            def close(command, **options):
                self.assertEqual(command, ['wmctrl', '-ic', '0x1'])
                for proc in processes:
                    (proc/'stat').unlink()
                    (proc/'exe').unlink()
            with patch.object(Path, 'iterdir', iterdir), \
                 patch('subprocess.check_output', return_value='0x1 0 102 host EGOChecker\n'), \
                 patch('subprocess.run', side_effect=close) as closed:
                delivery.close_running_directory(destination)
            closed.assert_called_once()

    def test_auxiliary_files_are_preserved_in_staging_and_excluded_from_both_deliveries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_documents(root / 'docs')
            for platform, suffix in delivery.ARCHIVE_SUFFIXES.items():
                source = root / platform
                source.mkdir()
                executable = 'EGOChecker.exe' if platform == 'windows' else 'EGOChecker'
                (source / executable).write_bytes(b'program')
                # 打包冒烟会在程序旁生成运行日志目录，交付必须排除。
                (source / 'log').mkdir()
                (source / 'log' / 'analysis.log').write_bytes(b'runtime log')
                for name in delivery.AUXILIARY_FILES:
                    if name not in ('log', 'data'):
                        (source / name).write_bytes(('original ' + name).encode('utf-8'))
                output = delivery.publish_directory(source, root / 'install', platform,
                                                    documents_root=root / 'docs')
                self.assertEqual({p.name for p in output.iterdir()},
                                 {executable, '使用说明.md', '功能说明.md', '变更说明.md'})
                self.assertTrue((source / 'log' / 'analysis.log').is_file())
                for name in delivery.AUXILIARY_FILES:
                    if name not in ('log', 'data'):
                        self.assertEqual((source / name).read_bytes(), ('original ' + name).encode('utf-8'))
                archive = self.archive(output.parent, platform)
                if platform == 'linux':
                    with tarfile.open(archive) as packed:
                        names = {Path(p.name).name for p in packed.getmembers() if p.isfile()}
                else:
                    with zipfile.ZipFile(archive) as packed:
                        self.assertIsNone(packed.testzip())
                        names = {Path(p.filename).name for p in packed.infolist() if not p.is_dir()}
                self.assertEqual(names, {executable, '使用说明.md', '功能说明.md', '变更说明.md'})

    def make_documents(self, root):
        documents = {}
        for relative in delivery.DOCUMENT_PATHS:
            document = root / relative
            document.parent.mkdir(parents=True, exist_ok=True)
            name = delivery.DOCUMENT_PATHS[relative]
            documents[name] = ('# 中文说明：' + relative + '\n').encode('utf-8')
            document.write_bytes(documents[name])
        return documents

    def test_runtime_data_directory_is_excluded_from_delivery(self):
        """打包冒烟生成的 data/（锁、导出设置）不能进入交付目录和压缩包。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_documents(root / 'docs')
            source = root / 'source'
            source.mkdir()
            (source / 'EGOChecker.exe').write_bytes(b'program')
            data = source / 'data'
            data.mkdir()
            (data / 'analysis_schedule.lock').write_bytes(b'lock')
            (data / 'export_settings.json').write_bytes(b'{}')
            output = delivery.publish_directory(
                source, root / 'install', 'windows',
                documents_root=root / 'docs')
            self.assertEqual({p.name for p in output.iterdir()},
                             {'EGOChecker.exe', '使用说明.md',
                              '功能说明.md', '变更说明.md'})
            self.assertTrue((data / 'analysis_schedule.lock').is_file())
            archive = self.archive(output.parent, 'windows')
            with zipfile.ZipFile(archive) as packed:
                names = {p.filename for p in packed.infolist() if not p.is_dir()}
            self.assertEqual(names, {
                'EGOChecker/EGOChecker.exe',
                'EGOChecker/使用说明.md',
                'EGOChecker/功能说明.md',
                'EGOChecker/变更说明.md',
            })

    def test_documents_match_source_in_both_directories_and_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '含空格 中文路径'
            source = root / 'source'
            source.mkdir(parents=True)
            (source / 'EGOChecker').write_bytes(b'program')
            # Publication must replace stale staged documentation with current source.
            (source / '使用说明.md').write_bytes(b'stale')
            (source / '变更说明.md').write_bytes(b'stale standalone release notes')
            expected = self.make_documents(root / 'docs')
            for platform, suffix in delivery.ARCHIVE_SUFFIXES.items():
                output = delivery.publish_directory(source, root / 'install', platform,
                                                    documents_root=root / 'docs')
                archive = self.archive(output.parent, platform)
                for name, content in expected.items():
                    self.assertEqual((output / name).read_bytes(), content)
                    if platform == 'linux':
                        with tarfile.open(archive) as packed:
                            self.assertEqual(packed.extractfile('EGOChecker/' + name).read(), content)
                    else:
                        with zipfile.ZipFile(archive) as packed:
                            self.assertEqual(packed.read('EGOChecker/' + name), content)
            self.assertEqual((source / '使用说明.md').read_bytes(), b'stale')
            self.assertEqual((source / '变更说明.md').read_bytes(), b'stale standalone release notes')

    def test_missing_or_unreadable_documents_preserve_previous_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            source.mkdir()
            (source / 'EGOChecker').write_bytes(b'previous')
            for platform, suffix in delivery.ARCHIVE_SUFFIXES.items():
                (source / 'EGOChecker').write_bytes(b'previous')
                output = delivery.publish_directory(source, root / 'install', platform)
                archive = self.archive(output.parent, platform)
                previous_archive = archive.read_bytes()
                (source / 'EGOChecker').write_bytes(b'new')
                for relative in delivery.DOCUMENT_PATHS:
                    self.make_documents(root / 'docs')
                    (root / 'docs' / relative).unlink()
                    with self.assertRaises(FileNotFoundError):
                        delivery.publish_directory(source, output.parent, platform,
                                                   documents_root=root / 'docs')
                self.make_documents(root / 'docs')
                copyfile = delivery.shutil.copyfile

                def fail_document_copy(src, dst, *args, **kwargs):
                    if Path(src).name == '功能说明.md':
                        raise PermissionError('document read denied')
                    return copyfile(src, dst, *args, **kwargs)

                with patch.object(delivery.shutil, 'copyfile', side_effect=fail_document_copy):
                    with self.assertRaisesRegex(PermissionError, 'document read denied'):
                        delivery.publish_directory(source, output.parent, platform,
                                                   documents_root=root / 'docs')
                self.assertEqual((output / 'EGOChecker').read_bytes(), b'previous')
                self.assertEqual({p.name for p in output.iterdir()}, {'EGOChecker'})
                self.assertEqual(archive.read_bytes(), previous_archive)
                self.assertEqual({p.name for p in output.parent.iterdir()},
                                 {'EGOChecker', archive.name} | ({self.archive(output.parent, 'linux').name} if platform == 'windows' else set()))

    def test_cleanup_preserves_installed_user_data_outside_delivery(self):
        """清空 install 前，安装版 data/ 要暂存到 .cache，不能随构建删除。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'main.py').touch()
            (root / 'config').mkdir()
            (root / 'config/version.toml').write_text('version = "0.1.2"\n')
            data = root / 'install/EGOChecker/data'
            data.mkdir(parents=True)
            (data / 'analysis_schedule.lock').write_text('lock')
            (data / 'history').mkdir()
            (data / 'history/sessions.json').write_text('[]')
            delivery.clean_legacy_outputs(root / 'install')
            self.assertFalse((root / 'install').exists())
            preserved = root / '.cache/EGOChecker-user-data'
            self.assertTrue((preserved / 'analysis_schedule.lock').is_file())
            self.assertTrue((preserved / 'history/sessions.json').is_file())

    def test_cleanup_removes_history_once_per_dual_platform_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Windows TEMP may use an 8.3 alias. This normal-path fixture must
            # use the canonical path required by the cleanup safety contract.
            root = Path(tmp).resolve()
            (root/'main.py').touch()
            (root/'config').mkdir()
            (root/'config/version.toml').write_text('version = "0.1.2"\n')
            for folder in ('build/linux', 'build/windows', 'install/EGOChecker', 'output', '.venv'):
                (root/folder).mkdir(parents=True, exist_ok=True)
                (root/folder/'keep').write_bytes(b'original')
            (root/'install/old.tar.gz').touch()
            with patch.dict(os.environ, EGO_CHECKER_BUILD_SEQUENCE='this-build'):
                delivery.clean_legacy_outputs(root/'install')
                self.assertFalse((root/'install').exists())
                self.assertFalse((root/'build/linux').exists())
                # Linux 阶段已完成，Windows 入口不得重复清理。
                (root/'install').mkdir()
                (root/'install/linux.tar.gz').write_bytes(b'new-linux')
                (root/'build/linux').mkdir()
                (root/'build/linux/new').touch()
                delivery.clean_legacy_outputs(root/'install')
                self.assertEqual((root/'install/linux.tar.gz').read_bytes(), b'new-linux')
                self.assertTrue((root/'build/linux/new').is_file())
            with patch.dict(os.environ, EGO_CHECKER_BUILD_SEQUENCE='next-build'):
                delivery.clean_legacy_outputs(root/'install')
                self.assertFalse((root/'install').exists())
                self.assertFalse((root/'build/linux').exists())
            for folder in ('config/version.toml', 'output/keep', '.venv/keep'):
                self.assertTrue((root/folder).is_file())

    def test_cleanup_rejects_linked_root_and_does_not_follow_historical_links(self):
        if os.name == 'nt':
            self.skipTest('Symbolic links require extra Windows privileges')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'main.py').touch()
            (root/'config').mkdir()
            (root/'config/version.toml').write_text('version = "0.1.2"\n')
            outside = root / 'outside'
            outside.mkdir()
            marker = outside / 'keep'
            marker.write_bytes(b'preserve outside')
            (root / 'install').symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                delivery.clean_legacy_outputs(root / 'install')
            (root / 'install').unlink()
            (root / 'install/linux').mkdir(parents=True)
            (root / 'install/linux/old').symlink_to(outside, target_is_directory=True)
            delivery.clean_legacy_outputs(root / 'install')
            self.assertEqual(marker.read_bytes(), b'preserve outside')
            self.assertFalse((root / 'install').exists())

    def test_both_archives_have_one_fixed_top_directory_and_exact_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            source.mkdir()
            for platform, filename, suffix in [('linux', 'EGOChecker', '.tar.gz'),
                                                ('windows', 'EGOChecker.exe', '.zip')]:
                program = source / filename
                program.write_bytes(b'current program')
                program.chmod(0o755)
                output = delivery.publish_directory(source, root / 'install', platform)
                self.assertEqual(output.name, 'EGOChecker')
                archive = self.archive(output.parent, platform)
                if platform == 'linux':
                    with tarfile.open(archive) as packed:
                        self.assertEqual(packed.extractfile('EGOChecker/EGOChecker').read(), b'current program')
                        if os.name != 'nt':
                            self.assertTrue(packed.getmember('EGOChecker/EGOChecker').mode & 0o111)
                        self.assertTrue(all(p.name.split('/')[0] == 'EGOChecker' for p in packed.getmembers()))
                else:
                    with zipfile.ZipFile(archive) as packed:
                        self.assertEqual(packed.read('EGOChecker/EGOChecker.exe'), b'current program')
                        self.assertIsNone(packed.testzip())
                (output / 'obsolete').write_bytes(b'old extra file')
                with self.assertRaisesRegex(ValueError, '非发布数据'):
                    delivery.publish_directory(source, output.parent, platform)
                self.assertEqual((output/'obsolete').read_bytes(), b'old extra file')
                (output/'obsolete').unlink()
                program.unlink()

    def test_archive_failure_restores_previous_pair_and_removes_partial_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            source.mkdir()
            (source / 'EGOChecker.exe').write_bytes(b'previous')
            output = delivery.publish_directory(source, root / 'install', 'windows')
            archive = self.archive(output.parent, 'windows')
            previous_zip = archive.read_bytes()
            (source / 'EGOChecker.exe').write_bytes(b'new')
            with patch.object(delivery.shutil, 'make_archive', side_effect=OSError('injected archive failure')):
                with self.assertRaisesRegex(OSError, 'archive failure'):
                    delivery.publish_directory(source, output.parent, 'windows')
            self.assertEqual((output / 'EGOChecker.exe').read_bytes(), b'previous')
            self.assertEqual(archive.read_bytes(), previous_zip)
            self.assertEqual({p.name for p in output.parent.iterdir()}, {'EGOChecker', archive.name})

    def test_rollback_failure_keeps_previous_validated_payload_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            source.mkdir()
            (source / 'EGOChecker.exe').write_bytes(b'previous')
            output = delivery.publish_directory(source, root / 'install', 'windows')
            (source / 'EGOChecker.exe').write_bytes(b'new')
            with patch.object(Path, 'replace', side_effect=OSError('archive replace failed')), \
                 patch.object(delivery, '_remove', side_effect=PermissionError('rollback blocked')):
                with self.assertRaisesRegex(PermissionError, 'rollback blocked'):
                    delivery.publish_directory(source, output.parent, 'windows')
            backup = next((root/'build/delivery_auxiliary').glob('publish-*/previous/EGOChecker.exe'))
            self.assertEqual(backup.read_bytes(), b'previous')

    def test_source_must_not_contain_the_publication_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                delivery.publish_directory(root, root / 'install', 'windows')


if __name__ == '__main__':
    unittest.main()
