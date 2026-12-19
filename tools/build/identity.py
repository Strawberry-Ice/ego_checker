"""工具自身的发布身份；构建入口冻结，虚拟机沿用同一身份。"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess

ENVIRONMENT = 'TOOLBOX_BUILD_IDENTITY'


def capture(root, tool):
    root = Path(root)
    text = (root / 'config/version.toml').read_text(encoding='utf-8')
    match = re.fullmatch(r'\s*version\s*=\s*"([vV]?[0-9]+(?:\.[0-9]+){2})"\s*', text)
    if not match:
        raise ValueError('config/version.toml 必须定义一个三段数字产品版本')
    version = match[1].lstrip('vV')
    supplied = os.environ.get(ENVIRONMENT)
    snapshot = root / 'build-release.json'
    if supplied or snapshot.is_file():
        value = json.loads(supplied) if supplied else json.loads(snapshot.read_text(encoding='utf-8'))
        if value.get('tool') != tool or value.get('version') != version:
            raise ValueError('发布身份与工具或产品版本不一致')
        if not re.fullmatch('[0-9]{12}', value['timestamp']):
            raise ValueError('构建时间必须为 YYYYMMDDHHmm')
        datetime.strptime(value['timestamp'], '%Y%m%d%H%M')
        if value.get('source_kind') == 'source_snapshot':
            if value.get('git_hash') is not None:
                raise ValueError('源码快照身份不得伪造 Git 哈希')
            if not re.fullmatch('[0-9a-f]{64}', str(value.get('source_sha256') or '')):
                raise ValueError('源码快照摘要无效')
        elif not re.fullmatch('[0-9a-f]{40}', str(value.get('git_hash') or '')):
            raise ValueError('发布身份的 Git 哈希无效')
        return value
    try:
        actual = subprocess.check_output(
            ['git', '-C', str(root), 'rev-parse', '--show-toplevel'],
            text=True, encoding='utf-8').strip()
        if Path(actual).resolve() != root.resolve():
            raise ValueError('构建目录不是对应工具的独立 Git 仓库根')
        commit = subprocess.check_output(
            ['git', '-C', str(root), 'rev-parse', 'HEAD'],
            text=True, encoding='utf-8').strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        # Source snapshot without Git metadata: still produce a real digest so
        # a build can be identified and verified. No fake commit hash is made.
        digest = source_hash(root)
        now = datetime.now().astimezone()
        return dict(tool=tool, version=version, git_hash=None,
                    source_kind='source_snapshot', source_sha256=digest,
                    timestamp=now.strftime('%Y%m%d%H%M'),
                    started_at=now.isoformat())
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('无法确认工具仓库的 Git 身份')
    now = datetime.now().astimezone()
    return dict(tool=tool, version=version, git_hash=commit, source_sha256=source_hash(root),
                timestamp=now.strftime('%Y%m%d%H%M'), started_at=now.isoformat())


def archive_name(identity, platform):
    suffixes = {'linux_x86_64': '.tar.gz', 'win_x64': '.zip', 'linux_aarch64': '.tar.gz'}
    suffix = suffixes[platform]
    if identity.get('source_kind') == 'source_snapshot' or not identity.get('git_hash'):
        marker = 'src' + identity['source_sha256'][:8]
    else:
        marker = identity['git_hash'][:8]
    return (f"{identity['tool']}_V{identity['version']}_{identity['timestamp']}_"
            f"{marker}_{platform}{suffix}")


def source_hash(root):
    import hashlib
    try:
        names = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z',
            '--cached', '--others', '--exclude-standard']).decode('utf-8').split('\0')
    except (subprocess.CalledProcessError, FileNotFoundError):
        names = _snapshot_names(root)
    value = hashlib.sha256()
    for name in sorted(set(filter(None, names))):
        relative = Path(name)
        if relative.parts[0] in {'build', 'install', 'dist', 'output'}:
            continue
        if relative.suffix not in {'.py', '.sh', '.ps1', '.bat', '.toml', '.spec', '.png', '.ico', '.svg', '.csv', '.md', '.txt'}:
            continue
        path = root/relative
        if path.is_file() and not path.is_symlink():
            value.update(name.encode('utf-8')+b'\0')
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024*1024), b''): value.update(block)
    return value.hexdigest()


def _snapshot_names(root):
    names = []
    skip = {'build', 'install', 'dist', 'output', '.git', '.venv', '.venv-windows',
            '.cache', '__pycache__', '.pytest_cache', 'node_modules', 'log', 'data',
            'frame_dumps', 'sei_extracted'}
    for path in Path(root).rglob('*'):
        relative = path.relative_to(root)
        if any(part in skip for part in relative.parts):
            continue
        # 构建时由 setup.py 生成、且受 .gitignore 忽略的派生资源不属于源码。
        if relative.as_posix() == 'src/ego_checker/resources/version.toml':
            continue
        if path.is_file() and not path.is_symlink():
            names.append(relative.as_posix())
    return names


def verify(root, identity):
    import hashlib
    root = Path(root)
    inventory = root/'build-inputs.json'
    if inventory.is_file():
        for name, expected in json.loads(inventory.read_text(encoding='utf-8')).items():
            path = root/name
            if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
                raise ValueError('虚拟机构建输入路径不安全')
            with path.open('rb') as stream:
                value = hashlib.sha256()
                for block in iter(lambda: stream.read(1024*1024), b''): value.update(block)
            if value.hexdigest() != expected:
                raise ValueError('虚拟机构建输入发生变化: '+name)
    elif source_hash(root) != identity['source_sha256']:
        raise ValueError('构建期间源码发生变化，请重新构建')


if __name__ == '__main__':
    import sys
    root = Path(__file__).resolve().parents[2]
    identity = capture(root, 'EGOChecker')
    if sys.argv[1:] == ['verify']:
        verify(root, identity)
    else:
        print(json.dumps(identity))
