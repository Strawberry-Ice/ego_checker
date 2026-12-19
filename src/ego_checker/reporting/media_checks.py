"""独立报告模块：音视频包裹、录制起止容差与相机视频文件校验（单表汇总）。"""
import html
from pathlib import Path
from typing import List

from ego_checker.data.video_validation import format_bitrate
from ego_checker.domain.models import PartResult


_EDGE_LABELS = {
    'start': '录制起点',
    'end': '录制终点',
    'clock': '时钟量级',
    'start_time': '录制时间',
    'end_time': '录制时间',
}
_EDGE_ORDER = {
    'start_time': 1,
    'end_time': 1,
    'start': 2,
    'end': 3,
    'clock': 4,
}


def _esc(value) -> str:
    return html.escape(str(value))


def _badge(status: str) -> str:
    text = str(status or "").strip()
    if not text:
        return "-"
    upper = text.upper()
    if upper in ("PASS", "FAIL", "ERROR"):
        cls = {"PASS": "pass", "FAIL": "fail", "ERROR": "fail"}[upper]
        return f"<span class='bdg {cls}'>{_esc(upper)}</span>"
    if upper in ("WARN", "SUSPECTED", "UNVERIFIED", "REVIEW"):
        return f"<span class='bdg suspected'>{_esc(upper)}</span>"
    if upper == "N/A":
        return "<span class='m'>N/A</span>"
    return _esc(text)


def _lines(values) -> str:
    items = [value for value in values if value not in (None, "")]
    if not items:
        return "-"
    return "<br>".join(_esc(value) for value in items)


def _resolution_expected(check) -> str:
    if check.width_expected is None or check.height_expected is None:
        return "-"
    return f"{int(float(check.width_expected))}x{int(float(check.height_expected))}"


def _resolution_actual(check) -> str:
    if check.width_actual is None or check.height_actual is None:
        return "-"
    return f"{check.width_actual}x{check.height_actual}"


def _audio_rows(results: List[PartResult]) -> List[dict]:
    """整次录制的音频包裹结论；每个录制/设备一行，不再逐分片重复."""
    rows = []
    seen = set()
    for result in results:
        for check in getattr(result, "recording_cover_checks", []) or []:
            key = (check.label, check.device, check.audio_sources)
            if key in seen:
                continue
            seen.add(key)
            actual = [check.actual] if check.actual else []
            reason = check.reason or "-"
            if check.audio_sources:
                # 对象列固定为整次录制；具体音频段留在说明中供追溯。
                sources = f"音频段：{check.audio_sources}"
                reason = f"{reason}；{sources}" if reason != "-" else sources
            rows.append(dict(
                order=0,
                kind="音频包裹",
                source=check.label or "整次录制",
                source_title=check.source or check.label or "整次录制",
                device=check.device or "-",
                target="整次录制",
                expected=[check.expected],
                actual=actual,
                status=check.status or "UNVERIFIED",
                reason=reason,
            ))
    return rows


def _edge_rows(results: List[PartResult]) -> List[dict]:
    rows = []
    seen = set()
    for result in results:
        for check in getattr(result, "recording_edge_checks", []) or []:
            key = (check.source, check.device, check.stream, check.check)
            if key in seen:
                continue
            seen.add(key)
            rows.append(dict(
                order=_EDGE_ORDER.get(check.check, 9),
                kind=_EDGE_LABELS.get(check.check, check.check),
                source=Path(check.source).name,
                source_title=check.source,
                device=check.device,
                target=check.stream or "-",
                expected=[check.expected],
                actual=[check.actual],
                status=check.status,
                reason=check.reason or "-",
            ))
    return rows


