"""Bounded Part workers, ordered delivery and explicit process ownership."""
import ctypes
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import pickle
import shutil
import tempfile
import time
import traceback
import uuid

from ego_checker.data import crypto
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.runtime.parallel_diagnostics import (
    WorkerJournal, control_snapshot, diagnostic_message, error_details,
    process_snapshot, runtime_snapshot,
)
from ego_checker.runtime.worker_group import WorkerGroup, start_worker_group

MIB = 1024 * 1024
ANALYSIS_WORKER_CHOICES = (0, 1, 2, 4, 6, 8)
MEMORY_RESERVE_BYTES = 512 * MIB
# Conservative startup budget, not a throughput or memory estimate. A single
# indivisible large Part cannot amortize spawning workers for tiny neighbours.
AUTO_WORK_BYTES_PER_PROCESS = 64 * MIB


class AnalysisWorkerError(RuntimeError):
    """A lost worker or invalid IPC response; never classify as valid input."""


def available_memory():
    """Available physical memory, or None when the OS cannot report it."""
    try:
        if os.name == 'nt':
            class MemoryStatus(ctypes.Structure):
                _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in (
                        'total', 'available', 'page_total', 'page_available',
                        'virtual_total', 'virtual_available', 'extended')]
            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return status.available
        else:
            with open('/proc/meminfo', encoding='ascii') as stream:
                for line in stream:
                    if line.startswith('MemAvailable:'):
                        return int(line.split()[1]) * 1024
    except (OSError, ValueError, AttributeError):
        pass
    return None


def available_commit_memory():
    """Windows commit headroom; None where the OS does not expose it here."""
    if os.name != 'nt':
        return None
    try:
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in (
                    'total', 'available', 'page_total', 'page_available',
                    'virtual_total', 'virtual_available', 'extended')]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.page_available
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _source_bytes(part):
    paths = list(part.get('imu', []))
    paths.extend(path for files in part.get('cameras', {}).values() for path in files)
    paths.extend(path for files in part.get('extra', {}).values() for path in files)
    paths.extend(part.get('mcaps', []))
    if part.get('mcap'):
        paths.append(part['mcap'])
    total = 0
    for path in {Path(p) for p in paths}:
        try:
            total += path.stat().st_size
        except OSError:
            pass  # The actual reader reports missing/unreadable source files.
    return total


