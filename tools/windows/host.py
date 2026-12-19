#!/usr/bin/env python3
"""Local QEMU builder using the shared, private ego_sdk/windows_env state."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import argparse
import contextlib
import hashlib
import hmac
import http.server
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile

from tools.build.metrics import BuildTiming, validate_native_timing
from tools.build.delivery import clean_legacy_outputs, publish_directory

from ego_checker.runtime.paths import repository_root
ROOT = repository_root()
from tools.windows.env_paths import resolve_vm_state, require_vm_state, ensure_vm_disk_idle, vm_operation_lock
from tools.windows.maintenance import ensure_exit_watcher, finish_build, shutdown_vm, mark_verified, assert_vm_alive
# Resolve links so every checkout uses the same VM socket and operation lock.
STATE = None
DOWNLOADS = None
RUNTIME = None
CONFIG = None


def configure_environment():
    global STATE, DOWNLOADS, RUNTIME, CONFIG
    STATE = resolve_vm_state(ROOT)
    DOWNLOADS = STATE / 'downloads'
    RUNTIME = STATE / 'runtime'
    CONFIG = STATE / 'config.json'


ISO_URL = ('https://software-static.download.prss.microsoft.com/dbazure/'
           '988969d5-f34g-4e03-ac9d-1f9786c66750/'
           '19045.2006.220908-0225.22h2_release_svc_refresh_CLIENTENTERPRISEEVAL_OEMRET_x64FRE_en-us.iso')
ISO_SHA256 = 'ef7312733a9f5d7d51cfa04ac497671995674ca5e1058d5164d6028f0938d668'
PYTHON_URL = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'
FFMPEG_URL = 'https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-8.1.2-essentials_build.zip'


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def write_private(path, text):
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(text)
    path.chmod(0o600)


def save_config(config):
    write_private(CONFIG, json.dumps(config, indent=2))


def load_config():
    return require_vm_state(STATE, allow_prepared=True)


def download(url, target, expected=None):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and (not expected or digest(target) == expected):
        return target
    partial = target.with_suffix(target.suffix + '.partial')
    print(f'Downloading {target.name}', flush=True)
    subprocess.run(['curl', '-fL', '--retry', '4', '-C', '-', url, '-o', str(partial)], check=True)
    if expected and digest(partial) != expected:
        raise RuntimeError(f'Checksum mismatch: {partial}; retain file for diagnosis.')
    partial.replace(target)
    return target


def runtime_env():
    env = os.environ.copy()
    libs = RUNTIME / 'usr/lib/x86_64-linux-gnu'
    env['LD_LIBRARY_PATH'] = str(libs) + (':' + env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
    return env


def binary(name):
    local = RUNTIME / 'usr/bin' / name
    if local.is_file():
        return str(local)
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f'{name} missing. Run ./setup_windows_vm.sh.')
    return found


def install_host_runtime():
    if (RUNTIME / 'usr/bin/qemu-system-x86_64').exists():
        subprocess.run([binary('qemu-system-x86_64'), '--version'], env=runtime_env(), check=True)
    else:
        # Include runtime data even when apt considers it installed on the host:
        # the project-local QEMU still needs its own firmware and ROM files.
        packages = ['qemu-system-x86', 'qemu-utils', 'ovmf',
                    'qemu-system-common', 'qemu-system-data', 'seabios', 'ipxe-qemu']
        simulation = subprocess.check_output(['apt-get', '-s', '--no-install-recommends', 'install', *packages], text=True)
        selected = sorted(set(packages + re.findall(r'^Inst (\S+)', simulation, re.M)))
        subprocess.run(['apt-get', 'download', *selected], cwd=DOWNLOADS, check=True)
        for package in DOWNLOADS.glob('*.deb'):
            subprocess.run(['dpkg-deb', '-x', str(package), str(RUNTIME)], check=True)
        subprocess.run([binary('qemu-system-x86_64'), '--version'], env=runtime_env(), check=True)
    # Debian places ROMs in several directories; -L needs a single local directory.
    data = RUNTIME / 'usr/share/qemu'
    for directory in [RUNTIME / 'usr/share/seabios', RUNTIME / 'usr/lib/ipxe/qemu']:
        if directory.exists():
            for path in directory.iterdir():
                if path.is_file():
                    shutil.copy2(path, data / path.name)


def installation_payloads():
    return {
        'vm_bootstrap.ps1': (ROOT / 'tools/windows/bootstrap.ps1').read_bytes(),
        'vm_worker.ps1': (ROOT / 'tools/windows/worker.ps1').read_bytes(),
    }


def make_answer(config):
    # This answer file wipes only the new isolated QCOW2 disk created by setup().
    password = config['admin_password']  # generated alphanumeric value, safe in XML
    command = ('powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "'
               '$d=Get-Volume | Where-Object FileSystemLabel -eq \'FSYNCSEED\'; '
               '&amp; ($d.DriveLetter+\':\\vm_bootstrap.ps1\')"')
    return f'''<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
<settings pass="windowsPE">
<component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
<SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
<InputLocale>0409:00000409</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
</component>
<component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
<DiskConfiguration><Disk wcm:action="add"><DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>
<CreatePartitions>
<CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>260</Size></CreatePartition>
<CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
<CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
</CreatePartitions><ModifyPartitions>
<ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label></ModifyPartition>
<ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
</ModifyPartitions></Disk><WillShowUI>OnError</WillShowUI></DiskConfiguration>
<ImageInstall><OSImage><InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/INDEX</Key><Value>1</Value></MetaData></InstallFrom><InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo><WillShowUI>OnError</WillShowUI></OSImage></ImageInstall>
<UserData><AcceptEula>true</AcceptEula><FullName>Fsync Builder</FullName><Organization>Local Build</Organization></UserData>
</component></settings>
<settings pass="specialize"><component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS"><ComputerName>FSYNC-BUILD</ComputerName><TimeZone>China Standard Time</TimeZone></component></settings>
<settings pass="oobeSystem">
<component name="Microsoft-Windows-International-Core" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS"><InputLocale>0409:00000409</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale></component>
<component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
<OOBE><HideEULAPage>true</HideEULAPage><HideOnlineAccountScreens>true</HideOnlineAccountScreens><HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><ProtectYourPC>3</ProtectYourPC></OOBE>
<UserAccounts><LocalAccounts><LocalAccount wcm:action="add"><Name>builder</Name><DisplayName>Fsync Builder</DisplayName><Group>Administrators</Group><Password><Value>{password}</Value><PlainText>true</PlainText></Password></LocalAccount></LocalAccounts></UserAccounts>
<AutoLogon><Enabled>true</Enabled><Username>builder</Username><LogonCount>1</LogonCount><Password><Value>{password}</Value><PlainText>true</PlainText></Password></AutoLogon>
<FirstLogonCommands><SynchronousCommand wcm:action="add"><Order>1</Order><Description>Install local build worker</Description><CommandLine>{command}</CommandLine><RequiresUserInput>false</RequiresUserInput></SynchronousCommand></FirstLogonCommands>
</component></settings></unattend>'''


def setup(args):
    if CONFIG.exists():
        require_vm_state(STATE, allow_prepared=True)
        print('VM configuration already exists; preserving disk and credentials. Use build or status.')
        return
    if (STATE / 'windows.qcow2').exists() or (STATE / 'seed.iso').exists():
        raise RuntimeError('Existing VM state without config; refusing to reinitialize it.')
    install_host_runtime()
    iso_path = Path(args.iso).resolve() if args.iso else DOWNLOADS / 'windows10-enterprise-eval.iso'
    expected = args.sha256 or ISO_SHA256
    if args.iso:
        if digest(iso_path) != expected:
            raise RuntimeError('ISO checksum mismatch. Supply --sha256 for your own Windows ISO.')
    else:
        download(ISO_URL, iso_path, expected)
    installer = download(PYTHON_URL, DOWNLOADS / 'python-3.12.10-amd64.exe')
    config = {'iso': str(iso_path), 'iso_sha256': expected,
              'token': secrets.token_hex(32), 'admin_password': secrets.token_hex(16) + 'Aa1!',
              'port': 18765, 'vnc_port': 5909, 'memory_mb': 8192, 'cpus': 4,
              'installed': False, 'prepared_by_setup': True,
              'target': 'Windows 10 Enterprise Evaluation 22H2 x64'}
    # Escape password punctuation is XML safe; shell never interpolates it.
    import pycdlib
    image = pycdlib.PyCdlib()
    image.new(interchange_level=3, joliet=3, vol_ident='FSYNCSEED')
    streams = []
    def add_bytes(name, content, short):
        stream = io.BytesIO(content)
        streams.append(stream)
        image.add_fp(stream, len(content), iso_path='/' + short + ';1', joliet_path='/' + name)
    add_bytes('Autounattend.xml', make_answer(config).encode(), 'AUTOUNAT.XML')
    add_bytes('guest-config.json', json.dumps({'token': config['token'], 'port': config['port']}).encode(), 'CONFIG.JSN')
    for name, short in [('vm_bootstrap.ps1', 'BOOT.PS1'), ('vm_worker.ps1', 'WORKER.PS1')]:
        add_bytes(name, installation_payloads()[name], short)
    image.add_file(str(installer), iso_path='/PYTHON.EXE;1', joliet_path='/python-installer.exe')
    image.write(str(STATE / 'seed.iso'))
    image.close()
    disk = STATE / 'windows.qcow2'
    if disk.exists():
        raise RuntimeError('Existing virtual disk found without config; refusing to overwrite it.')
    subprocess.run([binary('qemu-img'), 'create', '-f', 'qcow2', str(disk), '80G'], env=runtime_env(), check=True)
    firmware = RUNTIME / 'usr/share/OVMF/OVMF_VARS_4M.fd'
    if not firmware.exists():
        firmware = Path('/usr/share/OVMF/OVMF_VARS_4M.fd')
    shutil.copy2(firmware, STATE / 'OVMF_VARS.fd')
    save_config(config)
    print('VM prepared. Run ./build_windows_vm.sh to install Windows and build the executable.')


def socket_dir():
    name = hashlib.sha256(str(STATE).encode()).hexdigest()[:12]
    path = Path('/tmp') / f'fsync-vm-{os.getuid()}-{name}'
    path.mkdir(mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid() or path.is_symlink():
        raise RuntimeError('Unsafe VM socket directory owner/path.')
    path.chmod(0o700)
    return path


def qmp(command, arguments=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(socket_dir() / 'qmp.sock'))
        stream = sock.makefile('rwb')
        json.loads(stream.readline())
        for request in [{'execute': 'qmp_capabilities'}, {'execute': command, 'arguments': arguments or {}}]:
            stream.write(json.dumps(request).encode() + b'\n')
            stream.flush()
            while True:
                response = json.loads(stream.readline())
                if 'error' in response:
                    raise RuntimeError(response['error'])
                if 'return' in response:
                    break
        return response['return']


def running():
    try:
        return qmp('query-status')['status'] in ('running', 'paused')
    except (OSError, ValueError, RuntimeError):
        return False


def start_vm(config):
    if running():
        ensure_exit_watcher(STATE, socket_dir() / 'qemu.pid')
        print('Using running Windows VM.', flush=True)
        return
    ensure_vm_disk_idle(STATE)
    if not os.access('/dev/kvm', os.R_OK | os.W_OK):
        raise RuntimeError('/dev/kvm is inaccessible. Run this command in the Ubuntu host terminal, or grant KVM access.')
    firmware = RUNTIME / 'usr/share/OVMF/OVMF_CODE_4M.fd'
    if not firmware.exists():
        firmware = Path('/usr/share/OVMF/OVMF_CODE_4M.fd')
    command = [binary('qemu-system-x86_64'), '-name', 'MultiCam-Fsync-Windows',
               '-machine', 'q35,accel=kvm', '-cpu', 'host', '-smp', str(config['cpus']), '-m', str(config['memory_mb']),
               '-drive', f'if=pflash,format=raw,readonly=on,file={firmware}',
               '-drive', f'if=pflash,format=raw,file={STATE / "OVMF_VARS.fd"}',
               '-drive', f'file={STATE / "windows.qcow2"},format=qcow2,if=ide,discard=unmap,detect-zeroes=unmap',
               '-drive', f'file={STATE / "seed.iso"},media=cdrom,if=ide,readonly=on',
               '-netdev', 'user,id=net0', '-device', 'e1000e,netdev=net0,romfile=',
               '-vga', 'std', '-display', 'none', '-vnc', f'127.0.0.1:{config["vnc_port"] - 5900}',
               '-device', 'qemu-xhci', '-device', 'usb-tablet', '-rtc', 'base=localtime',
               '-qmp', f'unix:{socket_dir() / "qmp.sock"},server=on,wait=off',
               '-pidfile', str(socket_dir() / 'qemu.pid'), '-daemonize']
    if (RUNTIME / 'usr/share/qemu').exists():
        command += ['-L', str(RUNTIME / 'usr/share/qemu')]
    if not config['installed']:
        command += ['-drive', f'file={config["iso"]},media=cdrom,if=ide,readonly=on', '-boot', 'once=d']
    else:
        command += ['-boot', 'order=c']
    with (STATE / 'qemu.log').open('ab') as log:
        subprocess.run(command, env=runtime_env(), stdout=log, stderr=log, check=True)
    ensure_exit_watcher(STATE, socket_dir() / 'qemu.pid')
    print(f'Windows VM started. VNC: 127.0.0.1:{config["vnc_port"]}', flush=True)
    if not config['installed']:
        # Firmware DVD boot prompt needs a key; then unattended setup takes over.
        time.sleep(4)
        for _ in range(4):
            qmp('human-monitor-command', {'command-line': 'sendkey ret'})
            time.sleep(2)


def ffmpeg_files():
    package = DOWNLOADS / 'ffmpeg-windows.zip'
    checksum = download(FFMPEG_URL + '.sha256', DOWNLOADS / 'ffmpeg-windows.zip.sha256')
    expected = checksum.read_text().strip().split()[0].lower()
    if not re.fullmatch('[0-9a-f]{64}', expected):
        raise RuntimeError('Invalid FFmpeg checksum file.')
    download(FFMPEG_URL, package, expected)
    with zipfile.ZipFile(package) as archive:
        exe = next(n for n in archive.namelist() if n.endswith('/bin/ffmpeg.exe'))
        license_name = next(n for n in archive.namelist() if n.endswith('/LICENSE'))
        return archive.read(exe), archive.read(license_name)


REQUIRED_SOURCE_PATHS = (
    'main.py',
    'setup.py',
    'lib/EgoLowBle.dll',
    'lib/msvcp140.dll',
    'lib/vcruntime140.dll',
    'lib/vcruntime140_1.dll',
    'tools/windows/env_paths.py',
    'config/version.toml',
    'requirements/runtime.txt',
    'requirements/windows.txt',
    'requirements/build.txt',
    'licenses/FFmpeg-LICENSE.txt',
    'tools/__init__.py',
    'tools/build/__init__.py',
    'tools/build/windows.ps1',
    'tools/build/metrics.py',
    'tools/build/delivery.py',
    'tools/build/identity.py',
    'tools/windows/__init__.py',
    'tools/windows/worker.ps1',
    'tools/windows/bootstrap.ps1',
    'tools/windows/host.py',
    'tools/windows/maintenance.py',
    'tools/build/ego_checker.spec',
    'src/ego_checker/domain/identity.py',
    'src/ego_checker/app/workflow.py',
    'src/ego_checker/app/options.py',
    'src/ego_checker/__init__.py',
    'src/ego_checker/__main__.py',
    'src/ego_checker/analysis/__init__.py',
    'src/ego_checker/analysis/audio.py',
    'src/ego_checker/analysis/boundaries.py',
    'src/ego_checker/analysis/context.py',
    'src/ego_checker/analysis/timing.py',
    'src/ego_checker/analysis/vectorized.py',
    'src/ego_checker/app/__init__.py',
    'src/ego_checker/app/analyzer.py',
    'src/ego_checker/app/parallel.py',
    'src/ego_checker/app/api.py',
    'src/ego_checker/app/audio.py',
    'src/ego_checker/app/cli.py',
    'src/ego_checker/app/capture_timeline.py',
    'src/ego_checker/app/sei.py',
    'src/ego_checker/data/__init__.py',
    'src/ego_checker/data/audio.py',
    'src/ego_checker/data/csv_readers.py',
    'src/ego_checker/data/discovery.py',
    'src/ego_checker/data/crypto.py',
    'src/ego_checker/data/mcap.py',
    'src/ego_checker/data/mcap_metadata.py',
    'src/ego_checker/data/video_validation.py',
    'src/ego_checker/domain/__init__.py',
    'src/ego_checker/domain/audio.py',
    'src/ego_checker/domain/constants.py',
    'src/ego_checker/domain/models.py',
    'src/ego_checker/domain/numeric.py',
    'src/ego_checker/media/__init__.py',
    'src/ego_checker/media/video.py',
    'src/ego_checker/reporting/__init__.py',
    'src/ego_checker/reporting/audio.py',
    'src/ego_checker/reporting/boundaries.py',
    'src/ego_checker/reporting/evidence.py',
    'src/ego_checker/reporting/media_checks.py',
    'src/ego_checker/reporting/columns.py',
    'src/ego_checker/reporting/outputs.py',
    'src/ego_checker/resources/__init__.py',
    'src/ego_checker/runtime/__init__.py',
    'src/ego_checker/runtime/paths.py',
    'src/ego_checker/runtime/version.py',
    'src/ego_checker/runtime/worker_group.py',
    'src/ego_checker/runtime/parallel_diagnostics.py',
    'src/ego_checker/ui/__init__.py',
    'src/ego_checker/ui/application.py',
    'src/ego_checker/ui/window.py',
    'src/ego_checker/ui/worker.py',
    'src/ego_checker/resources/app_icon.png',
    'src/ego_checker/resources/app_icon.ico',
    'src/ego_checker/resources/app_icon.svg',
)


SOURCE_ARCHIVE_ALIASES = {'licenses/FFmpeg-LICENSE.txt': 'licenses/FFmpeg-LICENSE-source.txt'}

def source_archive(target, job_id=None, release=None):
    required = REQUIRED_SOURCE_PATHS
    missing = [name for name in required if not (ROOT / name).is_file() or (ROOT / name).is_symlink()
               or not (ROOT / name).resolve().is_relative_to(ROOT.resolve())]
    if missing:
        raise RuntimeError('Missing Windows build source/resources: ' + ', '.join(missing))
    from tools.build.identity import capture
    release = release or capture(ROOT, 'EGOChecker')
    names = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z',
                                     '--cached', '--others', '--exclude-standard']).decode().split('\0')
    names = sorted(set(filter(None, names)))
    if any(name not in names for name in required):
        raise RuntimeError('Required Windows build resources are excluded from the source snapshot')
    excluded = {'.windows-vm', 'windows_env', '.venv', '.venv-windows',
                'build', 'install', 'dist', 'output', 'fsync_output'}
    selected = []
    for name in names:
        relative = Path(name)
        path = ROOT / relative
        if (relative.parts[0] in excluded or {'.git', '__pycache__'}.intersection(relative.parts)
                or path.is_symlink() or not path.is_file()
                or not path.resolve().is_relative_to(ROOT.resolve())
                or (STATE is not None and path.resolve().is_relative_to(STATE.resolve()))
                or relative.as_posix() == 'build-job-id.txt'):
            continue
        if path.suffix in {'.py', '.ps1', '.sh', '.txt', '.toml', '.csv', '.png', '.ico',
                           '.svg', '.spec', '.dll'}:
            selected.append((relative, path))
    if not set(required).issubset(relative.as_posix() for relative, path in selected):
        raise RuntimeError('Required Windows build resources were filtered from the source archive')
    ffmpeg, license_text = ffmpeg_files()
    inputs = {}
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        for relative, path in selected:
            name = SOURCE_ARCHIVE_ALIASES.get(relative.as_posix(), relative.as_posix())
            archive.write(path, name)
            inputs[name] = digest(path)
        archive.writestr('ffmpeg.exe', ffmpeg)
        archive.writestr('FFmpeg-LICENSE.txt', license_text)
        if job_id is not None:
            archive.writestr('build-job-id.txt', job_id)
        archive.writestr('build-release.json', json.dumps(release))
        generated = {'ffmpeg.exe': ffmpeg,
                     'FFmpeg-LICENSE.txt': license_text,
                     'build-release.json': json.dumps(release).encode('utf-8')}
        if job_id is not None:
            generated['build-job-id.txt'] = job_id.encode('utf-8')
        inputs.update({name:hashlib.sha256(data).hexdigest() for name, data in generated.items()})
        archive.writestr('build-inputs.json', json.dumps(inputs))
        if len(archive.namelist()) != len(set(archive.namelist())):
            raise RuntimeError('Duplicate paths in Windows build source archive')


class BuildJob:
    def __init__(self, archive, token):
        self.id = uuid.uuid4().hex
        self.archive = Path(archive)
        self.token = token
        self.claimed = False
        self.result = self.archive.with_name('result.zip')
        self.done = threading.Event()
        self.released = threading.Event()
        self.release_error = None
        self.messages = []
        self.lock = threading.Lock()


def handler_for(job):
    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *args):
            pass  # Never put authentication headers or request paths in logs.

        def authorized(self):
            if not hmac.compare_digest(self.headers.get('X-Fsync-Token', ''), job.token):
                self.send_error(403)
                return False
            return True

        def respond(self, content, kind='application/json'):
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if not self.authorized():
                return
            if self.path == '/job':
                with job.lock:
                    payload = {} if job.claimed else {'id': job.id}
                    job.claimed = True
                self.respond(json.dumps(payload).encode())
            elif self.path == f'/source/{job.id}':
                self.send_response(200)
                self.send_header('Content-Length', str(job.archive.stat().st_size))
                self.end_headers()
                with job.archive.open('rb') as stream:
                    shutil.copyfileobj(stream, self.wfile)
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.authorized():
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
            except ValueError:
                self.send_error(400)
                return
            if self.path == f'/released/{job.id}' and 0 < length < 65536:
                try:
                    payload = json.loads(self.rfile.read(length).decode('utf-8-sig'))
                except (UnicodeDecodeError, ValueError):
                    self.send_error(400)
                    return
                if (not isinstance(payload, dict) or 'error' not in payload or
                        (payload['error'] is not None and not isinstance(payload['error'], str))):
                    self.send_error(400)
                    return
                job.release_error = payload['error']
                self.respond(b'{}')
                job.released.set()
            elif self.path == f'/status/{job.id}' and 0 < length < 65536:
                try:
                    payload = json.loads(self.rfile.read(length))
                except (UnicodeDecodeError, ValueError):
                    self.send_error(400)
                    return
                if not isinstance(payload, dict):
                    self.send_error(400)
                    return
                with job.lock:
                    job.messages.append(f'{payload.get("message", "")} [{payload.get("os", "")}]')
                self.respond(b'{}')
            elif self.path == f'/result/{job.id}' and 0 < length <= 1024 ** 3:
                partial = job.result.with_suffix('.partial')
                with partial.open('wb') as stream:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ConnectionError('Incomplete result upload')
                        stream.write(chunk)
                        remaining -= len(chunk)
                partial.replace(job.result)
                self.respond(b'{}')
                job.done.set()
            else:
                self.send_error(400)
    return Handler


def unpack_result(archive, destination):
    destination = Path(destination)
    if destination.is_symlink() or (destination.exists() and (not destination.is_dir() or any(destination.iterdir()))):
        raise RuntimeError('Windows result destination must be an empty directory; refusing stale artifacts.')
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zipped:
        allowed = {'EGOChecker.exe', 'build.log', 'stdout.log', 'stderr.log', 'build-manifest.json', 'result.json',
                   'FFmpeg-LICENSE.txt', 'build-timings.json'}
        if len(zipped.namelist()) != len(set(zipped.namelist())):
            raise RuntimeError('Duplicate files in Windows build result.')
        if not set(zipped.namelist()).issubset(allowed):
            raise RuntimeError('Unexpected files in Windows build result.')
        if not {'result.json', 'build.log'}.issubset(zipped.namelist()):
            raise RuntimeError('Missing Windows build result evidence.')
        result = json.loads(zipped.read('result.json').decode('utf-8-sig'))
        if not isinstance(result, dict) or type(result.get('exit_code')) is not int:
            raise RuntimeError('Invalid Windows build result status.')
        if result['exit_code'] == 0 and not {'EGOChecker.exe', 'build-manifest.json'}.issubset(zipped.namelist()):
            raise RuntimeError('Missing successful Windows build payload.')
        zipped.extractall(destination)
    if result['exit_code'] != 0:
        raise RuntimeError(f'Windows build failed; see {destination / "build.log"}')
    executable = destination / 'EGOChecker.exe'
    manifest = json.loads((destination / 'build-manifest.json').read_text(encoding='utf-8-sig'))
    with executable.open('rb') as stream:
        if stream.read(2) != b'MZ':
            raise RuntimeError('Result is not a Windows executable.')
    if digest(executable) != manifest['sha256']:
        raise RuntimeError('Returned executable checksum mismatch.')
    return executable


def publish_result(archive, staging, output_root, identity=None):
    """验证VM平面回包，发布固定目录及包含该目录的Windows ZIP。"""
    executable = unpack_result(archive, staging)
    if identity is not None:
        manifest = json.loads((Path(staging)/'build-manifest.json').read_text(encoding='utf-8-sig'))
        if manifest.get('release') != identity:
            raise RuntimeError('VM 返回发布身份与本轮不一致')
    from tools.build.identity import capture, archive_name
    identity = identity or capture(ROOT, 'EGOChecker')
    publish_directory(staging, output_root, 'windows', documents_root=ROOT / 'docs',
                      identity=identity, expand=False)
    return Path(output_root)/archive_name(identity, 'win_x64')


def build(args):
    timing = BuildTiming('windows', ROOT / 'build/windows/build-timings.json')
    status = 1
    try:
        clean_legacy_outputs(ROOT / 'install')
        build_job(args, timing)
        status = 0
    finally:
        timing.finish(status)


def build_job(args, timing):
    from tools.build.identity import capture, verify
    identity = capture(ROOT, 'EGOChecker')
    timing.data['release'] = identity
    config = load_config()
    run = STATE / 'runs' / (time.strftime('%Y%m%d-%H%M%S') + '-' + ROOT.name + '-' + uuid.uuid4().hex[:8])
    run.mkdir(parents=True)
    archive = run / 'source.zip'
    job = BuildJob(archive, config['token'])
    source_archive(archive, job.id, identity)
    timing.data['source_sha256'] = digest(archive)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', config['port']), handler_for(job))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        start_vm(config)
        deadline = time.monotonic() + args.timeout
        printed = 0
        last_status = 0
        while not job.done.wait(2):
            assert_vm_alive(STATE)
            with job.lock:
                messages = job.messages[printed:]
                printed = len(job.messages)
            for message in messages:
                print(message, flush=True)
            if job.claimed and not config['installed']:
                config['installed'] = True
                save_config(config)
            if time.monotonic() > deadline:
                raise RuntimeError('Timed out waiting for Windows. Check VNC, qemu.log and C:\\FsyncBuild\\bootstrap.log.')
            if time.monotonic() - last_status > 45:
                print('Waiting for Windows installation/build...' if not job.claimed else 'Windows build running...', flush=True)
                last_status = time.monotonic()
        staging = run / 'output'
        with zipfile.ZipFile(job.result) as zipped:
            if 'build-timings.json' in zipped.namelist():
                native = validate_native_timing(
                    json.loads(zipped.read('build-timings.json').decode('utf-8-sig')), job.id)
                timing.data['native_build'] = native
                timing.data['test_seconds'] = native.get('test_seconds')
                timing.data['test_modules'] = native.get('test_modules') or {}
                result = json.loads(zipped.read('result.json').decode('utf-8-sig'))
                if result.get('exit_code') == 0 and native['exit_code'] != 0:
                    raise RuntimeError('Windows build and timing exit codes disagree')
            elif json.loads(zipped.read('result.json').decode('utf-8-sig')).get('exit_code') == 0:
                raise RuntimeError('Successful Windows build has no timing evidence')
        # Publish only a verified successful result; older artifacts survive failures.
        verify(ROOT, identity)
        executable = publish_result(job.result, staging, ROOT / 'install', identity)
        print(f'Windows 交付压缩包已核验: {executable}', flush=True)
    finally:
        finish_build(STATE, job, server, qmp, sys.exc_info()[1])
    mark_verified(run, 'EGOChecker')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare = commands.add_parser('setup', help='Install local QEMU and prepare a Windows 10 evaluation VM')
    prepare.add_argument('--iso', help='Use an existing ISO instead of the official evaluation download')
    prepare.add_argument('--sha256', help='Expected SHA256 when supplying your own ISO')
    compile_command = commands.add_parser('build', help='Start VM, submit build, validate and collect the EXE')
    compile_command.add_argument('--timeout', type=int, default=5400)
    commands.add_parser('start')
    commands.add_parser('status')
    commands.add_parser('stop', help='Request a graceful guest shutdown')
    screenshot = commands.add_parser('screenshot')
    screenshot.add_argument('path')
    args = parser.parse_args()
    configure_environment()
    try:
        if args.command == 'setup':
            STATE.mkdir(mode=0o700, exist_ok=True)
            STATE.chmod(0o700)
            DOWNLOADS.mkdir(exist_ok=True)
        elif not STATE.is_dir():
            raise RuntimeError(f'Shared Windows VM is missing: {STATE}')
        if args.command == 'status':
            config = load_config()
            print('VM state:', STATE)
            print('running' if running() else 'stopped')
            print(config.get('target', 'Windows VM'), 'worker configured:', config['installed'])
            return
        if args.command == 'screenshot':
            qmp('screendump', {'filename': str(Path(args.path).resolve())})
            return
        with vm_operation_lock(STATE):
            if args.command == 'stop':
                shutdown_vm(STATE, qmp)
                print('Windows stopped; disk and cache maintenance completed.')
            elif args.command == 'setup':
                setup(args)
            elif args.command == 'start':
                start_vm(load_config())
            else:
                build(args)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Error: {error}\n')


if __name__ == '__main__':
    main()
