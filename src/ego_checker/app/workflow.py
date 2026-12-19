"""分析、可选媒体后处理和报告发布；由调用方提供进度及结束回调。"""
import collections
import hashlib
import re
import sys
import threading
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import perf_counter
import ego_checker.app.api as fc
import ego_checker.reporting.outputs as rep
import ego_checker.media.video as fe
from ego_checker.reporting.boundaries import collect_boundary_rows
from ego_checker.reporting.columns import result_filter_status
from ego_checker.app.capture_timeline import (
    CaptureTimelineError, CaptureTimelineSpool, reload_camera_timelines,
)
from ego_checker.app.options import parse_capture_part_limit, parse_oos_group_limit, select_capture_part_indexes
from ego_checker.app.parallel import AnalysisWorkerError, PartAnalyzer
from ego_checker.runtime.control import AnalysisStopped as _AnalysisStopped
from ego_checker.runtime.errors import describe_exception, failure_message
from ego_checker.runtime.run_log import AnalysisRunLog
from ego_checker.app.analysis_log import event, part_progress, stage
from ego_checker.app.sei import export_part_sei
from ego_checker.data import crypto


_REPORT_TIME = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}')


def session_report_key(item):
    """录制会话键；PartResult 与 part 字典都可用."""
    info = (item.get('session_info') if isinstance(item, dict) else item.session_info) or {}
    return str(info.get('id') or ''), str(info.get('session_start') or '')


def session_report_label(key):
    """会话显示名：主设备开始时间，缺失时用会话标识尾部."""
    session_id, started = key
    if started:
        return started.replace('T', ' ')
    tail = session_id.split('|')[-1] if session_id else '未识别会话'
    match = _REPORT_TIME.search(tail)
    return match.group(0).replace('T', ' ') if match else tail