def worker_plan(parts, options, *, compact=True, memory=None):
    requested = options.get('analysis_workers', 0)
    if type(requested) is not int or requested not in ANALYSIS_WORKER_CHOICES:
        raise ValueError('分析进程数必须为 0（自动）、1、2、4、6 或 8')
    sizes = [_source_bytes(part) for part in parts]
    estimate = max(768 * MIB, max(sizes, default=0) * 8 + 256 * MIB)
    if not compact:
        return 1, estimate, '帧截取或关闭流式释放，使用串行分析'
    if len(parts) < 2 or requested == 1:
        return 1, estimate, '单段或指定串行'
    workload_reason = ''
    auto_limit = max(ANALYSIS_WORKER_CHOICES)
    if not requested:
        total = sum(sizes)
        distributable = sum(min(size, AUTO_WORK_BYTES_PER_PROCESS) for size in sizes)
        auto_limit = max(1, distributable // AUTO_WORK_BYTES_PER_PROCESS)
        workload_reason = (f'自动工作量限制（输入={total / MIB:.2f}MiB，'
                           f'可分摊预算={distributable / MIB:.2f}MiB，'
                           f'每进程启动预算={AUTO_WORK_BYTES_PER_PROCESS // MIB}MiB）')
        if auto_limit < 2:
            return 1, estimate, workload_reason + '；小数据或工作量集中于单段，使用串行避免进程启动开销'
    cores = os.cpu_count() or 1
    count = min(requested or min(max(ANALYSIS_WORKER_CHOICES), auto_limit), cores, len(parts))
    available = available_memory() if memory is None else memory
    if available is None:
        return 1, estimate, '无法确认可用内存，使用串行'
    count = min(count, max(1, (available - MEMORY_RESERVE_BYTES) // estimate))
    commit_available = available_commit_memory()
    if commit_available is not None:
        count = min(count, max(1, (commit_available - MEMORY_RESERVE_BYTES) // estimate))
    return count, estimate, ((workload_reason + '；' if workload_reason else '') +
                             f'按核心数、任务数和可用内存限制并发（核心数={cores}，'
                             f'任务数={len(parts)}，可用内存={available // MIB}MiB，'
                             f'系统预留={MEMORY_RESERVE_BYTES // MIB}MiB，'
                             + (f'可用提交额度={commit_available // MIB}MiB）'
                                if commit_available is not None else '）'))


def _worker_main(connection, paused, stopped, diagnostic_path=None):
    """Only this module and analysis code are imported in child processes."""
    journal = WorkerJournal(diagnostic_path)
    index, part = None, None
    phase, last_source_log, checkpoints = 'startup', None, 0
    control_failure = None

    def diagnose(event, **fields):
        message = diagnostic_message(event, **process_snapshot(), phase=phase,
            task_index=index, part=part.get('name') if part else None,
            part_path=part.get('path') if part else None, checkpoints=checkpoints,
            journal_error=journal.error, **fields)
        journal.write(message)
        connection.send(('diagnostic', index, (os.getpid(), message)))

    def event_call(name, event, operation, *args):
        nonlocal control_failure
        try:
            return getattr(event, operation)(*args)
        except OSError as exc:
            control_failure = exc
            # The original exception and failing operation survive even when IPC fails.
            message = diagnostic_message('control_error', **process_snapshot(), phase=phase,
                task_index=index, part=part.get('name') if part else None,
                operation=f'{name}.{operation}', checkpoints=checkpoints,
                last_source_log=last_source_log, error=error_details(exc),
                controls=control_snapshot(paused, stopped), traceback=traceback.format_exc())
            journal.write(message)
            try:
                connection.send(('diagnostic', index, (os.getpid(), message)))
            except (OSError, EOFError):
                pass
            raise

    def checkpoint():
        nonlocal checkpoints
        checkpoints += 1
        while event_call('paused', paused, 'is_set') and not event_call('stopped', stopped, 'is_set'):
            event_call('stopped', stopped, 'wait', 0.1)
        if event_call('stopped', stopped, 'is_set'):
            raise AnalysisStopped()

    def analysis_log(message):
        nonlocal last_source_log
        last_source_log = str(message)
        journal.write(message)
        connection.send(('log', index, message))

    try:
        diagnose('worker_started', runtime=runtime_snapshot(),
                 controls=control_snapshot(paused, stopped), diagnostic_path=diagnostic_path)
        start_worker_group()
        from ego_checker.app import analyzer
        from ego_checker.domain.models import PartResult
        frequency_cache = {}
        phase = 'idle'
        diagnose('worker_ready', controls=control_snapshot(paused, stopped))
        while not event_call('stopped', stopped, 'is_set'):
            job = connection.recv()
            if job is None:
                break
            index, part, options = job
            source_plan = options.pop('_source_plan', {})
            cache = options.pop('_worker_cache', None)
            if cache is not None:
                cache_dir, budget = cache
                crypto.configure_cache(cache_dir, budget=budget)
            crypto.set_read_progress(analysis_log)
            options['_frequency_cache'] = frequency_cache
            phase, last_source_log, checkpoints = 'task_start', None, 0
            diagnose('task_started', controls=control_snapshot(paused, stopped))
            options['_read_checkpoint'] = checkpoint
            options['_analysis_log'] = analysis_log
            try:
                checkpoint()
                phase = 'analyze_part'
                try:
                    with crypto.use_part_source_plan(part, source_plan):
                        result = analyzer.analyze_part(part, options)
                    if control_failure is not None:
                        raise control_failure
                    phase = 'extract_boundary_samples'
                    analyzer.extract_boundary_samples(result, boundary_only=bool(result.error))
                except (AnalysisStopped, MemoryError):
                    raise
                except Exception as exc:
                    if control_failure is not None:
                        raise
                    analysis_log('[分段异常]\n' + traceback.format_exc())
                    result = PartResult(name=part['name'], path=part['path'],
                                        multi_device=bool(part.get('_multi_device')),
                                        session_info=part.get('session_info', {}))
                    result.error = '分析异常: ' + str(exc)
                phase = 'release_part_data'
                checkpoint()
                # Send the entire object graph so EdgeQuery.event aliases survive.
                analyzer.release_part_data(result)
                phase = 'send_result'
                diagnose('result_sending', result_error=result.error)
                connection.send(('result', index, result))
                phase = 'idle'
                diagnose('task_finished')
            except AnalysisStopped:
                diagnose('worker_stopped')
                connection.send(('stopped', index, None))
                break
            except MemoryError:
                diagnose('worker_memory_error', traceback=traceback.format_exc())
                connection.send(('memory_error', index, None))
                break
    except (EOFError, BrokenPipeError, ConnectionResetError):
        journal.write(diagnostic_message('parent_disconnected', **process_snapshot(),
            phase=phase, task_index=index, traceback=traceback.format_exc()))
    except BaseException as exc:
        message = diagnostic_message('worker_fatal', **process_snapshot(), phase=phase,
            task_index=index, part=part.get('name') if part else None,
            part_path=part.get('path') if part else None, last_source_log=last_source_log,
            error=error_details(exc), controls=control_snapshot(paused, stopped),
            traceback=traceback.format_exc())
        journal.write(message)
        try:
            connection.send(('fatal', index, (os.getpid(), message)))
        except (OSError, EOFError):
            pass
        raise
    finally:
        crypto.cleanup_cache()
        journal.write(diagnostic_message('worker_exit', **process_snapshot(), phase=phase,
                                         task_index=index))
        connection.close()
        journal.close()


class PartAnalyzer:
    """At most workers jobs exist, including completed out-of-order results."""

    def __init__(self, parts, options, *, analyze, compact=True, checkpoint=None, log=None,
                 diagnostic_log=None, part_started=None, part_ready=None):
        self.parts = parts
        self.options = dict(options or {})
        self.analyze = analyze
        self.checkpoint = checkpoint
        self.log = log
        self.part_started = part_started
        self.part_ready = part_ready
        log_owner = getattr(log, '__self__', None)
        diagnostic_log = (diagnostic_log or getattr(log_owner, 'path', None)
                          or getattr(log_owner, 'log_path', None))
        self._diagnostic_log = Path(diagnostic_log) if diagnostic_log else None
        self._run_id = uuid.uuid4().hex[:12]
        self.workers, self.estimate, reason = worker_plan(parts, self.options, compact=compact)
        self.timeout = float(self.options.get('analysis_timeout_s', 0))
        if not 0 <= self.timeout < float('inf'):
            raise ValueError('分析超时必须为有限的非负秒数，0 表示不限制')
        self.child_options = {k: v for k, v in self.options.items()
                              if k not in ('_read_checkpoint', '_analysis_log', '_frequency_cache')}
        if self.options.get('_media_prevalidated'):
            # The recording-level validation cache belongs to the caller process.
            self.child_options['_defer_media_checks'] = True
        if getattr(analyze, '__module__', '') != 'ego_checker.app.analyzer':
            self.workers, reason = 1, '自定义分析回调使用调用方所在进程'
        if self.workers > 1:
            try:
                pickle.dumps((parts, self.child_options), protocol=5)
            except (TypeError, AttributeError, pickle.PicklingError):
                self.workers, reason = 1, '运行参数无法跨进程传输，使用串行'
        self._slots = []
        self._worker_cache = None
        self._results = {}
        self._submitted = self._consumed = 0
        self._closed = False
        self._pause_started = None
        self._context = multiprocessing.get_context('spawn')
        self._paused = self._context.Event()
        self._stopped = self._context.Event()
        self._reason = reason

    @property
    def worker_pids(self):
        """Process IDs owned by the currently open analysis batch."""
        return tuple(slot['process'].pid for slot in self._slots)

    def _write_log(self, message):
        if self.log:
            try:
                self.log(message)
            except Exception as exc:
                raise AnalysisWorkerError('无法保存分析子进程日志') from exc

    def _diagnose(self, event, **fields):
        self._write_log(diagnostic_message(event, run_id=self._run_id,
            **process_snapshot(), submitted=self._submitted, consumed=self._consumed, **fields))

    def _worker_state(self, slot):
        process = slot['process']
        index = slot['index']
        return dict(pid=process.pid, exitcode=process.exitcode, task_index=index,
                    part=self.parts[index]['name'] if index is not None else None,
                    diagnostic_path=slot['diagnostic_path'], last_event=slot['last_event'])

    def _control(self, event_name, operation):
        try:
            getattr(getattr(self, '_' + event_name), operation)()
        except OSError as exc:
            self._diagnose('parent_control_error', operation=f'{event_name}.{operation}',
                error=error_details(exc), controls=control_snapshot(self._paused, self._stopped),
                traceback=traceback.format_exc())
            raise

    def __enter__(self):
        self._write_log(f'[分析调度] 实际进程数={self.workers}；{self._reason}；'
                        f'每任务内存估算={self.estimate // MIB}MiB；在途任务上限={self.workers}')
        try:
            if self.workers > 1:
                self._diagnose('pool_start', runtime=runtime_snapshot(),
                    controls=control_snapshot(self._paused, self._stopped))
                for ordinal in range(self.workers):
                    parent, child = self._context.Pipe()
                    diagnostic_path = (str(self._diagnostic_log.with_name(
                        f'parallel_{self._diagnostic_log.stem}_{self._run_id}_worker-{ordinal+1}.log'))
                        if self._diagnostic_log else None)
                    process = self._context.Process(target=_worker_main,
                        args=(child, self._paused, self._stopped, diagnostic_path))
                    self._diagnose('spawn_begin', worker=ordinal+1, diagnostic_path=diagnostic_path)
                    started = time.monotonic()
                    try:
                        process.start()
                    except BaseException:
                        self._diagnose('spawn_error', worker=ordinal+1, traceback=traceback.format_exc())
                        parent.close()
                        child.close()
                        raise
                    child.close()
                    slot = dict(process=process, connection=parent, index=None, started=0, group=None,
                                diagnostic_path=diagnostic_path, last_event=None)
                    self._slots.append(slot)
                    slot['group'] = WorkerGroup(process)
                    self._diagnose('spawn_finished', worker=ordinal+1, worker_state=self._worker_state(slot),
                        seconds=time.monotonic()-started, job_handle=slot['group'].handle)
                self._submit()
            return self
        except BaseException:
            try:
                self.close()
            except BaseException as cleanup_error:
                try:
                    self._write_log('[并发启动回收异常]\n' + traceback.format_exc())
                except Exception:
                    pass
            raise

    def pause(self):
        if self._pause_started is None:
            self._pause_started = time.monotonic()
        self._control('paused', 'set')
        self._diagnose('pause_requested')

    def resume(self):
        if self._pause_started is not None:
            duration = time.monotonic() - self._pause_started
            for slot in self._slots:
                slot['started'] += duration
            self._pause_started = None
        self._control('paused', 'clear')
        self._diagnose('resume_requested')

    def stop(self):
        self._control('stopped', 'set')
        self._control('paused', 'clear')

    def _submit(self):
        for slot in self._slots:
            if self._submitted >= len(self.parts) or self._submitted - self._consumed >= self.workers:
                break
            if slot['index'] is not None:
                continue
            # Reduce new admissions under memory pressure; let one task progress.
            available = available_memory()
            commit_available = available_commit_memory()
            low_physical = (available is not None
                            and available < self.estimate + MEMORY_RESERVE_BYTES)
            low_commit = (commit_available is not None
                          and commit_available < self.estimate + MEMORY_RESERVE_BYTES)
            if ((low_physical or low_commit)
                    and any(item['index'] is not None for item in self._slots)):
                break
            index = self._submitted
            self._diagnose('task_submit', worker_pid=slot['process'].pid, task_index=index,
                           part=self.parts[index]['name'], part_path=self.parts[index]['path'],
                           available_memory_bytes=available,
                           available_commit_bytes=commit_available)
            try:
                options = self.child_options
                source_plan = crypto.part_source_plan(self.parts[index])
                if source_plan:
                    options = dict(options, _source_plan=source_plan)
                    if any(entry.state == 'encrypted' for entry in source_plan.values()):
                        if self._worker_cache is None:
                            base, budget = crypto.cache_settings()
                            root = Path(tempfile.gettempdir()) if base is None else base
                            self._worker_cache = root / f'ego_checker_workers_{self._run_id}', budget
                        options['_worker_cache'] = self._worker_cache
                slot['connection'].send((index, self.parts[index], options))
            except (OSError, EOFError) as exc:
                raise AnalysisWorkerError('无法向分析子进程提交任务') from exc
            slot['index'], slot['started'] = index, time.monotonic()
            self._submitted += 1
            if self.part_started is not None:
                self.part_started(index)

    def get(self, index):
        if index != self._consumed or self._closed:
            raise RuntimeError('Part 必须按发现顺序消费，且调度器必须处于运行状态')
        if self.checkpoint:
            self.checkpoint()
        if self._stopped.is_set():
            raise AnalysisStopped()
        if self.workers == 1:
            self._consumed += 1
            part = self.parts[index]
            try:
                return self.analyze(part, self.options)
            finally:
                crypto.release_part_sources(part)
        while index not in self._results:
            if self.checkpoint:
                self.checkpoint()
            if self._stopped.is_set():
                raise AnalysisStopped()
            ready = wait([slot['connection'] for slot in self._slots], timeout=0.1)
            for slot in self._slots:
                process = slot['process']
                if slot['connection'] in ready:
                    try:
                        message = slot['connection'].recv()
                    except (EOFError, OSError, pickle.UnpicklingError) as exc:
                        self._diagnose('ipc_receive_error', worker_state=self._worker_state(slot),
                            error=error_details(exc), traceback=traceback.format_exc(),
                            controls=control_snapshot(self._paused, self._stopped))
                        raise AnalysisWorkerError(f'分析子进程通信中断（PID={process.pid}，'
                            f'退出码={process.exitcode}，诊断日志={slot["diagnostic_path"]}）') from exc
                    if not isinstance(message, tuple) or len(message) != 3:
                        raise AnalysisWorkerError('分析子进程返回的消息格式无效')
                    kind, received, value = message
                    if kind in ('diagnostic', 'fatal'):
                        if (not isinstance(value, tuple) or len(value) != 2
                                or value[0] != process.pid or not isinstance(value[1], str)
                                or (received is not None and (type(received) is not int
                                    or not 0 <= received < self._submitted))):
                            raise AnalysisWorkerError('分析子进程诊断消息身份无效')
                        slot['last_event'] = value[1]
                        self._write_log(value[1])
                        if kind == 'fatal':
                            raise AnalysisWorkerError(f'分析子进程致命异常（PID={process.pid}，'
                                f'诊断日志={slot["diagnostic_path"]}）\n{value[1]}')
                        # Startup/finish diagnostics can precede submission or follow a result.
                        continue
                    if received != slot['index']:
                        raise AnalysisWorkerError('分析子进程返回的 Part 与提交任务不一致')
                    if kind == 'log':
                        self._write_log(f"[{self.parts[received]['name']}] {value}")
                    elif kind == 'result':
                        from ego_checker.domain.models import PartResult
                        if not isinstance(value, PartResult) or value.name != self.parts[received]['name']:
                            raise AnalysisWorkerError('分析子进程返回的结果身份无效')
                        self._results[received] = value
                        self._diagnose('result_received', worker_pid=process.pid,
                            task_index=received, part=value.name, result_error=value.error,
                            seconds=time.monotonic()-slot['started'])
                        if self.part_ready is not None:
                            self.part_ready(received, value)
                        slot['index'] = None
                    elif kind == 'stopped':
                        raise AnalysisStopped()
                    elif kind == 'memory_error':
                        raise MemoryError('分析子进程可用内存不足')
                    else:
                        raise AnalysisWorkerError('无法识别分析子进程响应')
                if process.exitcode is not None:
                    # Drain queued diagnostics, especially a fatal traceback, before reporting exit.
                    if slot['connection'].poll():
                        continue
                    self._diagnose('worker_unexpected_exit', worker_state=self._worker_state(slot))
                    raise AnalysisWorkerError(f'分析子进程异常退出（PID={process.pid}，退出码={process.exitcode}）')
                if (self.timeout and self._pause_started is None and slot['index'] is not None
                        and time.monotonic() - slot['started'] > self.timeout):
                    name = self.parts[slot['index']]['name']
                    self._diagnose('worker_timeout', worker_state=self._worker_state(slot),
                                   timeout_seconds=self.timeout)
                    raise TimeoutError(f'分析 {name} 超过 {self.timeout:g} 秒')
            self._submit()
        result = self._results.pop(index)
        self._consumed += 1
        self._submit()
        if self.options.get('_media_prevalidated'):
            from ego_checker.app.analyzer import _attach_media_checks
            _attach_media_checks(result, self.parts[index], self.options)
        return result

    def close(self):
        if self._closed:
            return
        self._closed = True
        cleanup_errors = []

        def diagnose(event, **fields):
            try:
                self._diagnose(event, **fields)
            except Exception as exc:
                cleanup_errors.append(exc)

        diagnose('pool_closing', workers=[self._worker_state(slot) for slot in self._slots])
        try:
            self.stop()
        except Exception as exc:
            cleanup_errors.append(exc)
        for slot in self._slots:
            try:
                slot['connection'].send(None)
            except (OSError, BrokenPipeError):
                pass
        deadline = time.monotonic() + 2
        for slot in self._slots:
            slot['process'].join(max(0, deadline - time.monotonic()))
        for slot in self._slots:
            # Child journals are authoritative if these pending IPC messages cannot be decoded.
            try:
                while slot['connection'].poll():
                    message = slot['connection'].recv()
                    if (isinstance(message, tuple) and len(message) == 3
                            and message[0] in ('diagnostic', 'fatal')
                            and isinstance(message[2], tuple) and len(message[2]) == 2
                            and message[2][0] == slot['process'].pid):
                        if message[0] == 'fatal':
                            cleanup_errors.append(AnalysisWorkerError(message[2][1]))
                        try:
                            self._write_log(message[2][1])
                        except Exception as exc:
                            cleanup_errors.append(exc)
            except (EOFError, OSError, pickle.UnpicklingError):
                pass
            diagnose('worker_before_reclaim', worker_state=self._worker_state(slot))
        for slot in self._slots:
            if slot['group'] is not None:
                slot['group'].close()
        for slot in self._slots:
            if slot['process'].is_alive():
                diagnose('worker_terminate', worker_state=self._worker_state(slot))
                slot['process'].terminate()
        for slot in self._slots:
            slot['process'].join(2)
            slot['connection'].close()
            if slot['process'].is_alive():
                diagnose('worker_kill', worker_state=self._worker_state(slot))
                slot['process'].kill()
                slot['process'].join(2)
            if slot['process'].is_alive():
                raise AnalysisWorkerError('分析子进程未能安全回收')
            diagnose('worker_reclaimed', worker_state=self._worker_state(slot))
            slot['process'].close()
        self._slots.clear()
        self._results.clear()
        if self._worker_cache is not None:
            directory, _ = self._worker_cache
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError as exc:
                cleanup_errors.append(exc)
                diagnose('worker_cache_cleanup_error', directory=directory, error=error_details(exc))
        diagnose('pool_closed')
        if cleanup_errors:
            raise cleanup_errors[0]

    def __exit__(self, exc_type, exc_value, exc_traceback):
        try:
            self.close()
        except BaseException as cleanup_error:
            if exc_value is not None:
                # Preserve the first failure even if shutdown also fails.
                try:
                    self._write_log('[并发回收异常]\n' + traceback.format_exc())
                except Exception:
                    pass
                raise exc_value.with_traceback(exc_traceback) from cleanup_error
            raise
