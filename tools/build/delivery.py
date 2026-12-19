"""固定交付目录、清理历史产物并成对发布目录与压缩包。"""
from pathlib import Path
import shutil
import tempfile
import os
from tools.build.identity import capture, archive_name
DIRECTORY_NAME = 'EGOChecker'
ARCHIVE_FORMATS = {'linux': 'gztar', 'windows': 'zip'}
ARCHIVE_SUFFIXES = {'linux': '.tar.gz', 'windows': '.zip'}
PRESERVED_USER_DATA = Path('.cache') / 'EGOChecker-user-data'
DOCUMENT_PATHS = {'guides/使用说明.md': '使用说明.md',
                  '功能说明.md': '功能说明.md',
                  '变更记录.md': '变更说明.md'}
AUXILIARY_FILES = frozenset({'linux_desktop.py', 'EGOChecker.desktop', 'app_icon.png',
                             'build-manifest.json', 'build-timings.json', 'build.log',
                             'FFmpeg-LICENSE.txt', 'result.json',
                             # 打包冒烟在程序旁生成的运行日志/数据目录，不进入交付。
                             'log', 'data'})


def _remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _preserve_user_data(destination, root):
    """清理安装目录前把用户 ``data/`` 移到清理范围外。

    安装版把设置、历史和导出记录放在 ``<安装目录>/data``。构建清空 install
    时不能把这些数据一起删掉；暂存到 ``.cache`` 供人工恢复，且不进入交付包。
    """
    data_dir = Path(destination) / 'data'
    if data_dir.is_symlink():
        raise ValueError('用户数据目录不能是符号链接: ' + str(data_dir))
    if not data_dir.is_dir():
        return
    preserved = Path(root) / PRESERVED_USER_DATA
    if preserved.exists() or preserved.is_symlink():
        _remove(preserved)
    preserved.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(data_dir), str(preserved))
    print('已暂存用户数据: ' + str(preserved), flush=True)


def clean_legacy_outputs(dist_root):
    """独立构建清空 build/install；all 的两个阶段共享一次清理。"""
    dist_root = Path(dist_root).absolute()
    if dist_root.name != 'install' or dist_root.resolve() != dist_root:
        raise ValueError('Expected a real install directory')
    root = dist_root.parent
    if not (root/'main.py').is_file() or not (root/'config/version.toml').is_file():
        raise ValueError('Missing EGOChecker project markers')
    targets = [root/'build', dist_root]
    for target in targets:
        if (target.is_symlink() or target.resolve() != target or target.is_mount()
                or (target.exists() and not target.is_dir())):
            raise ValueError('Unsafe build cleanup target: '+str(target))
    sequence = os.environ.get('EGO_CHECKER_BUILD_SEQUENCE')
    marker = root/'build/.sequence-id'
    if sequence and not marker.is_symlink() and marker.is_file() and marker.read_text(encoding='utf-8') == sequence:
        return
    if any(p.is_dir() and not p.is_symlink() and p.is_mount()
           for target in targets for p in target.rglob('*')):
        raise ValueError('Build cleanup target contains a mounted directory')
    # 同时覆盖固定目录、历史平台目录及中间 onefile 程序。
    directories = {p.parent for target in targets for p in target.rglob('*')
                   if p.name in ('EGOChecker', 'EGOChecker.exe') and p.is_file()}
    for directory in sorted(directories):
        close_running_directory(directory)
    _preserve_user_data(dist_root / DIRECTORY_NAME, root)
    for target in targets:
        if target.exists():
            shutil.rmtree(target)
            print('已清理: '+str(target), flush=True)
    if sequence:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(sequence, encoding='utf-8')


def validate_archive(archive, directory):
    """读取真实归档，核对固定顶层、成员内容与源目录一致。"""
    import hashlib
    import posixpath
    import tarfile
    import zipfile
    directory = Path(directory)
    def checksum(stream):
        value = hashlib.sha256()
        with stream:
            for block in iter(lambda: stream.read(1024*1024), b''): value.update(block)
        return value.hexdigest()
    expected = {p.relative_to(directory).as_posix(): checksum(p.open('rb'))
                for p in directory.rglob('*') if p.is_file()}
    actual = {}
    def record(name, stream):
        relative = posixpath.relpath(name, directory.name)
        if (not name.startswith(directory.name+'/') or relative.startswith('../')
                or chr(92) in name or relative in actual):
            raise ValueError('归档成员路径无效或重复')
        actual[relative] = checksum(stream)
    if str(archive).endswith('.zip'):
        with zipfile.ZipFile(archive) as packed:
            for member in packed.infolist():
                if not member.is_dir(): record(member.filename, packed.open(member))
    else:
        with tarfile.open(archive, 'r:gz') as packed:
            for member in packed.getmembers():
                if member.issym() or member.islnk():
                    target = member.linkname if member.islnk() else posixpath.join(posixpath.dirname(member.name), member.linkname)
                    if not posixpath.normpath(target).startswith(directory.name+'/'):
                        raise ValueError('归档链接逃逸')
                if member.isfile() or member.issym() or member.islnk():
                    record(member.name, packed.extractfile(member))
                elif not member.isdir():
                    raise ValueError('归档含非发布文件')
    if actual != expected:
        raise ValueError('归档成员与暂存目录内容不一致')