def _video_rows(results: List[PartResult]) -> List[dict]:
    grouped = {}
    seen = set()
    for result in results:
        for check in getattr(result, "video_file_checks", []) or []:
            identity = (check.source, check.device, check.stream, check.file)
            if identity in seen:
                continue
            seen.add(identity)
            key = (check.source, check.device, check.stream)
            grouped.setdefault(key, []).append(check)

    rows = []
    status_order = ("ERROR", "WARN", "UNVERIFIED", "PASS")
    for (source, device, stream), checks in grouped.items():
        counts = {status: sum(1 for check in checks
                              if str(check.status).upper() == status)
                  for status in status_order}
        status = next((item for item in status_order if counts[item]), "UNVERIFIED")
        sample = checks[0]
        expected = []
        if sample.width_expected is not None or sample.height_expected is not None:
            expected.append(f"分辨率 {_resolution_expected(sample)}")
        if sample.bitrate_expected is not None:
            expected.append(f"码率 {format_bitrate(sample.bitrate_expected)}")
        if sample.codec_expected:
            expected.append(f"编码 {sample.codec_expected}")
        expected.append("容器/文件有效")

        actual = [f"文件数 {len(checks)}"]
        actual.extend(f"{label} {counts[label]}" for label in status_order
                      if counts[label])
        actual_values = []
        if sample.width_actual is not None or sample.height_actual is not None:
            actual_values.append(f"分辨率 {_resolution_actual(sample)}")
        if sample.codec_actual:
            actual_values.append(f"编码 {sample.codec_actual}")
        if sample.bitrate_actual is not None:
            suffix = f"（{sample.bitrate_source}）" if sample.bitrate_source else ""
            actual_values.append(f"码率 {format_bitrate(sample.bitrate_actual)}{suffix}")
        if actual_values:
            actual.append("代表参数：" + "；".join(actual_values))

        abnormal = [check for check in checks
                    if str(check.status).upper() != "PASS"]
        details_html = ""
        if abnormal:
            detail_rows = []
            for check in abnormal:
                detail_actual = [f"文件 {check.file_status or '-'}"]
                if check.codec_actual:
                    detail_actual.append(f"编码 {check.codec_actual}")
                if check.width_actual is not None or check.height_actual is not None:
                    detail_actual.append(f"分辨率 {_resolution_actual(check)}")
                if check.bitrate_actual is not None:
                    detail_actual.append(f"码率 {format_bitrate(check.bitrate_actual)}")
                reason = check.detail or "-"
                detail_rows.append(
                    "<tr>"
                    f"<td>{_esc(check.file)}</td>"
                    f"<td>{_badge(check.status)}</td>"
                    f"<td>{_lines(detail_actual)}</td>"
                    f"<td>{_esc(reason)}</td>"
                    "</tr>")
            details_html = (
                "<details class='cd'><summary>异常详情 "
                f"{len(abnormal)} 个文件</summary>"
                "<table class='mini'><thead><tr>"
                "<th>分片文件</th><th>状态</th><th>实测</th><th>异常说明</th>"
                "</tr></thead><tbody>"
                + "".join(detail_rows)
                + "</tbody></table></details>")
        else:
            details_html = "无异常文件"
        rows.append(dict(
            order=5,
            kind="相机视频文件汇总",
            source=Path(source).name,
            source_title=source,
            device=device,
            target=stream,
            expected=expected,
            actual=actual,
            status=status,
            reason=details_html,
            reason_html=True,
        ))
    return rows


def iter_media_check_section(results: List[PartResult]):
    """渲染单表汇总模块；无任何可展示行时不输出。"""
    rows = _audio_rows(results) + _edge_rows(results) + _video_rows(results)
    if not rows:
        return
    rows.sort(key=lambda row: (row["order"], str(row["source"]),
                               str(row["device"]), str(row["target"])))
    yield '<section><h2>🎬 音视频包裹与相机文件校验</h2>'
    yield ('<div class="tablewrap"><table><thead><tr>'
           '<th>检查项</th><th>Part / meta 来源</th><th>设备</th><th>对象</th>'
           '<th>期望 / 阈值</th><th>实测 / 余量</th><th>状态</th><th>说明</th>'
           '</tr></thead><tbody>')
    for row in rows:
        yield ('<tr>'
               f'<td>{_esc(row["kind"])}</td>'
               f'<td title="{_esc(row["source_title"])}">{_esc(row["source"])}</td>'
               f'<td>{_esc(row["device"])}</td>'
               f'<td>{_esc(row["target"])}</td>'
               f'<td>{_lines(row["expected"])}</td>'
               f'<td>{_lines(row["actual"])}</td>'
               f'<td>{_badge(row["status"])}</td>'
               f'<td>{row["reason"] if row.get("reason_html") else _esc(row["reason"])}</td></tr>')
    yield '</tbody></table></div></section>'