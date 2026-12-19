"""产品身份冻结及虚拟机来源检查，不构建程序。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT/'src')]
from tools.build import identity


class IdentityTests(unittest.TestCase):
    def test_source_archive_has_real_digest_without_inventing_git_commit(self):
        with patch.dict(os.environ, {identity.ENVIRONMENT: ''}), \
                tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'config').mkdir()
            (root/'src/ego_checker').mkdir(parents=True)
            (root/'config/version.toml').write_text('version = "V0.1.4"\n')
            (root/'main.py').write_text('# actual source\n')
            frozen = identity.capture(root, 'EGOChecker')
            self.assertIsNone(frozen['git_hash'])
            self.assertEqual('source_snapshot', frozen['source_kind'])
            self.assertIn('_src'+frozen['source_sha256'][:8]+'_win_x64.zip',
                          identity.archive_name(frozen, 'win_x64'))
            identity.verify(root, frozen)
            (root/'main.py').write_text('# changed\n')
            with self.assertRaisesRegex(ValueError, '源码'):
                identity.verify(root, frozen)

    def test_native_snapshot_and_uncommitted_change(self):
        # 构建入口会注入 TOOLBOX_BUILD_IDENTITY；本用例验证原生捕获，需隔离环境身份。
        with patch.dict(os.environ, {identity.ENVIRONMENT: ''}),                 tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'config').mkdir()
            (root/'config/version.toml').write_text('version = "V0.1.2"\n')
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=fixture',
                '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'fixture'], check=True)
            frozen = identity.capture(root, 'EGOChecker')
            self.assertEqual(frozen['version'], '0.1.2')
            identity.verify(root, frozen)
            (root/'new.py').write_text('# changed source\n')
            with self.assertRaisesRegex(ValueError, '源码'):
                identity.verify(root, frozen)

    def test_guest_snapshot_rejects_tamper_and_wrong_tool(self):
        with patch.dict(os.environ, {identity.ENVIRONMENT: ''}),                 tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'config').mkdir()
            (root/'config/version.toml').write_text('version = "0.1.2"\n')
            code = root/'main.py'
            code.write_bytes(b'# source\n')
            frozen = dict(tool='EGOChecker', version='0.1.2', timestamp='202610311200',
                          git_hash='a'*40, started_at='2026-10-31T12:00:00+08:00')
            (root/'build-release.json').write_text(json.dumps(frozen))
            (root/'build-inputs.json').write_text(json.dumps({'main.py':hashlib.sha256(code.read_bytes()).hexdigest()}))
            self.assertEqual(identity.capture(root, 'EGOChecker'), frozen)
            identity.verify(root, frozen)
            code.write_bytes(b'# tampered\n')
            with self.assertRaisesRegex(ValueError, '输入发生变化'):
                identity.verify(root, frozen)
            with self.assertRaises(ValueError):
                identity.capture(root, 'WrongTool')


if __name__ == '__main__':
    unittest.main()