def publish_directory(source, output_root, platform, prepare=None, *, documents_root=None,
                      identity=None, expand=None):
    """补齐指定仓库文档后发布；复制或压缩失败时保留之前的目录及压缩包。"""
    source, output_root = Path(source), Path(output_root)
    archive_format = ARCHIVE_FORMATS[platform]
    identity = identity or capture(Path(__file__).resolve().parents[2], DIRECTORY_NAME)
    expand = (platform == ('windows' if os.name == 'nt' else 'linux')) if expand is None else expand
    package_name = archive_name(identity, 'win_x64' if platform == 'windows' else 'linux_x86_64')
    archive_target = output_root/package_name
    destination = output_root / DIRECTORY_NAME
    if (source.is_symlink() or not source.is_dir() or output_root.resolve().is_relative_to(source.resolve())
            or output_root.is_symlink() or output_root.parent.is_symlink()
            or destination.is_symlink() or (destination.exists() and not destination.is_dir())):
        raise ValueError('Invalid delivery source or destination')
    if any(p.is_symlink() for p in source.rglob('*')):
        raise ValueError('Delivery resources must not be symbolic links')
    output_root.mkdir(parents=True, exist_ok=True)
    auxiliary = output_root.parent/'build/delivery_auxiliary'
    auxiliary.mkdir(parents=True, exist_ok=True)
    lock = auxiliary/'publish.lock'
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError('已有发布任务，拒绝并发覆盖') from error
    temporary = Path(tempfile.mkdtemp(prefix='publish-', dir=auxiliary))
    staged, backup = temporary / DIRECTORY_NAME, temporary / 'previous'
    installed = committed = False
    try:
        shutil.copytree(source, staged, ignore=lambda directory, names:
                        AUXILIARY_FILES.intersection(names) if Path(directory) == source else ())
        if documents_root is not None:
            documents = [(Path(documents_root) / relative, name)
                         for relative, name in DOCUMENT_PATHS.items()]
            for document, name in documents:
                if document.is_symlink() or not document.is_file():
                    raise FileNotFoundError(f'Required delivery document: {document}')
            for document, name in documents:
                shutil.copyfile(document, staged / name)
        if prepare is not None:
            prepare(staged)
        archive = Path(shutil.make_archive(str(temporary / DIRECTORY_NAME), archive_format,
                                          root_dir=temporary, base_dir=DIRECTORY_NAME))
        validate_archive(archive, staged)
        if archive_target.is_symlink():
            raise ValueError('Archive target must not be a link')
        try:
            if expand:
                close_running_directory(destination)
                if destination.exists():
                    allowed = {'EGOChecker', 'EGOChecker.exe', '使用说明.md', '功能说明.md', '变更说明.md'}
                    if any(p.name not in allowed for p in destination.iterdir()):
                        raise ValueError('交付目录含非发布数据，拒绝覆盖')
                    destination.rename(backup)
                staged.rename(destination)
                installed = True
            archive.replace(archive_target)
            committed = True
        except BaseException:
            if installed:
                _remove(destination)
            if backup.exists():
                backup.rename(destination)
            raise
    finally:
        # A failed rollback must leave the previous validated directory available
        # at the backup path; automatic temporary cleanup must never erase it.
        if committed or not backup.exists():
            shutil.rmtree(temporary)
        lock.rmdir()
    print('交付压缩包: '+str(archive_target), flush=True)
    return destination


def close_running_directory(destination):
    """只向路径匹配的本工具实例请求正常退出，失败时保留旧产物。"""
    import subprocess
    import time
    if not destination.exists():
        return
    if os.name == 'nt':
        # 以环境变量传递路径，避免 PowerShell 字符串转义影响目标归属。
        code = '''$p = @(Get-Process | Where-Object { $_.Path -eq $env:TOOLBOX_CLOSE_EXE });
$windows = @($p | Where-Object { $_.MainWindowHandle -ne 0 });
if ($p.Count -gt 0 -and $windows.Count -eq 0) { throw "No verified application window" };
foreach ($item in $windows) { if (-not $item.CloseMainWindow()) { throw "Cannot request normal close" } };
$timer = [Diagnostics.Stopwatch]::StartNew();
foreach ($item in $p) { $remaining = [Math]::Max(0, 120000 - $timer.ElapsedMilliseconds); if (-not $item.WaitForExit([int]$remaining)) { throw "Normal close timed out" } }'''
        subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', code],
            env=dict(os.environ, TOOLBOX_CLOSE_EXE=str(destination/'EGOChecker.exe')),
            check=True, timeout=130)
        return
    processes = []
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal(): continue
        try:
            if (proc/'exe').resolve().parent == destination.resolve():
                processes.append((proc, (proc/'stat').read_text().rsplit(')', 1)[1].split()[19]))
        except (FileNotFoundError, PermissionError):
            continue
    if not processes: return
    windows = subprocess.check_output(['wmctrl', '-lp'], text=True).splitlines()
    matched = []
    active = []
    for proc, started in processes:
        try:
            if ((proc/'stat').read_text().rsplit(')', 1)[1].split()[19] != started
                    or (proc/'exe').resolve().parent != destination.resolve()):
                raise RuntimeError('进程身份变化，拒绝关闭')
        except FileNotFoundError:
            continue
        active.append((proc, started))
        matched.extend(line.split()[0] for line in windows if len(line.split()) > 2 and line.split()[2] == proc.name)
    if not active: return
    processes = active
    if not matched: raise RuntimeError('无法核对工具窗口，请先正常关闭')
    for window in set(matched):
        subprocess.run(['wmctrl', '-ic', window], check=True)
    deadline = time.monotonic()+120
    while processes:
        live = []
        for proc, started in processes:
            try:
                if ((proc/'stat').read_text().rsplit(')', 1)[1].split()[19] == started
                        and (proc/'exe').resolve().parent == destination.resolve()):
                    live.append((proc, started))
            except FileNotFoundError: pass
        processes = live
        if not processes: break
        if time.monotonic() >= deadline: raise RuntimeError('正常关闭超时，未强杀')
        time.sleep(.1)
