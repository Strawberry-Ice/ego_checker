"""Shared Windows VM path contract; vendored by independent build repositories.

This module performs no initialization and does not start a VM. Keep the copies
in ego_checker, autotest, egoviewer/tools and openorbbecsdk/scripts/build equal.
"""
import argparse
from contextlib import contextmanager
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
import xml.etree.ElementTree as ET

MIGRATING = '.migration-in-progress'


def _workspace(root):
    manifest = root / 'manifests/default.xml'
    if not (root / 'Makefile').is_file() or not manifest.is_file():
        return False
    try:
        document = ET.parse(manifest).getroot()
    except (OSError, ET.ParseError):
        return False
    return document.tag == 'manifest' and any(
        p.get('name', '').startswith('orbbec_das/egosdk/')
        for p in document.findall('project'))


def resolve_vm_state(project_root, environ=None):
    env = os.environ if environ is None else environ
    if 'WINDOWS_BUILD_VM_DIR' in env:
        raw = env['WINDOWS_BUILD_VM_DIR']
        if not isinstance(raw, str) or not raw.strip():
            raise RuntimeError('WINDOWS_BUILD_VM_DIR must be a nonempty path')
        state = Path(raw).expanduser()
        if not state.is_absolute():
            raise RuntimeError('WINDOWS_BUILD_VM_DIR must be an absolute path')
        state = state.resolve()
    else:
        root = Path(project_root).resolve()
        workspace = next((p for p in (root, *root.parents) if _workspace(p)), None)
        if workspace is None and _workspace(root.parent / 'ego_sdk'):
            workspace = root.parent / 'ego_sdk'
        if workspace is None:
            raise RuntimeError('EgoSDK workspace not found; set WINDOWS_BUILD_VM_DIR '
                               'to the shared ego_sdk/windows_env directory')
        state = (workspace / 'windows_env').resolve()
    if (state / MIGRATING).exists():
        raise RuntimeError(f'Windows VM environment migration is incomplete: {state}')
    return state


def require_vm_state(state, allow_prepared=False):
    state = Path(state)
    if (state / MIGRATING).exists():
        raise RuntimeError(f'Windows VM environment migration is incomplete: {state}')
    required = ('config.json', 'windows.qcow2', 'OVMF_VARS.fd', 'seed.iso')
    if not state.is_dir() or any(not (state / name).is_file() for name in required):
        raise RuntimeError(f'Shared Windows VM is incomplete: {state}; '
                           'prepare or migrate it explicitly before building')
    try:
        config = json.loads((state / 'config.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as error:
        raise RuntimeError(f'Cannot read shared Windows VM config: {type(error).__name__}') from None
    if not isinstance(config, dict):
        raise RuntimeError('Shared Windows VM config must be an object')
    prepared = (allow_prepared and config.get('installed') is False
                and config.get('prepared_by_setup') is True)
    if config.get('installed') is not True and not prepared:
        raise RuntimeError('Shared Windows VM is not installed; existing disks are not reinitialized')
    # Fail before product cleanup/startup, not later with a KeyError after old
    # outputs have already been removed. Never include credential values here.
    if not isinstance(config.get('token'), str) or not config['token'].strip():
        raise RuntimeError('Invalid shared Windows VM config field: token')
    for name, minimum, maximum in (('port', 1, 65535), ('vnc_port', 5900, 65535),
                                    ('cpus', 1, None), ('memory_mb', 1, None)):
        value = config.get(name)
        if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
            raise RuntimeError(f'Invalid shared Windows VM config field: {name}')
    if config['port'] == config['vnc_port']:
        raise RuntimeError('Shared VM worker and VNC ports must differ')
    if prepared:
        iso = config.get('iso')
        if not isinstance(iso, str) or not Path(iso).is_absolute() or not Path(iso).is_file():
            raise RuntimeError('Prepared Windows VM requires an existing absolute ISO path')
    return config


def ensure_vm_disk_idle(state):
    """QMP failure does not prove the guest is stopped; never reopen a live disk."""
    tool = shutil.which('fuser')
    if not tool:
        raise RuntimeError('fuser is required to verify the shared VM disk is not in use')
    result = subprocess.run([tool, str(Path(state) / 'windows.qcow2')],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 1:
        raise RuntimeError('Shared VM disk is open or cannot be verified; check the existing VM/QMP')


@contextmanager
def vm_operation_lock(state, inherited=None):
    """A cache subprocess can share the caller's locked open file description."""
    import fcntl  # Host-only; native Windows path resolution stays portable.
    lock_path = Path(state) / 'operation.lock'
    if lock_path.is_symlink():
        raise RuntimeError('Unsafe shared VM operation lock')
    if inherited is not None:
        try:
            descriptor = int(inherited)
            info = os.fstat(descriptor)
            current = lock_path.stat()
            if (not stat.S_ISREG(info.st_mode)
                    or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
                raise ValueError('different lock')
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError) as error:
            raise RuntimeError('Invalid inherited shared VM lock') from error
        yield descriptor
        # Do not unlock the parent's shared open file description.
    else:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError as error:
            raise RuntimeError('Unsafe shared VM operation lock') from error
        with os.fdopen(descriptor, 'r+b') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError('Unsafe shared VM operation lock')
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another VM setup/build/start is running.') from None
            current = lock_path.lstat()
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise RuntimeError('Shared VM operation lock changed during acquisition')
            yield stream.fileno()


def main():
    parser = argparse.ArgumentParser(description='Resolve/check the shared Windows VM without starting it')
    parser.add_argument('--project-root', type=Path, required=True)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    try:
        state = resolve_vm_state(args.project_root)
        if args.check:
            require_vm_state(state)
        print(state)
    except (OSError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
