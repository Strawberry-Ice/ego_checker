"""统一构建入口分流、参数传递及双平台失败传播回归。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest

if sys.platform != "linux":
    raise unittest.SkipTest("Linux 构建入口测试")

ROOT = Path(__file__).resolve().parents[2]


class BuildEntryTests(unittest.TestCase):
    def execute(self, args, linux_status=0, windows_status=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy2(ROOT / "build.sh", root / "build.sh")
            for name in ('main.py', 'tools/__init__.py', 'tools/build/__init__.py',
                         'tools/build/metrics.py', 'tools/build/delivery.py', 'tools/build/identity.py', 'config/version.toml', 'src/ego_checker/__init__.py',
                         'src/ego_checker/runtime/__init__.py', 'src/ego_checker/runtime/paths.py'):
                destination = root / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, destination)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'fixture'], check=True)
            for platform, filename in (("linux", "tools/build/linux.sh"),
                                       ("windows", "tools/windows/build.sh")):
                script = root / filename
                script.parent.mkdir(parents=True, exist_ok=True)
                timing_code = (
                    'import json,os; from pathlib import Path; '
                    f'Path("build/{platform}/build-timings.json").write_text(json.dumps('
                    f'{{"platform":"{platform}","run_id":os.environ.get("FSYNC_BUILD_RUN_ID"),'
                    '"total_seconds":2.5,"test_seconds":0.7,'
                    f'"exit_code":int(os.environ["BUILD_TEST_{platform.upper()}_STATUS"])}}))')
                script.write_text(
                    '#!/usr/bin/env bash\n'
                    'set -e\n'
                    f'printf "%s\\n" "{platform}:$*" >> "$BUILD_TEST_CALLS"\n'
                    'python3 -B tools/build/metrics.py clean-delivery\n'
                    'test ! -e install/history.tar.gz\n'
                    + ('if [ -n "${EGO_CHECKER_BUILD_SEQUENCE:-}" ]; then '
                       'test -f install/linux-fixture; fi\n' if platform == 'windows' else '')
                    + 'mkdir -p install\n'
                    f'touch install/{platform}-fixture\n'
                    f'mkdir -p build/{platform}\n'
                    f'python3 -c {shlex.quote(timing_code)}\n'
                    f'exit "${{BUILD_TEST_{platform.upper()}_STATUS}}"\n'
                )
                script.chmod(0o755)
            (root/'install').mkdir()
            (root/'install/history.tar.gz').write_bytes(b'old archive')
            (root/'build').mkdir()
            (root/'build/history').write_bytes(b'old cache')
            env = os.environ.copy()
            env.pop('EGO_CHECKER_BUILD_SEQUENCE', None)
            env["PYTHONPATH"] = os.pathsep.join([str(root / "src"), str(root)])
            calls = root / "calls.txt"
            env.update(BUILD_TEST_CALLS=str(calls),
                       BUILD_TEST_LINUX_STATUS=str(linux_status),
                       BUILD_TEST_WINDOWS_STATUS=str(windows_status))
            result = subprocess.run(["bash", str(root / "build.sh"), *args],
                                    cwd="/tmp", env=env, text=True,
                                    capture_output=True, timeout=10)
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_default_and_explicit_linux_only(self):
        for args in ([], ["linux"]):
            with self.subTest(args=args):
                result, calls = self.execute(args)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(calls, ["linux:"])

    def test_windows_only_forwards_arguments(self):
        result, calls = self.execute(["windows", "--timeout", "7200"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["windows:--timeout 7200"])

    def test_all_builds_both_and_forwards_windows_arguments(self):
        result, calls = self.execute(["all", "--timeout", "7200"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["linux:", "windows:--timeout 7200"])
        self.assertIn('[构建时长] linux: 总耗时=2.500 秒；测试耗时=0.700 秒', result.stdout)
        self.assertIn('[构建时长] windows: 总耗时=2.500 秒；测试耗时=0.700 秒', result.stdout)

    def test_all_attempts_both_and_reports_any_failure(self):
        for linux, windows in ((7, 0), (0, 9), (7, 9)):
            with self.subTest(linux=linux, windows=windows):
                result, calls = self.execute(["all"], linux, windows)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(calls, ["linux:", "windows:"])
                self.assertIn(f"Linux 退出码={linux}；Windows 退出码={windows}", result.stdout)

    def test_single_platform_preserves_failure_exit_status(self):
        for platform, expected in (("linux", 7), ("windows", 9)):
            with self.subTest(platform=platform):
                result, _ = self.execute([platform], 7, 9)
                self.assertEqual(result.returncode, expected)

    def test_invalid_target_or_linux_arguments_do_not_start_build(self):
        for args in (["unknown"], ["linux", "--timeout", "7200"]):
            with self.subTest(args=args):
                result, calls = self.execute(args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])

    def test_help_does_not_start_build(self):
        result, calls = self.execute(["--help"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
