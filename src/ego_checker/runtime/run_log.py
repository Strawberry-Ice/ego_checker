"""Persistent, line-buffered analysis run logs."""

from datetime import datetime
from contextlib import contextmanager
import faulthandler
import json
import math
import os
from pathlib import Path
import platform
import sys
import threading
import traceback
from time import monotonic, perf_counter

from ego_checker.runtime.paths import application_directory


# 一段分析在没有任何新日志输出后，容忍多久再认定“停滞”。停滞时把全部线程的
# Python 栈写进本次分析日志，用于定位卡在哪个调用（如源盘文件读取）。该机制只
# 观测、不改变分析行为，也不能替代正常的阶段日志。
STALL_DUMP_SECONDS = 120.0
STALL_POLL_SECONDS = 5.0
STALL_MAX_DUMPS = 3
STALL_DUMP_ENV = "EGO_ANALYSIS_STALL_SECONDS"


def stall_threshold_seconds() -> float:
    """读取停滞阈值；非法或非正数时回退默认值。"""
    raw = os.environ.get(STALL_DUMP_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return STALL_DUMP_SECONDS
    if not math.isfinite(value) or value <= 0:
        return STALL_DUMP_SECONDS
    return value


def tool_directory() -> Path:
    """Return the persistent directory containing the source tool or frozen EXE."""
    return (Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else application_directory())


class RunLogWriter:
    """Append analysis messages to one UTF-8 log and flush every message."""

    _fault_owner = None

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stream = self.path.open("x", encoding="utf-8-sig", buffering=1)
        self._fault_handler_enabled = False
        self._last_activity = monotonic()

    @property
    def last_activity(self) -> float:
        """上一次真正写入分析日志的单调时间，供停滞看门狗判断。"""
        return self._last_activity

    @classmethod
    def create(cls, now=None):
        """Create a collision-safe log below the tool's ``log`` directory."""
        created_at = now or datetime.now()
        stem = f"analysis_{created_at:%Y%m%d_%H%M%S_%f}"
        # ``application_directory`` points at PyInstaller's temporary _MEIPASS
        # directory in a frozen build.  User-visible logs must instead live next
        # to the executable so they survive process exit.
        log_dir = tool_directory() / "log"
        for suffix in range(1000):
            name = f"{stem}.log" if suffix == 0 else f"{stem}_{suffix}.log"
            try:
                return cls(log_dir / name)
            except FileExistsError:
                continue
        raise FileExistsError(f"无法创建唯一运行日志: {log_dir / (stem + '.log')}")

    def write(self, message) -> None:
        """Write all lines with a local timestamp and make them durable to Python."""
        text = str(message)
        lines = text.splitlines() or [""]
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        with self._lock:
            if self._stream.closed:
                raise ValueError(f"运行日志已经关闭: {self.path}")
            for line in lines:
                self._stream.write(f"[{timestamp}] {line}\n")
            self._stream.flush()
            self._last_activity = monotonic()

    def dump_thread_stacks(self, silent_seconds: float, attempt: int) -> bool:
        """停滞告警：把全部线程的 Python 栈写入本日志；自身异常不外抛。

        写入前尽量取得写锁以免与正常日志交错；若锁被持有（例如另一线程正阻塞
        在磁盘写入上），仍然尽力 dump，因为那本身就是需要记录的证据。
        """
        acquired = self._lock.acquire(timeout=5)
        try:
            if self._stream.closed:
                return False
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            self._stream.write(
                f"[{timestamp}] [停滞告警] 分析日志已连续 {silent_seconds:.0f} 秒"
                f"无新输出，写入全部线程栈（第 {attempt} 次）；"
                f"暂停等待或大文件读取也会触发，请以栈内容为准\n")
            self._stream.flush()
            faulthandler.dump_traceback(file=self._stream, all_threads=True)
            self._stream.flush()
            return True
        except Exception:  # noqa: BLE001 - 诊断输出失败不能影响分析
            return False
        finally:
            if acquired:
                self._lock.release()

    def write_runtime_header(self) -> None:
        """Record process identity before importing or constructing the GUI."""
        from ego_checker.runtime.version import APP_VERSION, BUILD_DATE

        mode = "打包程序" if getattr(sys, "frozen", False) else "源码运行"
        self.write("=" * 72)
        self.write("[工具启动] 数采分析工具")
        self.write(f"应用版本: {APP_VERSION}，构建日期: {BUILD_DATE}，运行模式: {mode}")
        from ego_checker.runtime.parallel_diagnostics import DIAGNOSTIC_REVISION
        self.write(f"并发诊断版本: {DIAGNOSTIC_REVISION}")
        self.write(f"进程: PID={os.getpid()}，主线程={threading.current_thread().name}")
        self.write(f"操作系统: {platform.platform()}，架构: {platform.machine()}")
        self.write(f"Python: {platform.python_version()} ({sys.executable})")
        self.write(f"工具目录: {tool_directory()}")
        self.write(f"工作目录: {Path.cwd()}")
        self.write(f"启动参数: {sys.argv!r}")
        self.write(f"日志文件: {self.path}")

    def enable_fault_handler(self) -> None:
        """Ask Python to dump fatal native/Python thread stacks into this log."""
        with self._lock:
            faulthandler.enable(file=self._stream, all_threads=True)
            self._fault_handler_enabled = True
            RunLogWriter._fault_owner = self
            self._stream.flush()

    def close(self) -> None:
        with self._lock:
            if self._fault_handler_enabled and RunLogWriter._fault_owner is self:
                faulthandler.disable()
                RunLogWriter._fault_owner = None
                self._fault_handler_enabled = False
            if not self._stream.closed:
                try:
                    self._stream.flush()
                finally:
                    self._stream.close()


class _StallWatchdog(threading.Thread):
    """Watch one analysis log; dump all thread stacks when it goes silent.

    A dump is written once per silence episode and repeated at most
    ``max_dumps`` times while the same silence continues. Any new log line
    re-arms the episode, so normal slow steps never accumulate dumps.
    """

    def __init__(self, writer: RunLogWriter, *, threshold: float,
                 poll: float = STALL_POLL_SECONDS,
                 max_dumps: int = STALL_MAX_DUMPS, notify=None):
        super().__init__(name="analysis-stall-watchdog", daemon=True)
        self._writer = writer
        self._threshold = max(0.01, float(threshold))
        self._poll = max(0.01, min(float(poll), self._threshold))
        self._max_dumps = max(1, int(max_dumps))
        self._notify = notify
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        marker = self._writer.last_activity
        attempts = 0
        while not self._stop_event.wait(self._poll):
            last = self._writer.last_activity
            if last != marker:
                marker, attempts = last, 0
                continue
            silent = monotonic() - last
            if silent < self._threshold or attempts >= self._max_dumps:
                continue
            attempts += 1
            if self._writer.dump_thread_stacks(silent, attempts) and self._notify:
                try:
                    self._notify(
                        f"[停滞告警] 已连续 {silent:.0f} 秒无分析进度，"
                        f"全部线程栈已写入本次分析日志（第 {attempts} 次）")
                except Exception:  # noqa: BLE001 - 通知失败不影响分析
                    pass


class AnalysisRunLog:
    """One analysis owns one file; no process-wide stdout redirection or hooks."""

    def __init__(self, *, emit=None):
        self.emit = emit
        self.writer = None
        self.path = None
        self._watchdog = None
        self.outcome = 'FAILED'

    def __enter__(self):
        self.started = perf_counter()
        self.writer = RunLogWriter.create()
        self.path = self.writer.path
        try:
            self.writer.write_runtime_header()
            self.write(f'[分析开始] 本次分析日志: {self.path}')
            self._start_watchdog()
        except BaseException:
            self._stop_watchdog()
            self.writer.close()
            raise
        return self

    def _start_watchdog(self) -> None:
        """Start stall detection; a failure here must not abort the analysis."""
        try:
            watchdog = _StallWatchdog(
                self.writer, threshold=stall_threshold_seconds(),
                notify=self.emit)
            watchdog.start()
        except Exception as exc:  # noqa: BLE001 - 诊断线程属辅助能力
            self.write(f'[停滞告警] 看门狗启动失败：{exc}')
            return
        self._watchdog = watchdog

    def _stop_watchdog(self) -> None:
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is None:
            return
        try:
            watchdog.stop()
            watchdog.join(timeout=max(5.0, STALL_POLL_SECONDS))
        except Exception:  # noqa: BLE001 - 退出阶段不因诊断线程报错
            pass

    def write(self, message):
        self.writer.write(message)
        if self.emit is not None:
            self.emit(message)

    def display(self, message):
        """Persist CLI output even when the GUI-subsystem EXE has no stdout."""
        self.write(message)
        if sys.stdout is not None:
            print(message)

    def configuration(self, root, out, params, options=None):
        self.write(f'数据根目录: {Path(root).absolute()}')
        self.write(f'输出目录: {Path(out).absolute() if out is not None else "未指定（仅分析）"}')
        visible = lambda values: {k:v for k,v in values.items() if not k.startswith('_')}
        self.write('[分析配置] ' + json.dumps(dict(params=visible(params), options=visible(options or {})),
            ensure_ascii=False, sort_keys=True, default=str))

    @contextmanager
    def stage(self, name):
        started = perf_counter()
        self.write(f'[阶段开始] {name}')
        try:
            yield
        except BaseException:
            self.write(f'[阶段异常] {name}，耗时 {perf_counter()-started:.3f} 秒')
            raise
        else:
            self.write(f'[阶段完成] {name}，耗时 {perf_counter()-started:.3f} 秒')

    def __exit__(self, exc_type, exc, tb):
        from ego_checker.runtime.control import AnalysisStopped
        self._stop_watchdog()
        try:
            if exc_type is not None:
                if isinstance(exc, (AnalysisStopped, KeyboardInterrupt)):
                    self.outcome = 'STOPPED'
                elif isinstance(exc, TimeoutError):
                    self.outcome = 'TIMEOUT'
                self.write('[分析异常]\n' + ''.join(traceback.format_exception(exc_type, exc, tb)))
            self.write(f'[分析结束] 状态={self.outcome}，总耗时 {perf_counter()-self.started:.3f} 秒')
        finally:
            self.writer.close()


def install_python_exception_logging(writer: RunLogWriter):
    """Install hooks for uncaught main-thread, worker-thread and unraisable errors."""
    original_sys_hook = sys.excepthook
    original_thread_hook = threading.excepthook
    original_unraisable_hook = sys.unraisablehook

    def persist(label, detail):
        try:
            writer.write(f"[{label}]\n{detail}")
        except Exception:
            pass

    def sys_hook(exc_type, exc_value, exc_traceback):
        persist("未捕获Python异常", "".join(traceback.format_exception(
            exc_type, exc_value, exc_traceback)))
        original_sys_hook(exc_type, exc_value, exc_traceback)

    def thread_hook(args):
        detail = (f"线程: {args.thread.name if args.thread else '-'}\n"
                  + "".join(traceback.format_exception(
                      args.exc_type, args.exc_value, args.exc_traceback)))
        persist("未捕获线程异常", detail)
        original_thread_hook(args)

    def unraisable_hook(args):
        detail = (f"对象: {args.object!r}\n"
                  + (f"说明: {args.err_msg}\n" if args.err_msg else "")
                  + "".join(traceback.format_exception(
                      args.exc_type, args.exc_value, args.exc_traceback)))
        persist("无法传播的Python异常", detail)
        original_unraisable_hook(args)

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook
    sys.unraisablehook = unraisable_hook
    return original_sys_hook, original_thread_hook, original_unraisable_hook


def restore_python_exception_logging(original_hooks) -> None:
    """Restore the process-wide hooks replaced for one GUI lifetime."""
    if original_hooks is None:
        return
    sys.excepthook, threading.excepthook, sys.unraisablehook = original_hooks


__all__ = [
    "RunLogWriter", "AnalysisRunLog", "install_python_exception_logging",
    "restore_python_exception_logging", "tool_directory",
]