def _safe_name(text):
    """报告文件名只能包含文件名允许的字符；路径分隔符等替换为下划线."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(text))
    return cleaned.strip(' .') or '未识别会话'


def session_report_name(key):
    """报告文件名：主设备会话开始时间；同开始时间多会话时追加 uuid 短哈希."""
    # 先去掉时间中的冒号再清洗文件名，避免冒号被替换成下划线。
    label = _safe_name(session_report_label(key).replace(':', '')).replace(' ', '_')
    return f"Ego同步帧测试报告_{label}{_session_suffix(key)}.html"


def _session_suffix(key):
    session_id, _started = key
    if not session_id:
        return ''
    return '_' + hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:8]


def report_done_payload(out_html):
    """交给界面的报告路径：单份为字符串，多会话为路径列表，不做 str(list)。"""
    if isinstance(out_html, (list, tuple)):
        paths = [str(p) for p in out_html]
        return paths[0] if len(paths) == 1 else paths
    return str(out_html)


def report_open_target(html_path):
    """打开报告目标：单份报告打开文件本身，多会话报告打开所在目录。"""
    if isinstance(html_path, (list, tuple)):
        if not html_path:
            return None
        if len(html_path) == 1:
            return Path(html_path[0])
        return Path(html_path[0]).parent
    return Path(html_path) if html_path else None


class AnalysisTask:
    def __init__(self, root, out_root, params, options, *, log, progress, done, failed, stopped,
                 part_counts=None, execution_mode=None, parts_discovered=None,
                 part_started=None, part_updated=None):
        self._emit_log = log
        self._emit_progress = progress
        self._emit_done = done
        self._emit_failed = failed
        self._emit_stopped = stopped
        self._emit_part_counts = part_counts
        self._emit_execution_mode = execution_mode
        self._emit_parts_discovered = parts_discovered
        self._emit_part_started = part_started
        self._emit_part_updated = part_updated
        self.root = root
        self.out_root = out_root
        self.params = params
        self.options = options
        self._pause = threading.Event()   # set=暂停
        self._stop = threading.Event()    # set=停止
        self._pause.clear()
        self._logged_session_warnings = set()
        self._progress_value = 0
        self._current_stage = "准备分析"
        self._analysis_log = None
        self.log_path = None
        self._outcome = 'FAILED'
        self._failure_reported = False
        self._part_batch = None
        self.retryable = False


    def pause(self):
        self._pause.set()
        if self._part_batch is not None:
            self._part_batch.pause()
        self._log('[分析控制] 请求暂停')


    def resume(self):
        self._pause.clear()
        if self._part_batch is not None:
            self._part_batch.resume()
        self._log('[分析控制] 继续分析')


    def stop(self):
        self._stop.set()
        self._pause.clear()               # 解除暂停, 让线程走到停止点
        if self._part_batch is not None:
            self._part_batch.stop()
        self._log('[分析控制] 请求停止')


    def is_paused(self):
        return self._pause.is_set()

    def release_results(self):
        """释放已交给界面的结果引用；界面不再展示该次结果时调用."""
        self._pending_done = None


    def _wait_if_paused(self):
        """在每个工作单元前调用: 暂停时阻塞等待, 停止时抛异常退出."""
        while self._pause.is_set() and not self._stop.is_set():
            self._stop.wait(0.1)
        if self._stop.is_set():
            raise _AnalysisStopped()


    def _log(self, msg):
        if self._analysis_log is not None:
            self._analysis_log.write(msg)
        else:
            self._emit_log(msg)


    def _report_failure(self, exc, prefix=""):
        self._outcome = 'TIMEOUT' if isinstance(exc, TimeoutError) else 'FAILED'
        if self._failure_reported:
            return
        self._failure_reported = True
        # 内存不足多为环境瞬时状态，释放内存后可按原参数重跑。
        self.retryable = isinstance(exc, MemoryError)
        message = failure_message(exc, self._current_stage)
        if prefix:
            message = prefix + "\n" + message
        try:
            self._log(f"[异常] {message}\n{traceback.format_exc()}")
        except Exception:
            # A full disk or a second allocation failure must not suppress the
            # already prepared failure message sent to the UI.
            pass
        self._emit_failed(message)


    @contextmanager
    def _stage(self, name, index, total, *, partial=False):
        """Progress counts completed work, not elapsed time; one stage = 1000 units."""
        started = perf_counter()
        self._current_stage = name
        self._log(f"[阶段开始] {name}")
        last_detail = None

        def progress(detail="", completed=0, count=0):
            nonlocal last_detail
            if detail and (detail, completed, count) != last_detail:
                self._log(f'[阶段进度] {name}：{detail}（{completed}/{count}）')
                last_detail = detail, completed, count
            if not partial:
                # The final unit belongs to successful stage exit, not its last callback.
                fraction = min(999, max(0, int(1000 * completed / count))) if count else 0
                self._progress_value = max(self._progress_value, index * 1000 + fraction)
            title = f"{name}：{detail}" if detail else name
            if count:
                title += f"（{completed}/{count}）"
            if partial:
                title = "已停止，整理部分报告：" + title
            self._emit_progress(title, self._progress_value, total * 1000)
            if not partial:
                self._wait_if_paused()

        try:
            progress()
            yield progress
        except _AnalysisStopped:
            self._log(f"[阶段停止] {name}，耗时 {perf_counter() - started:.3f} 秒")
            raise
        except Exception:
            self._log(f"[阶段异常] {name}，耗时 {perf_counter() - started:.3f} 秒")
            raise
        else:
            self._log(f"[阶段完成] {name}，耗时 {perf_counter() - started:.3f} 秒")
            if not partial:
                self._progress_value = (index + 1) * 1000
                self._emit_progress(f"{name}：完成", self._progress_value, total * 1000)


    def _log_part(self, r):
        """Report analysis progress and execution errors only."""
        part_progress(self._log, r)
        for warning in r.session_info.get("warnings", []):
            key = (str(r.path), warning)
            if key not in self._logged_session_warnings:
                self._log(f"[会话警告] {r.path}：{warning}")
                self._logged_session_warnings.add(key)


    def _export_sei(self, r, sei_out_root):
        """Compatibility entry for callers that export an analyzed Part directly."""
        export_part_sei(r, sei_out_root, self._log)


    def _capture_frames(self, r, cap_root, camera_ts=None):
        """截取本段不同步帧与同步帧组.

        camera_ts 为分段释放前暂存、截取时回读的相机时间轴；未提供时取自
        本段仍在内存中的相机数据（非流式对照口径）。
        """
        if r.error:
            self._log(f"  Part {r.name}: 分析异常，无法截取")
            return
        if camera_ts is None:
            camera_ts = {role: c.timestamps for role, c in r.cameras.items()}
        synced_n = int(self.options.get("synced_groups", 10))
        oos_limit = parse_oos_group_limit(
            self.options.get("oos_group_limit", "ALL"))
        oos_map = {}
        oos_groups = []
        oos_records = 0
        if self.options.get("capture_oos"):
            for role, sr in r.cam_sync.items():
                abnormalities = list(sr.abnormal)
                oos_records += len(abnormalities)
                if abnormalities:
                    oos_map[role] = [a.row_index for a in abnormalities
                                     if a.row_index >= 0]
            # 同一不同步时刻的镜像/多对端记录合并为一组，组内保留各相机帧号；
            # 组数限制在合并后生效。
            oos_groups = fe.make_oos_groups(
                r.cam_sync, camera_ts, max_groups=oos_limit)
        # 同步帧组: 随机截取 synced_n 组
        groups = None
        if self.options.get("capture_synced"):
            groups = fe.make_synced_groups(camera_ts, synced_n)
        self._log(f"  Part {r.name}: 不同步事件 {len(oos_groups)} 组"
                  f"(来源异常记录 {oos_records} 条), "
                  f"同步帧 {len(groups) if groups else 0} 组")
        # 混合结构 (如 D3B SD_MP4) 同时有 MP4 与 depth MCAP，两类源要分别截取；
        # 不能因看到一个 MCAP 就跳过其余 MP4。多设备会话的视频在不同子目录，
        # 通过每路相机的 CSV 源文件精确配对。
        video_by_role = fe.resolve_camera_mp4s(
            {role: c.file for role, c in r.cameras.items() if c.file})
        mcap_roles = {}
        for role, camera in r.cameras.items():
            if camera.file and camera.file.suffix.lower() == ".mcap":
                mcap_roles.setdefault(camera.file, []).append(role)
        # 单个源截取失败不应中断整体分析。
        try:
            if video_by_role:
                fe.capture_part_frames(
                    r.path, cap_root, oos_map, groups, log=self._log,
                    oos_groups=oos_groups, video_by_role=video_by_role,
                    part_name=r.name)
            for mcap_path, source_roles in mcap_roles.items():
                fe.capture_mcap_frames(
                    mcap_path,
                    camera_ts, oos_map, groups, cap_root, log=self._log,
                    oos_groups=oos_groups,
                    role_aliases=fe.mcap_capture_role_aliases(source_roles),
                    part_name=r.name)
            if not video_by_role and not mcap_roles:
                self._log(f"  Part {r.name}: 未找到可截取的 MP4/MCAP 源")
        except (_AnalysisStopped, MemoryError):
            raise
        except Exception as e:  # noqa: BLE001
            self._log(f"  Part {r.name}: 帧截取失败, 已跳过 ({describe_exception(e)})")

    def _capture_timelines(self, result, index, spool):
        """取本段相机时间轴：优先回读暂存，其次按源文件重读；都不可用时返回 None."""
        if spool is not None and index is not None:
            try:
                return spool.load(index, result)
            except CaptureTimelineError as exc:
                self._log(f"[帧截取] {result.name} 暂存不可用：{exc}；改按源文件重读")
        try:
            timelines = reload_camera_timelines(result, checkpoint=self._wait_if_paused)
        except (_AnalysisStopped, MemoryError):
            raise
        except Exception as exc:  # noqa: BLE001 - 可选截图失败不中断分析
            self._log(f"[帧截取] {result.name} 源文件重读失败："
                      f"{describe_exception(exc)}；跳过本段截取")
            return None
        self._log(f"[帧截取] {result.name}: 已按源文件重读相机时间轴")
        return timelines

    def _select_capture_results(self, results):
        """按 options 选出要截取的 Part；首尾必选，中间优先不同步 Part."""
        part_limit = parse_capture_part_limit(
            self.options.get("capture_part_limit", "ALL"))
        indexes = select_capture_part_indexes(results, part_limit)
        return [results[index] for index in indexes]

    def _streamed_triplet(self, previous, current, following):
        """处理中间段的两个跨段方向；失败不中断整体分析."""
        from ego_checker.analysis.context import apply_streamed_triplet
        try:
            apply_streamed_triplet(previous, current, following, self.params)
        except (_AnalysisStopped, MemoryError):
            raise
        except Exception as exc:  # noqa: BLE001
            self._log(f"[跨段异常] 相邻段补偿\n{traceback.format_exc()}")
            result = current[1]
            result.error = (result.error + f" 跨段边界补偿失败: {describe_exception(exc)}").strip()

    def _release_after_compensation(self, result):
        """跨段补偿完成（或该段无需补偿）后释放原始时间戳."""
        fc.compact_part_details(result, clear_retry_state=True,
                                keep_camera_anomalies=bool(self.options.get("capture_oos")))
        if result.error:
            # 异常段不参与补偿；但仍固化各来源自己的首尾记录，避免同段
            # 其它设备的读取失败掩盖可读来源的跨段边界证据。
            if not result.streamed:
                try:
                    fc.extract_boundary_samples(result, boundary_only=True)
                except (_AnalysisStopped, MemoryError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[跨段] 边界证据固化失败: {result.name}: "
                              f"{describe_exception(exc)}")
            fc.release_part_data(result)
            return
        if not result.streamed:
            fc.extract_boundary_samples(result)
        fc.release_part_data(result)

    def _write_reports(self, results, root, out_root, grand,
                       run_notice="", parts=None):
        """仅生成HTML；正常完成与用户停止后的部分报告共用.

        「多次录制平铺」模式下每个录制会话单独出一份报告，文件名带主设备开始时间。
        """
        self._current_stage = "统计分析结果"
        if self.params.get("layout_mode") == "flat":
            return self._write_session_reports(results, root, out_root, grand,
                                               run_notice=run_notice, parts=parts)
        stats = rep.compute_stats(results)
        self._log(f"[统计完成] 已整理 {stats['total']} 个 Part，准备生成报告")

        out_html = rep.unique_path(out_root / rep.REPORT_NAME)
        with self._stage("跨段边界测试", grand - 2, grand, partial=bool(run_notice)) as progress:
            boundary_rows = collect_boundary_rows(
                results, root, self.params, parts=parts,
                checkpoint=None if run_notice else self._wait_if_paused,
                run_notice=run_notice, progress=progress)
            event(self._log, '边界检查完成', count=len(boundary_rows))
        with self._stage("生成合并 HTML 报告", grand - 1, grand, partial=bool(run_notice)):
            rep.generate_html(results, out_html, root, self.params,
                              run_notice=run_notice, boundary_rows=boundary_rows,
                              checkpoint=None if run_notice else self._wait_if_paused)
        self._log(f"HTML 报告已保存: {out_html}")
        return out_html

    def _write_session_reports(self, results, root, out_root, grand,
                               *, run_notice="", parts=None):
        """平铺落盘：按录制会话分组，每组单独生成一份报告."""
        groups = collections.OrderedDict()
        for result in results:
            groups.setdefault(session_report_key(result), []).append(result)
        part_by_session = collections.defaultdict(list)
        for part in parts or []:
            part_by_session[session_report_key(part)].append(part)
        stats = rep.compute_stats(results)
        self._log(f"[统计完成] 已整理 {stats['total']} 个 Part、{len(groups)} 个录制会话，"
                  "准备分别生成报告")
        written = []
        for index, (key, session_results) in enumerate(groups.items(), 1):
            label = session_report_label(key)
            self._log(f"[会话 {index}/{len(groups)}] {label}：{len(session_results)} 个 Part")
            out_html = rep.unique_path(out_root / session_report_name(key))
            session_parts = part_by_session.get(key) or []
            if not session_parts:
                # 不传 parts 会让边界检查回退为全量扫描，导致报告带其它会话的边界。
                self._log(f"[会话 {index}] {label}：缺少对应的 Part 定义，跨段边界跳过")
            with self._stage(f"跨段边界测试 {label}", grand - 2, grand,
                             partial=bool(run_notice)) as progress:
                boundary_rows = (collect_boundary_rows(
                    session_results, root, self.params,
                    parts=session_parts,
                    checkpoint=None if run_notice else self._wait_if_paused,
                    run_notice=run_notice, progress=progress)
                    if session_parts else [])
            with self._stage(f"生成 HTML 报告 {label}", grand - 1, grand,
                             partial=bool(run_notice)):
                rep.generate_html(session_results, out_html, root, self.params,
                                  run_notice=run_notice, boundary_rows=boundary_rows,
                                  checkpoint=None if run_notice else self._wait_if_paused)
            self._log(f"HTML 报告已保存: {out_html}")
            written.append(out_html)
        return written[0] if len(written) == 1 else written


    def run(self):
        self._failure_reported = False
        self.retryable = False
        self._outcome = 'FAILED'
        self._current_stage = '创建分析日志'
        self.log_path = None
        self._pending_done = None
        self._pending_stopped = False
        try:
            with AnalysisRunLog(emit=self._emit_log) as run_log:
                self._analysis_log = run_log
                self.log_path = run_log.path
                if getattr(self, 'startup_log_path', None):
                    self._log(f'工具启动及原生异常日志: {self.startup_log_path}')
                run_log.configuration(self.root, self.out_root, self.params, self.options)
                self._run()
                run_log.outcome = self._outcome
                self._current_stage = '保存分析日志'
            self._analysis_log = None
            if self._pending_done is not None and not self._failure_reported:
                self._current_stage = '更新分析结果'
                self._emit_done(*self._pending_done)
                if self._pending_stopped:
                    self._emit_stopped()
        except Exception as exc:
            self._analysis_log = None
            self._report_failure(exc)
        finally:
            self._analysis_log = None
            self._part_batch = None


    def _run(self):
        root = Path(self.root)
        out_root = Path(self.out_root)
        parts = []
        results = []
        n = 0
        grand = 2
        discovery_complete = False
        spool = None
        counts = collections.Counter()
        result_indexes = {}

        def publish_counts():
            if self._emit_part_counts is not None:
                self._emit_part_counts(n, len(results), counts['pass'], counts['issue'])

        def compensate(previous, current, following):
            affected = [entry[1] for entry in (previous, current, following) if entry is not None]
            if self._emit_part_counts is not None:
                counts.subtract(result_filter_status(result) for result in affected)
            try:
                self._streamed_triplet(previous, current, following)
            finally:
                if self._emit_part_counts is not None:
                    counts.update(result_filter_status(result) for result in affected)
                if self._emit_part_updated is not None:
                    for entry in (previous, current, following):
                        if entry is not None:
                            result = entry[1]
                            self._emit_part_updated(result_indexes[id(result)], result)

        def publish_part_results():
            if self._emit_part_updated is not None:
                for index, result in enumerate(results):
                    self._emit_part_updated(index, result)

        # 整轮共享的帧率配置缓存：同一 meta 只解析一次，随分段增加不再重复驻留。
        frequency_cache = {}
        try:
            self._current_stage = "准备分析及输出目录"
            out_root.mkdir(parents=True, exist_ok=True)
            cache_dir = crypto.configure_cache(out_root)
            crypto.set_read_progress(self._log)
            self._log("=" * 64)
            self._log(f"[{datetime.now():%H:%M:%S}] 数采分析工具 开始")
            self._log(f"数据根目录: {root}")
            self._log(f"输出目录: {out_root}")
            self._log(f"解密缓存目录: {cache_dir}（加密 MP4/WAV/CSV 等按需使用；"
                      "加密 MCAP 流式读取不落盘；分析结束后清理）")

            # 发现 part
            mode = self.params.get("input_mode", "single")
            self._current_stage = "扫描数据目录"
            self._log(f"会话数据类型: {mode}")
            self._emit_progress("扫描数据目录", 0, grand * 1000)
            with stage(self._log, '扫描数据目录'):
                parts, err = fc.discover_parts(
                    root, input_mode=mode, checkpoint=self._wait_if_paused,
                    layout_mode=self.params.get("layout_mode", "separate"),
                    pairing_level=self.params.get("pairing_level", "meta"),
                    private_key=self.params.get("private_key"))
            discovery_complete = True
            if err:
                self._log(f"[错误] {err}")
                self._emit_failed(f"发生阶段：{self._current_stage}\n错误：{err}")
                return
            n = len(parts)
            if self._emit_parts_discovered is not None:
                self._emit_parts_discovered([part['name'] for part in parts])
            publish_counts()
            capture_enabled = bool(self.options.get("capture_oos")
                                   or self.options.get("capture_synced"))
            # 帧截取不再要求全量驻留：本段相机时间轴在释放前暂存到临时目录，
            # 截取阶段只回读被选中的 Part，常驻内存仍与分段数无关。
            streamed = bool(self.options.get("stream_release", True))
            if capture_enabled and streamed:
                try:
                    spool = CaptureTimelineSpool.create()
                except OSError as exc:
                    self._log(f"[帧截取] 相机时间轴暂存目录创建失败：{exc}；"
                              "本次改按源文件重读")
            media_enabled = bool(self.params.get('meta_check', True))
            media_stage_count = int(media_enabled)
            grand = (n + 4 + media_stage_count + bool(self.options.get("sei_align"))
                     + bool(capture_enabled) + bool(streamed))
            self._log(f"发现 {n} 个 part (录制段)")
            if media_enabled:
                with self._stage('整次录制视频文件校验', 0, grand) as progress:
                    fc._validate_recording_media(
                        parts,
                        dict(self.params, _read_checkpoint=self._wait_if_paused),
                        log=self._log, progress=progress)

            # 逐个分析, 进度 + 运行时日志。
            # 与 run_analysis 同一套滑动窗口：当前段前后邻居都就绪后完成
            # 两个方向的跨段补偿，再释放原始时间戳。SEI 在分段分析中执行。
            pending = []          # [(part, result), ...] 尚未完成跨段补偿的段
            sei_enabled = bool(self.options.get("sei_align"))
            if sei_enabled:
                self._log("\n[SEI 时间戳对齐]（MCAP 字段1/SEI/差值对照写入"
                          " MCAP 所在目录，MP4 结果写入 sei_extracted）")
            if spool is not None:
                self._log("[帧截取] 相机时间轴随分段分析暂存，截取时按选中的 Part 回读")
            batch_options = dict(self.params, _read_checkpoint=self._wait_if_paused,
                                 _analysis_log=self._log, _frequency_cache=frequency_cache,
                                 _media_prevalidated=media_enabled)
            if sei_enabled:
                batch_options['_sei_output_root'] = str(root / 'sei_extracted')
            batch = PartAnalyzer(
                parts, batch_options,
                analyze=fc.analyze_part, compact=streamed and not capture_enabled,
                checkpoint=self._wait_if_paused, log=self._log, diagnostic_log=self.log_path,
                part_started=(lambda index: self._emit_part_started(
                    index, parts[index]['name'])) if self._emit_part_started else None,
                part_ready=self._emit_part_updated)
            self._part_batch = batch
            if self._pause.is_set():
                batch.pause()
            if self._stop.is_set():
                batch.stop()
            with batch:
                if self._emit_execution_mode is not None:
                    self._emit_execution_mode(batch.worker_pids)
                for i, p in enumerate(parts):
                    self._wait_if_paused()
                    if batch.workers == 1 and self._emit_part_started is not None:
                        self._emit_part_started(i, p['name'])
                    self._log(f"[分析进度] Part {i+1}/{n}：{p['name']}")
                    with self._stage(f"分析 {p['name']}", i + media_stage_count, grand):
                        try:
                            r = batch.get(i)
                        except (_AnalysisStopped, MemoryError, AnalysisWorkerError, TimeoutError):
                            raise
                        except Exception as e:  # noqa: BLE001
                            r = fc.PartResult(name=p["name"], path=p["path"],
                                              multi_device=bool(p.get("_multi_device")),
                                              session_info=p.get("session_info", {}))
                            r.error = f"分析异常: {describe_exception(e)}"
                            self._log(f"[分段异常] {p['name']}\n{traceback.format_exc()}")
                        results.append(r)
                        result_indexes[id(r)] = i
                        self._log_part(r)
                        if spool is not None and not r.error:
                            try:
                                spool.store(i, r)
                            except CaptureTimelineError as exc:
                                self._log(f"[帧截取] {exc}；该段截取将按源文件重读")
                        if streamed:
                            if not r.error and not r.streamed:
                                try:
                                    fc.extract_boundary_samples(r)
                                except (_AnalysisStopped, MemoryError):
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    # 固化失败只影响该段跨段补偿，不中断整次分析。
                                    reason = describe_exception(exc)
                                    self._log(f"[跨段] IMU 边界参考失败: {r.name}: {reason}")
                                    r.error = (r.error +
                                               f" IMU跨段参考失败: {reason}").strip()
                        if self._emit_part_updated is not None:
                            self._emit_part_updated(i, r)
                        if self._emit_part_counts is not None:
                            counts[result_filter_status(r)] += 1
                        if streamed:
                            pending.append((p, r))
                            # 中间段前后邻居都就绪：补偿后立即释放，内存不随段数累积。
                            while len(pending) >= 3:
                                compensate(pending[0], pending[1], pending[2])
                                self._release_after_compensation(pending[1][1])
                                pending.pop(1)
                        publish_counts()

            self._part_batch = None
            if self._emit_execution_mode is not None:
                self._emit_execution_mode(())
            # SEI 已随分段分析逐段完成；此处只补发阶段结束事件，
            # 保持既有阶段可见性与进度口径，不重新读取已释放的时间戳。
            if sei_enabled:
                self._current_stage = "SEI 时间戳对齐"
                self._log("[阶段完成] SEI 时间戳对齐")
                self._emit_progress("SEI 时间戳对齐：完成", self._progress_value,
                                    grand * 1000)

            # 流式口径的收尾：剩余段已无后继邻居，补完 previous 后释放。
            # 使用原有阶段名，保持暂停/停止响应点与进度展示口径不变。
            post_media = n + media_stage_count
            if streamed:
                try:
                    with self._stage("IMU 跨段同步", post_media, grand) as progress:
                        progress('相邻段边界补偿', 0, max(1, len(pending)))
                        completed = 0
                        while len(pending) > 1:
                            compensate(None, pending[0], pending[1])
                            self._release_after_compensation(pending[0][1])
                            pending.pop(0)
                            publish_counts()
                            completed += 1
                            progress('相邻段边界补偿', completed, max(1, len(pending) + completed))
                        if pending:
                            self._release_after_compensation(pending[0][1])
                except (_AnalysisStopped, MemoryError):
                    raise
                except Exception as e:  # noqa: BLE001
                    reason = describe_exception(e)
                    self._log(f"[跨段] IMU 边界参考失败: {reason}\n{traceback.format_exc()}")
                    for result in results:
                        result.error = (result.error + f" IMU跨段参考失败: {reason}").strip()
            if not streamed:
                publish_part_results()

            # 非流式口径：全部分段分析完成后统一做跨段补偿。
            # 流式口径的 IMU 相邻段补偿已在分析循环内随滑动窗口完成。
            if not streamed:
                try:
                    with self._stage("IMU 跨段同步", post_media, grand):
                        fc.apply_imu_segment_context(parts, results,
                            dict(self.params, _read_checkpoint=self._wait_if_paused))
                except (_AnalysisStopped, MemoryError):
                    raise
                except Exception as e:  # noqa: BLE001
                    reason = describe_exception(e)
                    self._log(f"[跨段] IMU 边界参考失败: {reason}\n{traceback.format_exc()}")
                    for result in results:
                        result.error = (result.error + f" IMU跨段参考失败: {reason}").strip()

            # 流式口径的相机相邻段补偿已随滑动窗口完成；释放后只剩边界样本，
            # 再跑全量补偿会把已补偿结果重置回段内基线，覆盖跨段判定。
            if not streamed:
                try:
                    with self._stage("相机跨段同步", post_media + 1, grand):
                        fc.apply_cam_segment_context(parts, results,
                            dict(self.params, _read_checkpoint=self._wait_if_paused))
                except (_AnalysisStopped, MemoryError):
                    raise
                except Exception as e:  # noqa: BLE001
                    reason = describe_exception(e)
                    self._log(f"[跨段] 相机边界参考失败: {reason}\n{traceback.format_exc()}")
                    for result in results:
                        result.error = (result.error + f" 相机跨段参考失败: {reason}").strip()
            else:
                # 补偿已随滑动窗口完成；保留本阶段的进度口径与暂停/停止响应点。
                with self._stage("相机跨段同步", post_media + 1, grand) as progress:
                    progress("已随滑动窗口完成", 0, 1)
            if not streamed:
                publish_part_results()

            # 整次录制的音视频首尾核对：只出一组结论，不逐分片重复。
            try:
                fc.apply_recording_window_checks(results, parts)
            except (_AnalysisStopped, MemoryError):
                raise
            except Exception as exc:  # noqa: BLE001
                self._log(f"[整次录制核对] {describe_exception(exc)}")

            if self._emit_part_counts is not None:
                counts = collections.Counter(result_filter_status(result) for result in results)
                publish_counts()

            # 白名单
            self._current_stage = "处理白名单"
            wl_path = self.options.get("whitelist")
            if wl_path:
                wl = fc.load_whitelist(Path(wl_path))
                fc.apply_whitelist(results, wl)
                self._log(f"白名单: 载入 {len(wl)} 条, 命中 "
                          f"{sum(1 for r in results if r.whitelisted)} 个 part")
            else:
                self._log("白名单: 未指定")

            # SEI 对齐只依赖本段数据，已在上面的循环里于释放前逐段完成。
            # 帧截取先确定选中的 Part，再按 Part 回读暂存的时间轴，用完立即丢弃。
            if capture_enabled:
                with self._stage("帧图片截取", grand - 3, grand) as progress:
                    self._log("\n[帧图片截取]")
                    cap_root = out_root / "frame_dumps"
                    result_index = {id(item): position
                                    for position, item in enumerate(results)}
                    capture_results = self._select_capture_results(results)
                    self._log(f"截取 Part: {len(capture_results)}/{len(results)} "
                              f"[{', '.join(r.name for r in capture_results)}]")
                    for part_index, r in enumerate(capture_results):
                        progress(r.name, part_index, len(capture_results))
                        self._wait_if_paused()
                        if r.error:
                            self._log(f"  Part {r.name}: 分析异常，无法截取")
                            continue
                        index = result_index.get(id(r))
                        # 流式口径按暂存回读；非流式对照口径直接使用仍在内存中的时间轴。
                        camera_ts = (self._capture_timelines(r, index, spool)
                                     if streamed else
                                     {role: c.timestamps
                                      for role, c in r.cameras.items()})
                        if camera_ts is None:
                            self._log(f"  Part {r.name}: 缺少可用相机时间轴，跳过本段截取")
                            continue
                        try:
                            self._capture_frames(r, cap_root, camera_ts)
                        finally:
                            # 本段暂存用完即删，不跨段累积。
                            if spool is not None and index is not None:
                                spool.discard(index)
                            if index is not None:
                                crypto.release_part_sources(parts[index])
                    self._log("[帧截取] 完成")
                if streamed and self.options.get("capture_oos"):
                    for result in results:
                        fc.compact_part_details(result, clear_retry_state=True)

            # 统计 + 报告 (纳入进度, 进度 100% 时报告已生成)
            self._wait_if_paused()
            out_html = self._write_reports(
                results, root, out_root, grand, parts=parts)

            self._log(f"[{datetime.now():%H:%M:%S}] 分析完成 ✓")
            self._outcome = 'COMPLETED'
            self._current_stage = "更新分析结果"
            self._pending_done = results, str(out_root), report_done_payload(out_html)
        except _AnalysisStopped:
            self._outcome = 'STOPPED'
            if self._emit_execution_mode is not None:
                self._emit_execution_mode(())
            analyzed_count = len(results)
            self._log(f"[{datetime.now():%H:%M:%S}] 分析已被用户停止，正在生成部分报告…")
            try:
                for part in parts[analyzed_count:]:
                    result = fc.PartResult(name=part["name"], path=part["path"],
                                           multi_device=bool(part.get("_multi_device")),
                                           session_info=part.get("session_info", {}))
                    result.data_folder = str(part["path"].name)
                    result.error = "用户停止，未执行分析"
                    result.stopped_before_analysis = True
                    results.append(result)

                wl_path = self.options.get("whitelist")
                if wl_path:
                    fc.apply_whitelist(results, fc.load_whitelist(Path(wl_path)))

                notice = (f"用户已停止运行：已完成 {analyzed_count}/{len(parts)} 个 Part 分析；"
                          "未完成 Part 已标记为 ERROR；跨段同步、边界测试及 SEI/帧截取等后处理可能不完整。")
                if not discovery_complete:
                    notice = "用户已停止运行：目录扫描未完成，Part 数量及覆盖范围未确认，未执行数据分析。"
                out_html = self._write_reports(
                    results, root, out_root, grand, run_notice=notice, parts=parts)
                self._log(f"[{datetime.now():%H:%M:%S}] 用户停止后的部分报告已生成 ✓")
                self._pending_done = results, str(out_root), report_done_payload(out_html)
                self._pending_stopped = True
            except Exception as e:  # noqa: BLE001
                self._report_failure(e, "用户停止后生成报告失败")
        except Exception as e:  # noqa: BLE001
            self._report_failure(e)
        finally:
            # 暂存目录随本次运行结束清理：完成、失败、停止及异常均不保留。
            if spool is not None:
                spool.close()
            # 解密副本只服务本次运行，报告写出后立即清理。
            crypto.cleanup_cache()
