"""Qt线程与通用分析任务之间的信号适配。"""
from PySide6.QtCore import QThread, Signal
from ego_checker.app.workflow import AnalysisTask
from ego_checker.app.options import parse_capture_part_limit, parse_oos_group_limit, select_capture_part_indexes


class AnalysisWorker(QThread):
    log = Signal(str)
    # Stage detail, completed work units, total work units (not a zero-based Part index).
    progress = Signal(str, int, int)
    part_counts = Signal(int, int, int, int)
    parts_discovered = Signal(list)
    part_started = Signal(int, str)
    part_updated = Signal(int, object)
    execution_mode = Signal(object)
    # 报告路径：单份为 str，平铺多会话为 list[str]。
    done = Signal(list, str, object)
    failed = Signal(str)
    stopped = Signal()

    def __init__(self, root, out_root, params, options, parent=None, *, log_sink=None):
        super().__init__(parent)
        self._log_sink = log_sink
        self.task = AnalysisTask(root, out_root, params, options,
                                 log=self._emit_log, progress=self.progress.emit,
                                 done=self.done.emit, failed=self.failed.emit,
                                 stopped=self.stopped.emit, part_counts=self.part_counts.emit,
                                 execution_mode=self.execution_mode.emit,
                                 parts_discovered=self.parts_discovered.emit,
                                 part_started=self.part_started.emit,
                                 part_updated=self.part_updated.emit)
        self.task.startup_log_path = getattr(getattr(log_sink, '__self__', None), 'path', None)

    def _emit_log(self, message):
        """Persist in the worker thread before queueing the GUI update."""
        if self._log_sink is not None:
            try:
                self._log_sink(message)
            except Exception as exc:  # noqa: BLE001 - logging must not abort analysis
                self._log_sink = None
                self.log.emit(f"[运行日志写入失败] {exc}")
        self.log.emit(message)

    def pause(self):
        self.task.pause()

    def resume(self):
        self.task.resume()

    def stop(self):
        self.task.stop()

    def is_paused(self):
        return self.task.is_paused()

    def was_stopped(self):
        """Whether the task ended because the user requested a stop."""
        return bool(getattr(self.task, "_pending_stopped", False))

    def run(self):
        self.task.run()
