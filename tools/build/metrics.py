"""Build timing and isolated, module-level test scheduling for both platforms."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from ego_checker.runtime.paths import repository_root
from tools.build.delivery import clean_legacy_outputs, publish_directory
from tools.build.identity import capture, verify
ROOT = repository_root()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def run_test_modules(root, python, jobs, report, timeout=600):
    """Separate processes avoid shared Qt state; wall time is not summed CPU time."""
    root = Path(root).resolve()
    modules = sorted((root / 'tests').rglob('test_*.py'))
    if not modules:
        raise RuntimeError('No test modules discovered; cannot verify the build')
    if jobs < 1:
        raise ValueError('Test parallelism must be positive')
    jobs = 1 if sys.platform == 'win32' else min(jobs, 16)
    started = time.perf_counter()
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONUTF8='1',
               PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1')
    env['PYTHONPATH'] = os.pathsep.join([str(root / 'src'), str(root)]) + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')

    def execute(module):
        begin = time.perf_counter()
        try:
            arguments = ['discover', '-s', str(module.parent), '-p', module.name, '-v']
            if (root / 'tests/__init__.py').is_file():
                # discovery handles module-level SkipTest and the explicit top
                # preserves full package identities and relative imports.
                arguments += ['-t', str(root)]
            process = subprocess.run([str(python), '-B', '-m', 'unittest', *arguments], cwd=root, env=env, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=timeout)
            output = process.stdout + process.stderr
            code = process.returncode
            count = re.search(r'(?m)^Ran (\d+) tests? in ', output)
            skipped = re.search(r'OK \(skipped=(\d+)\)', output)
            tests = int(count[1]) if count else 0
            skips = int(skipped[1]) if skipped else 0
            status = 'FAIL' if code else ('SKIP' if tests and skips == tests else 'PASS')
            if not tests:
                status, code = 'ERROR', code or 1
        except subprocess.TimeoutExpired:
            output, code, tests, skips, status = 'Test module timed out', 1, 0, 0, 'ERROR'
        except OSError as error:
            output, code, tests, skips, status = str(error), 1, 0, 0, 'ERROR'
        elapsed = time.perf_counter() - begin
        print(f'[测试完成] {module.relative_to(root / "tests").as_posix()}: {status}，{elapsed:.3f} 秒', flush=True)
        return dict(module=module.relative_to(root / 'tests').as_posix(), seconds=elapsed,
                    exit_code=code, tests=tests, skipped=skips, status=status, output=output)

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        results = list(executor.map(execute, modules))
    elapsed = time.perf_counter() - started
    for result in results:
        print(result['output'], end='' if result['output'].endswith('\n') else '\n', flush=True)
        print(f"[测试模块] {result['module']}: {result['status']}，{result['seconds']:.3f} 秒", flush=True)
    record = dict(run_id=os.environ.get('FSYNC_BUILD_RUN_ID'), jobs=jobs,
                  module_count=len(results), wall_seconds=elapsed,
                  module_seconds_sum=sum(item['seconds'] for item in results),
                  modules=[{key: value for key, value in item.items() if key != 'output'} for item in results])
    write_json(report, record)
    print(f'[测试汇总] 并行数={jobs}，模块={len(results)}，实际耗时={elapsed:.3f} 秒', flush=True)
    return 1 if any(item['exit_code'] for item in results) else 0


class BuildTiming:
    def __init__(self, platform, report):
        self.report = Path(report)
        self.start = time.perf_counter()
        self.data = dict(platform=platform,
                         run_id=os.environ.get('FSYNC_BUILD_RUN_ID') or uuid.uuid4().hex,
                         started_at=datetime.now().astimezone().isoformat(), stages=[])

    def command(self, name, category, command, **kwargs):
        start = time.perf_counter()
        status = 1
        try:
            process = subprocess.run(command, check=True, **kwargs)
            status = process.returncode
            return process
        except subprocess.CalledProcessError as error:
            status = error.returncode
            raise
        finally:
            self.data['stages'].append(dict(name=name, category=category,
                                           seconds=time.perf_counter() - start, exit_code=status))

    def finish(self, status):
        self.data.update(exit_code=status, total_seconds=time.perf_counter() - self.start,
                         ended_at=datetime.now().astimezone().isoformat())
        if self.data['platform'] == 'linux':
            tests = [item['seconds'] for item in self.data['stages'] if item['category'] == 'test']
            self.data['test_seconds'] = sum(tests) if tests else None
        write_json(self.report, self.data)
        print_summary(self.data)


def print_summary(data):
    tests = data.get('test_seconds')
    valid = isinstance(tests, (int, float)) and not isinstance(tests, bool) and math.isfinite(tests) and tests >= 0
    test_text = f'{tests:.3f} 秒' if valid else '未取得/未验证'
    print(f"[构建时长] {data['platform']}: 总耗时={data['total_seconds']:.3f} 秒"
          f"；测试耗时={test_text}；退出码={data['exit_code']}", flush=True)
    module_report = data.get('test_modules', {})
    if module_report:
        print(f"[测试模块时长] {data['platform']}: 并行数={module_report['jobs']}，"
              f"实际耗时={module_report['wall_seconds']:.3f} 秒", flush=True)


def validate_native_timing(data, job_id):
    if not isinstance(data, dict) or data.get('run_id') != job_id:
        raise RuntimeError('Windows timing report belongs to another build job')
    if type(data.get('exit_code')) is not int:
        raise RuntimeError('Invalid Windows timing exit code')
    for key in ('total_seconds', 'test_seconds'):
        value = data.get(key)
        if (value is None and key == 'test_seconds' and data.get('exit_code') != 0):
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise RuntimeError(f'Invalid Windows timing field: {key}')
    if data.get('test_seconds') is not None and data['test_seconds'] > data['total_seconds']:
        raise RuntimeError('Windows test time exceeds total build time')
    return data


def linux_build(jobs):
    import platform
    if platform.machine().lower() not in ('x86_64', 'amd64'):
        raise RuntimeError('Linux 电脑端构建目标必须为 x86_64')
    identity = capture(ROOT, 'EGOChecker')
    timing = BuildTiming('linux', ROOT / 'build/linux/build-timings.json')
    timing.data['release'] = identity
    code = 1
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / 'src'), str(ROOT)]), QT_QPA_PLATFORM='offscreen',
               PYTHONDONTWRITEBYTECODE='1', FSYNC_BUILD_RUN_ID=timing.data['run_id'])
    try:
        clean_legacy_outputs(ROOT / 'install')
        timing.command('dependencies', 'setup', ['bash', str(ROOT / 'scripts/setup.sh'), '--build'], cwd=ROOT)
        python = ROOT / '.venv/bin/python'
        skip_regressions = os.environ.get('EGO_CHECKER_SKIP_REGRESSIONS') == '1'
        timing.data['regressions'] = 'SKIP' if skip_regressions else 'RUN'
        if skip_regressions:
            print('本次构建跳过离线回归；仍保留基础冒烟和产物完整性检查，不代表回归通过。', flush=True)
        else:
            test_report = ROOT / 'build/linux/test-modules.json'
            # Do not let a failed subprocess reuse a previous module report.
            write_json(test_report, {})
            try:
                timing.command('test_modules', 'test', [str(python), '-B', str(ROOT / 'tools/build/metrics.py'),
                    'tests', '--jobs', str(jobs), '--report', str(test_report)], cwd=ROOT, env=env)
            finally:
                timing.data['test_modules'] = json.loads(test_report.read_text(encoding='utf-8'))
        timing.command('source_gui', 'test', [str(python), '-B', 'tests/smoke/smoke_gui.py'], cwd=ROOT, env=env)
        version = timing.command('component_version', 'setup', [str(python), '-B', '-c',
            'from ego_checker.runtime.version import package_directory_name; print(package_directory_name())'],
            cwd=ROOT, env=env, capture_output=True, text=True)
        output = ROOT / 'build/linux/package' / version.stdout.strip()
        if output.exists():
            shutil.rmtree(output)
        output.mkdir(parents=True, exist_ok=True)
        timing.command('build_metadata', 'setup', [str(python), '-B', 'setup.py', '--prepare-resources'],
                       cwd=ROOT, env=env)
        timing.command('pyinstaller', 'package', [str(python), '-m', 'PyInstaller',
            '--noconfirm', '--clean', '--onefile', '--name', 'EGOChecker',
            '--distpath', str(output), '--workpath', 'build/linux/work', '--specpath', 'build/linux',
            '--paths', str(ROOT / 'src'),
            '--add-data', f'{ROOT / "src/ego_checker/resources/version.toml"}:ego_checker/resources',
            '--add-data', f'{ROOT / "src/ego_checker/resources/app_icon.png"}:ego_checker/resources', '--exclude-module', 'pandas',
            '--hidden-import', 'mcap.reader', '--hidden-import', 'mcap.writer',
            '--hidden-import', 'lz4.frame', '--hidden-import', 'zstandard', 'main.py'], cwd=ROOT, env=env)
        verify(ROOT, identity)
        output = publish_directory(output, ROOT / 'install', 'linux',
                                   documents_root=ROOT / 'docs', identity=identity)
        print(f'构建完成。启动 GUI: "{output / "EGOChecker"}"', flush=True)
        code = 0
    except subprocess.CalledProcessError as error:
        code = error.returncode or 1
        print(f'[构建失败] {error}', file=sys.stderr, flush=True)
        if error.stdout:
            print(error.stdout, file=sys.stderr, flush=True)
        if error.stderr:
            print(error.stderr, file=sys.stderr, flush=True)
    finally:
        timing.finish(code)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    linux = commands.add_parser('linux')
    linux.add_argument('--jobs', type=int, default=16)
    tests = commands.add_parser('tests')
    tests.add_argument('--jobs', type=int, default=1)
    tests.add_argument('--report', type=Path, required=True)
    commands.add_parser('clean-delivery')
    delivery = commands.add_parser('publish-delivery')
    delivery.add_argument('platform', choices=['linux', 'windows'])
    delivery.add_argument('source', type=Path)
    summary = commands.add_parser('summary')
    summary.add_argument('reports', nargs='+', type=Path)
    args = parser.parse_args()
    if args.command == 'clean-delivery':
        clean_legacy_outputs(ROOT / 'install')
        return 0
    if args.command == 'publish-delivery':
        if not os.environ.get('TOOLBOX_BUILD_IDENTITY'):
            raise RuntimeError('发布必须携带构建入口冻结的身份，请使用本机构建入口')
        identity = capture(ROOT, 'EGOChecker')
        verify(ROOT, identity)
        print(publish_directory(args.source, ROOT / 'install', args.platform,
                                documents_root=ROOT / 'docs', identity=identity))
        return 0
    if args.command == 'linux':
        return linux_build(args.jobs)
    if args.command == 'tests':
        return run_test_modules(ROOT, sys.executable, args.jobs, args.report)
    for report in args.reports:
        try:
            data = json.loads(report.read_text(encoding='utf-8'))
            if data.get('run_id') != os.environ.get('FSYNC_BUILD_RUN_ID'):
                raise ValueError('not this build run')
            print_summary(data)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f'[构建时长] {report}: 未取得本轮时长（{error}）', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
