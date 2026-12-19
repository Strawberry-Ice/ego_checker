"""Shared Linux-hosted Windows VM shutdown, retention and offline compaction.

Vendored with the build managers; importing this module never starts a VM.
"""
import argparse
import hmac
import http.server
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

if __package__:
    from . import env_paths as paths
else:
    import env_paths as paths


def _atomic_json(path, value):
    descriptor, name = tempfile.mkstemp(prefix='.maintenance-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _fingerprint(path):
    value = path.stat()
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]


def _tool(state, *args):
    local = state / 'runtime/usr/bin/qemu-img'
    binary = str(local) if local.is_file() else shutil.which('qemu-img')
    if not binary:
        raise RuntimeError('qemu-img is required for Windows VM maintenance')
    env = os.environ.copy()
    libraries = str(state / 'runtime/usr/lib/x86_64-linux-gnu')
    env['LD_LIBRARY_PATH'] = libraries + (':' + env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
    result = subprocess.run([binary, *map(str, args)], env=env, capture_output=True,
                            text=True, encoding='utf-8', timeout=1800)
    if result.stderr:
        print(result.stderr, file=sys.stderr, end='', flush=True)
    if result.returncode:
        if result.stdout:
            print(result.stdout, end='', flush=True)
        raise RuntimeError(f'qemu-img {args[0]} failed: exit={result.returncode}')
    return result.stdout


def compact_disk(state):
    """Caller holds the shared operation lock; never open a live guest disk."""
    state = Path(state).resolve()
    paths.ensure_vm_disk_idle(state)
    disk = state / 'windows.qcow2'
    mode = disk.lstat()
    if not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1:
        raise RuntimeError('VM disk must be a standalone regular file')
    candidate = state / 'windows.compacting.qcow2'
    backup = state / '.windows.precompact.qcow2'
    if candidate.exists() or candidate.is_symlink() or backup.exists() or backup.is_symlink():
        raise RuntimeError('Unfinished disk maintenance files require inspection')
    checkpoint = state / 'maintenance-state.json'
    try:
        previous = json.loads(checkpoint.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        previous = {}
    if isinstance(previous, dict) and previous.get('disk') == _fingerprint(disk):
        print('[windows-maintenance] unchanged disk; compaction skipped', flush=True)
        return False
    info = json.loads(_tool(state, 'info', '--output=json', disk))
    details = info.get('format-specific', {}).get('data', {})
    if (info.get('format') != 'qcow2' or info.get('backing-filename')
            or info.get('full-backing-filename') or details.get('data-file')):
        raise RuntimeError('VM maintenance requires a self-contained qcow2 disk')
    _tool(state, 'check', '--output=json', disk)
    for snapshot in info.get('snapshots', []):
        name = snapshot.get('name')
        if not isinstance(name, str) or not name:
            raise RuntimeError('Cannot identify a VM snapshot safely')
        _tool(state, 'snapshot', '-d', name, disk)
        print(f'[windows-maintenance] removed snapshot {name}', flush=True)
    required = json.loads(_tool(state, 'measure', '-O', 'qcow2', '--output=json', disk))['required']
    if type(required) is not int or required <= 0:
        raise RuntimeError('Invalid qemu-img required disk size')
    current = disk.stat()
    threshold = max(64 * 1024**2, required // 20)
    # Holes in a sparse qcow2 do not consume host disk space. A normal boot can
    # extend its apparent length without making a full conversion worthwhile.
    savings = current.st_blocks * 512 - required
    changed = bool(info.get('snapshots')) or savings >= threshold
    if changed:
        if shutil.disk_usage(state).free < required + min(256 * 1024**2, required // 10):
            raise RuntimeError('Not enough free space for an independent VM disk copy')
        installed = False
        try:
            print('[windows-maintenance] compacting disk; original retained until verification', flush=True)
            _tool(state, 'convert', '-f', 'qcow2', '-O', 'qcow2', '-S', '64k', '-m', '16', disk, candidate)
            os.chmod(candidate, stat.S_IMODE(mode.st_mode))
            ownership = candidate.stat()
            if (ownership.st_uid, ownership.st_gid) != (mode.st_uid, mode.st_gid):
                os.chown(candidate, mode.st_uid, mode.st_gid)
            _tool(state, 'check', '--output=json', candidate)
            _tool(state, 'compare', '-f', 'qcow2', '-F', 'qcow2', disk, candidate)
            with candidate.open('rb') as stream:
                os.fsync(stream.fileno())
            paths.ensure_vm_disk_idle(state)
            os.link(disk, backup)
            os.replace(candidate, disk)
            installed = True
            _sync_directory(state)
        except BaseException as original:
            try:
                if installed:
                    os.replace(backup, disk)
                    _sync_directory(state)
                elif backup.exists():
                    backup.unlink()
                if candidate.exists():
                    candidate.unlink()
            except Exception as cleanup:
                raise RuntimeError(f'Disk maintenance failed: {original}; recovery/cleanup failed: {cleanup}; '
                                   f'inspect original disk/backup in {state}') from original
            raise
        else:
            try:
                backup.unlink()
                _sync_directory(state)
            except OSError as error:
                raise RuntimeError(f'Verified disk replacement committed; backup cleanup failed: {error}') from error
        print(f'[windows-maintenance] disk allocated_bytes={disk.stat().st_blocks * 512}', flush=True)
    else:
        print('[windows-maintenance] no worthwhile compaction gain; skipped', flush=True)
    _atomic_json(checkpoint, {'disk': _fingerprint(disk)})
    return changed


def _sync_directory(path):
    descriptor = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def mark_verified(run, product):
    """Only called after the host has validated and published the current result."""
    _atomic_json(Path(run) / 'verified.json', {'product': product, 'verified': True})


def prune_host_runs(state):
    runs = Path(state) / 'runs'
    if not runs.is_dir() or runs.is_symlink():
        return
    verified = []
    latest = {}
    for run in runs.iterdir():
        marker = run / 'verified.json'
        if run.is_symlink() or not run.is_dir() or marker.is_symlink() or not marker.is_file():
            continue
        value = json.loads(marker.read_text(encoding='utf-8'))
        product = value.get('product')
        if value.get('verified') is not True or product not in {'AutoTest', 'EGOViewer', 'EGOChecker'}:
            continue
        verified.append((run, product, marker.stat().st_mtime_ns))
        if product not in latest or marker.stat().st_mtime_ns > latest[product][1]:
            latest[product] = (run, marker.stat().st_mtime_ns)
    protected = {'.log', '.json', '.csv', '.txt', '.md'}
    reclaimed = 0
    for run, product, _ in verified:
        if run == latest[product][0]:
            continue
        files = list(run.rglob('*'))
        if any(not (stat.S_ISREG(path.lstat().st_mode) or stat.S_ISDIR(path.lstat().st_mode))
               for path in files):
            raise RuntimeError('VM run contains unsafe entries; preserving it')
        archive = run / 'result.zip'
        if archive.is_symlink():
            raise RuntimeError('Unsafe VM result archive')
        if archive.is_file():
            with zipfile.ZipFile(archive) as zipped:
                result = json.loads(zipped.read('result.json').decode('utf-8-sig'))
                if result.get('exit_code') != 0:
                    raise RuntimeError('Verified VM run has a failing result; preserving it')
                for name in zipped.namelist():
                    if '/' in name or '\\' in name or Path(name).suffix.lower() not in protected:
                        continue
                    target = run / 'output' / name
                    target.parent.mkdir(exist_ok=True)
                    data = zipped.read(name)
                    if target.is_symlink() or (target.exists() and target.read_bytes() != data):
                        raise RuntimeError('VM result evidence differs; preserving payloads')
                    if not target.exists():
                        target.write_bytes(data)
        # Include evidence just copied from the result archive.
        files = list(run.rglob('*'))
        for path in files:
            if path.is_file() and path.suffix.lower() not in protected:
                reclaimed += path.stat().st_blocks * 512
                path.unlink()
        for path in sorted(files, key=lambda path: len(path.parts), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    print(f'[windows-maintenance] host cache reclaimed_bytes={reclaimed}; failures and latest products retained', flush=True)


GUEST_SCRIPT = r'''param([string]$RepositoryRoot,[string]$EnvironmentDir)
$ErrorActionPreference='Stop'
$active=@(Get-Process cl,link,MSBuild,ninja,cmake -ErrorAction SilentlyContinue)
if($active.Count) { throw 'Active build processes prevent VM shutdown maintenance' }
$Out=Join-Path $RepositoryRoot 'dist\windows'
New-Item -ItemType Directory -Force $Out | Out-Null
$volume=Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'"
$used=[long]$volume.Size-[long]$volume.FreeSpace
Optimize-Volume -DriveLetter C -ReTrim -ErrorAction Stop
$allocated=__HOST_ALLOCATED__
$zeroed=[long]0
if($allocated -gt $used+[Math]::Max([long]1GB,[long]($used/10))) {
    $path='C:\FsyncBuild\free-space-zero.tmp'
    $limit=[long]$volume.FreeSpace-4GB
    if($limit -le 0) { throw 'Insufficient guest free space for reclamation' }
    $buffer=New-Object byte[] (8MB)
    $stream=New-Object System.IO.FileStream($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None,8MB,[IO.FileOptions]::SequentialScan)
    try {
        $timer=[Diagnostics.Stopwatch]::StartNew()
        while($zeroed -lt $limit) {
            if($timer.Elapsed.TotalSeconds -gt 480) { throw 'Guest reclamation deadline reached' }
            $count=[int][Math]::Min([long]$buffer.Length,[long]($limit-$zeroed))
            $stream.Write($buffer,0,$count);$zeroed+=$count
        }
        $stream.Flush($true)
    } finally { $stream.Dispose();Remove-Item -LiteralPath $path -Force }
}
$volume=Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'"
$result=@{free_bytes=$volume.FreeSpace;used_bytes=([long]$volume.Size-[long]$volume.FreeSpace);zeroed_bytes=$zeroed} | ConvertTo-Json
[IO.File]::WriteAllText("$Out\maintenance.json", ($result.Replace("`r`n", "`n")+"`n"), (New-Object Text.UTF8Encoding $false))
Write-Output "Guest reclamation complete; zeroed_bytes=$zeroed; free_bytes=$($volume.FreeSpace)"
'''


def _maintenance_job(state, config):
    """Use the shared worker's fixed entry; no product build or guest reinstallation."""
    run = state / 'runs' / ('maintenance-' + time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
    run.mkdir(parents=True, mode=0o700)
    identifier = uuid.uuid4().hex
    source = run / 'source.zip'
    script = GUEST_SCRIPT.replace('__HOST_ALLOCATED__', str((state / 'windows.qcow2').stat().st_blocks * 512))
    with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr('tools/build/windows.ps1', script)
    done = threading.Event()
    error = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *args):
            pass

        def respond(self, body):
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            if not hmac.compare_digest(self.headers.get('X-Fsync-Token', ''), config['token']):
                self.send_error(403)
                return False
            return True

        def do_GET(self):
            if not self.authorized():
                return
            if self.path == '/job':
                self.respond(json.dumps({'id': identifier, 'action': 'maintain-stop'}).encode())
            elif self.path == '/source/' + identifier:
                self.respond(source.read_bytes())
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.authorized():
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                self.send_error(400)
                return
            if not 0 < length <= 64 * 1024**2:
                self.send_error(400)
                return
            data = self.rfile.read(length)
            if len(data) != length:
                self.send_error(400)
                return
            if self.path == '/result/' + identifier:
                archive = run / 'result.zip'
                if archive.exists() and archive.read_bytes() != data:
                    error.append('Conflicting maintenance result; original result retained')
                else:
                    archive.write_bytes(data)
                    try:
                        with zipfile.ZipFile(archive) as zipped:
                            result = json.loads(zipped.read('result.json').decode('utf-8-sig'))
                            if (not isinstance(result, dict) or result.get('job_id') != identifier
                                    or type(result.get('exit_code')) is not int or result['exit_code'] != 0
                                    or 'maintenance.json' not in zipped.namelist()):
                                error.append('Guest shutdown maintenance failed; see ' + str(archive))
                    except (ValueError, KeyError, zipfile.BadZipFile):
                        error.append('Invalid guest maintenance result; see ' + str(archive))
            elif self.path == '/released/' + identifier:
                try:
                    status = json.loads(data.decode('utf-8-sig'))
                except ValueError:
                    status = None
                if not isinstance(status, dict):
                    error.append('Invalid guest maintenance release response')
                elif status.get('error'):
                    error.append(str(status['error']))
                if not (run / 'result.zip').is_file():
                    error.append('Guest released without returning maintenance evidence')
                if error:
                    self.send_error(400)
                else:
                    self.respond(b'{}')
                done.set()
                return
            elif self.path != '/status/' + identifier:
                self.send_error(404)
                return
            if error:
                self.send_error(400)
                done.set()
            else:
                self.respond(b'{}')

    server = http.server.ThreadingHTTPServer(('127.0.0.1', config['port']), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        if not done.wait(660):
            raise RuntimeError('Guest maintenance completion unknown; VM is not forcibly stopped')
        if error:
            raise RuntimeError('; '.join(error))
        if not (run / 'result.zip').is_file():
            raise RuntimeError('Guest released without returning maintenance evidence')
    finally:
        server.shutdown()
        server.server_close()


def shutdown_vm(state, qmp):
    """Caller holds the operation lock; stop is synchronous and never forceful."""
    state = Path(state).resolve()
    try:
        status = qmp('query-status')['status']
    except (OSError, ValueError, RuntimeError):
        paths.ensure_vm_disk_idle(state)
    else:
        if status != 'running':
            raise RuntimeError(f'VM status={status}; cannot safely run shutdown maintenance')
        config = paths.require_vm_state(state)
        _maintenance_job(state, config)
        deadline = time.monotonic() + 120
        while True:
            try:
                paths.ensure_vm_disk_idle(state)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('VM did not exit; disk maintenance was not started')
                time.sleep(1)
    compact_disk(state)
    prune_host_runs(state)


def finish_build(state, job, server, qmp, original_error):
    issues = []
    try:
        if job.done.is_set():
            if not job.released.wait(120):
                issues.append('Guest job resource release was not confirmed')
            elif job.release_error:
                issues.append(str(job.release_error))
        else:
            issues.append('Build result unknown; active guest is preserved')
    except Exception as error:
        issues.append(str(error))
    for close in (server.shutdown, server.server_close):
        try:
            close()
        except Exception as error:
            issues.append(str(error))
    if not issues:
        try:
            shutdown_vm(state, qmp)
        except Exception as error:
            issues.append(str(error))
    if issues:
        if original_error is None:
            raise RuntimeError('; '.join(issues))
        print('[windows-maintenance] cleanup failed; original build failure retained: '
              + '; '.join(issues), file=sys.stderr, flush=True)


def assert_vm_alive(state):
    try:
        paths.ensure_vm_disk_idle(state)
    except RuntimeError:
        return
    raise RuntimeError('Windows VM exited before its build result was confirmed')


def _process_identity(pid):
    try:
        text = Path(f'/proc/{pid}/stat').read_text()
        fields = text[text.rfind(')') + 2:].split()
        return fields[19] if fields[0] != 'Z' else None
    except (FileNotFoundError, ProcessLookupError):
        return None


def watch_exit(state, pidfile):
    import fcntl
    state = Path(state).resolve()
    descriptor = os.open(state / 'maintenance-watch.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise RuntimeError('Unsafe VM maintenance watcher lock')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while True:
            try:
                pid = int(Path(pidfile).read_text().strip())
            except (FileNotFoundError, ValueError):
                pid = 0
            identity = _process_identity(pid) if pid else None
            while identity is not None and _process_identity(pid) == identity:
                time.sleep(2)
            try:
                with paths.vm_operation_lock(state):
                    try:
                        latest_pid = int(Path(pidfile).read_text().strip())
                    except (FileNotFoundError, ValueError):
                        latest_pid = 0
                    if latest_pid and _process_identity(latest_pid) is not None:
                        continue
                    compact_disk(state)
                    prune_host_runs(state)
                    # Release while still holding the operation lock so a new
                    # start either sees this watcher or can start its successor.
                    fcntl.flock(stream, fcntl.LOCK_UN)
                    return
            except RuntimeError as error:
                if str(error) == 'Another VM setup/build/start is running.':
                    time.sleep(2)
                    continue
                raise


def ensure_exit_watcher(state, pidfile):
    state = Path(state).resolve()
    with (state / 'maintenance.log').open('ab') as log:
        return subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), 'watch',
                                '--state', str(state), '--pidfile', str(pidfile)],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                               close_fds=True, start_new_session=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['compact', 'watch'])
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--pidfile', type=Path)
    args = parser.parse_args()
    if args.command == 'watch':
        if args.pidfile is None:
            parser.error('watch requires --pidfile')
        watch_exit(args.state, args.pidfile)
    else:
        with paths.vm_operation_lock(args.state):
            compact_disk(args.state)
            prune_host_runs(args.state)


if __name__ == '__main__':
    main()
