"""Read-only process/handle snapshots and durable per-worker diagnostics."""
import ctypes
from datetime import datetime
from functools import lru_cache
import json
import os
import platform
from pathlib import Path
import sys
import threading
import time

from ego_checker.runtime.run_log import RunLogWriter

DIAGNOSTIC_REVISION = '20261118.1'


def error_details(exc):
    return dict(type=type(exc).__name__, message=str(exc),
                errno=getattr(exc, 'errno', None), winerror=getattr(exc, 'winerror', None))


@lru_cache(maxsize=1)
def _windows_memory_api():
    from ctypes import wintypes

    class ProcessMemory(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('page_faults', wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                'peak_working_set', 'working_set', 'peak_paged_pool', 'paged_pool',
                'peak_nonpaged_pool', 'nonpaged_pool', 'pagefile', 'peak_pagefile', 'private')]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    query = ctypes.WinDLL('psapi', use_last_error=True).GetProcessMemoryInfo
    query.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessMemory), wintypes.DWORD)
    query.restype = wintypes.BOOL
    return kernel, query, ProcessMemory


def _windows_process_memory(pid):
    kernel, query, memory_type = _windows_memory_api()
    current = pid == os.getpid()
    # PROCESS_QUERY_LIMITED_INFORMATION permits querying process memory on Windows 10/11.
    handle = kernel.GetCurrentProcess() if current else kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        counters = memory_type()
        counters.size = ctypes.sizeof(counters)
        if not query(handle, ctypes.byref(counters), counters.size):
            raise ctypes.WinError(ctypes.get_last_error())
        return dict(working_set=counters.working_set, private=counters.private)
    finally:
        if not current:
            kernel.CloseHandle(handle)


def resident_memory_bytes(worker_pids=()):
    """Sum the current process and analysis workers' resident memory in bytes."""
    total = 0
    try:
        for pid in (os.getpid(), *worker_pids):
            if os.name == 'nt':
                total += _windows_process_memory(pid)['working_set']
            elif sys.platform.startswith('linux'):
                pages = Path(f'/proc/{pid}/statm').read_text(encoding='ascii').split()
                total += int(pages[1]) * os.sysconf('SC_PAGE_SIZE')
            else:
                return None
    except (OSError, ValueError, IndexError):
        return None
    return total


def process_snapshot():
    """Report actual readings; failed/unsupported queries remain explicit."""
    value = dict(pid=os.getpid(), ppid=os.getppid(), thread=threading.current_thread().name,
                 native_thread_id=threading.get_native_id(), monotonic=time.monotonic())
    if os.name != 'nt':
        value['windows_resources'] = 'not applicable'
        return value
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.GetProcessHandleCount.restype = wintypes.BOOL
    count = wintypes.DWORD()
    if api.GetProcessHandleCount(api.GetCurrentProcess(), ctypes.byref(count)):
        value['process_handle_count'] = count.value
    else:
        value['process_handle_count_error'] = ctypes.get_last_error()

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in (
                'physical_total', 'physical_available', 'commit_limit', 'commit_available',
                'virtual_total', 'virtual_available', 'extended')]

    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    api.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
    api.GlobalMemoryStatusEx.restype = wintypes.BOOL
    if api.GlobalMemoryStatusEx(ctypes.byref(memory)):
        value['system_memory_bytes'] = {name: getattr(memory, name) for name in (
            'physical_total', 'physical_available', 'commit_limit', 'commit_available')}
    else:
        value['system_memory_error'] = ctypes.get_last_error()

    try:
        value['process_memory_bytes'] = _windows_process_memory(os.getpid())
    except OSError as exc:
        value['process_memory_error'] = exc.winerror
    return value


def control_snapshot(paused, stopped):
    """Inspect handle metadata without acquiring or changing any semaphore."""
    handles = {}
    api = None
    if os.name == 'nt':
        from ctypes import wintypes
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.GetHandleInformation.restype = wintypes.BOOL
        ntdll = ctypes.WinDLL('ntdll', use_last_error=True)
        ntdll.NtQueryObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                       wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        ntdll.NtQueryObject.restype = wintypes.LONG

        class UnicodeString(ctypes.Structure):
            _fields_ = [('length', ctypes.c_ushort), ('maximum', ctypes.c_ushort),
                        ('buffer', ctypes.c_void_p)]
    for event_name, event in (('paused', paused), ('stopped', stopped)):
        try:
            condition = event._cond
            semaphores = [('flag', event._flag)] + [
                (name, getattr(condition, name)) for name in (
                    '_lock', '_sleeping_count', '_woken_count', '_wait_semaphore')]
            for name, semaphore in semaphores:
                lock = semaphore._semlock
                item = dict(handle=hex(lock.handle), kind=lock.kind, maxvalue=lock.maxvalue)
                if api is not None:
                    flags = wintypes.DWORD()
                    valid = bool(api.GetHandleInformation(lock.handle, ctypes.byref(flags)))
                    item.update(valid=valid, flags=flags.value if valid else None,
                                winerror=None if valid else ctypes.get_last_error())
                    if valid:
                        buffer = ctypes.create_string_buffer(1024)
                        needed = wintypes.ULONG()
                        status = ntdll.NtQueryObject(lock.handle, 2, buffer, len(buffer), ctypes.byref(needed))
                        item['object_type_status'] = status
                        if status >= 0:
                            name_value = UnicodeString.from_buffer(buffer)
                            start = ctypes.addressof(buffer)
                            if (name_value.buffer and name_value.length % ctypes.sizeof(ctypes.c_wchar) == 0
                                    and start <= name_value.buffer
                                    and name_value.buffer + name_value.length <= start + len(buffer)):
                                item['object_type'] = ctypes.wstring_at(name_value.buffer,
                                    name_value.length // ctypes.sizeof(ctypes.c_wchar))
                handles[f'{event_name}.{name}'] = item
        except Exception as exc:
            handles[event_name] = dict(snapshot_error=error_details(exc))
    return handles


def runtime_snapshot():
    from ego_checker.runtime.version import APP_VERSION, BUILD_DATE
    return dict(diagnostic_revision=DIAGNOSTIC_REVISION, version=APP_VERSION,
                build_date=BUILD_DATE, python=sys.version, executable=sys.executable,
                platform=platform.platform(), frozen=bool(getattr(sys, 'frozen', False)),
                argv=sys.argv, extraction_directory=getattr(sys, '_MEIPASS', None),
                bootloader={key: os.environ.get(key) for key in (
                    '_PYI_PARENT_PROCESS_LEVEL', '_PYI_ARCHIVE_FILE', '_PYI_APPLICATION_HOME_DIR')})


def diagnostic_message(event, **fields):
    return '[并发诊断] ' + json.dumps(dict(event=event,
        time=datetime.now().isoformat(timespec='milliseconds'), **fields),
        ensure_ascii=False, default=str, sort_keys=True)


class WorkerJournal:
    """A child writes directly to disk before attempting parent IPC."""

    def __init__(self, path):
        self.writer = None
        self.error = None
        if path is not None:
            try:
                self.writer = RunLogWriter(path)
                self.writer.enable_fault_handler()
            except Exception as exc:
                self.error = error_details(exc)

    def write(self, message):
        if self.writer is not None:
            try:
                self.writer.write(message)
            except Exception as exc:
                self.error = error_details(exc)

    def close(self):
        if self.writer is not None:
            self.writer.close()
