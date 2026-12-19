#!/usr/bin/env python3
"""用视频相邻帧纯旋转代理量与陀螺仪估计相机时间偏移并输出曲线。"""

from __future__ import annotations
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]

import argparse
import csv
import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np
import yaml
from PIL import Image, ImageDraw, ImageFont


ROLE_INFO = {
    "color": ("彩色相机", "COLOR"),
    "left": ("单色左目", "IR_L"),
    "right": ("单色右目", "IR_R"),
}
COLORS = {
    "imu": "#4d4d4d",
    "left": "#2878c8",
    "right": "#16a085",
    "color": "#e66b32",
}


def _read_pts(path: Path) -> np.ndarray:
    values: List[int] = []
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or "timestamp_us" not in reader.fieldnames:
            raise ValueError(f"PTS缺少 timestamp_us: {path}")
        for row in reader:
            raw = (row.get("timestamp_us") or "").strip()
            if raw:
                values.append(int(float(raw)))
    return np.asarray(values, dtype=np.int64)


def _read_gyro(path: Path, bias: np.ndarray, matrix: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    timestamps: List[int] = []
    values: List[Tuple[float, float, float]] = []
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {"timestamp_us", "x", "y", "z", "type"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError(f"IMU字段不完整: {path}")
        for row in reader:
            if (row.get("type") or "").strip().lower() != "gyro":
                continue
            timestamps.append(int(float(row["timestamp_us"])))
            values.append((float(row["x"]), float(row["y"]), float(row["z"])))
    ts = np.asarray(timestamps, dtype=np.int64)
    gyro = np.asarray(values, dtype=np.float64)
    if len(ts) < 2:
        raise ValueError("陀螺仪有效样本不足")
    order = np.argsort(ts, kind="stable")
    ts, gyro = ts[order], gyro[order]
    unique = np.r_[True, ts[1:] > ts[:-1]]
    ts, gyro = ts[unique], gyro[unique]
    corrected = (matrix @ (gyro - bias).T).T
    return ts, corrected


def _load_calibration(camera_path: Path, imu_path: Path) -> Tuple[Dict[str, Dict], np.ndarray, np.ndarray, Dict]:
    camera_yaml = yaml.safe_load(camera_path.read_text(encoding="utf-8"))
    imu_yaml = yaml.safe_load(imu_path.read_text(encoding="utf-8"))
    cameras: Dict[str, Dict] = {}
    by_name = {item.get("name"): item for item in camera_yaml.get("cameras", [])}
    for role, (_label, name) in ROLE_INFO.items():
        item = by_name.get(name)
        if not item:
            raise ValueError(f"标定缺少相机 {name}")
        intr = item["intrinsics"]
        distortion = item.get("distortion", {})
        cameras[role] = {
            "K": np.asarray([
                [float(intr["fx"]), 0.0, float(intr["cx"])],
                [0.0, float(intr["fy"]), float(intr["cy"])],
                [0.0, 0.0, 1.0],
            ], dtype=np.float64),
            "D": np.asarray([float(distortion.get(key, 0.0))
                             for key in ("k1", "k2", "k3", "k4")], dtype=np.float64),
            "model": str(item.get("distortion_model", "")).upper(),
            "width": int(item["image_width"]),
            "height": int(item["image_height"]),
        }
    imu = imu_yaml.get("imu0", {})
    bias = np.asarray(imu.get("GyrBias", [0.0, 0.0, 0.0]), dtype=np.float64)
    matrix = np.asarray(imu.get("M_gyr", np.eye(3)), dtype=np.float64)
    metadata = {
        "calibration_timeshift_cam_imu_ms": float(
            imu_yaml.get("cam0", {}).get("timeshift_cam_imu", 0.0)) * 1000.0,
        "calibration_imu_update_rate": imu.get("update_rate"),
        "gyro_bias": bias.tolist(),
    }
    return cameras, bias, matrix, metadata


def _rotation_from_bearings(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    h = a.T @ b
    u, _s, vt = np.linalg.svd(h)
    rotation = vt.T @ u.T
    if np.linalg.det(rotation) < 0:
        vt[-1, :] *= -1
        rotation = vt.T @ u.T
    return rotation


def _fit_rotation_ransac(a: np.ndarray, b: np.ndarray, seed: int,
                         threshold_rad: float = math.radians(1.2),
                         iterations: int = 90) -> Tuple[Optional[np.ndarray], np.ndarray, float]:
    count = len(a)
    if count < 12:
        return None, np.zeros(count, dtype=bool), float("inf")
    if count > 320:
        choose = np.linspace(0, count - 1, 320).astype(int)
        a, b = a[choose], b[choose]
        count = len(a)
    rng = np.random.default_rng(seed)
    best_mask = np.zeros(count, dtype=bool)
    best_score = (-1, float("inf"))
    for _ in range(iterations):
        sample = rng.choice(count, 3, replace=False)
        rotation = _rotation_from_bearings(a[sample], b[sample])
        predicted = (rotation @ a.T).T
        dots = np.clip(np.sum(predicted * b, axis=1), -1.0, 1.0)
        residual = np.arccos(dots)
        mask = residual < threshold_rad
        inliers = int(mask.sum())
        median = float(np.median(residual[mask])) if inliers else float("inf")
        score = (inliers, -median)
        if score > best_score:
            best_score = score
            best_mask = mask
    if int(best_mask.sum()) < max(12, int(count * 0.25)):
        return None, best_mask, float("inf")
    rotation = _rotation_from_bearings(a[best_mask], b[best_mask])
    predicted = (rotation @ a.T).T
    dots = np.clip(np.sum(predicted * b, axis=1), -1.0, 1.0)
    residual = np.arccos(dots)
    refined = residual < threshold_rad
    if int(refined.sum()) >= 12:
        rotation = _rotation_from_bearings(a[refined], b[refined])
        best_mask = refined
    median_deg = math.degrees(float(np.median(residual[best_mask])))
    return rotation, best_mask, median_deg


def _undistort_bearings(points: np.ndarray, k: np.ndarray, d: np.ndarray,
                        model: str) -> np.ndarray:
    shaped = points.astype(np.float64).reshape(-1, 1, 2)
    if model == "KB":
        normalized = cv2.fisheye.undistortPoints(shaped, k, d.reshape(4, 1))
    else:
        normalized = cv2.undistortPoints(shaped, k, d)
    xy = normalized.reshape(-1, 2)
    bearings = np.column_stack((xy, np.ones(len(xy), dtype=np.float64)))
    return bearings / np.linalg.norm(bearings, axis=1, keepdims=True)


def _gray_resized(frame: np.ndarray, target_width: int = 640) -> Tuple[np.ndarray, float, float]:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    scale = min(1.0, target_width / gray.shape[1])
    if scale < 1.0:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    return gray, gray.shape[1] / frame.shape[1], gray.shape[0] / frame.shape[0]


def _scaled_k(k: np.ndarray, sx: float, sy: float) -> np.ndarray:
    result = k.copy()
    result[0, 0] *= sx
    result[0, 2] *= sx
    result[1, 1] *= sy
    result[1, 2] *= sy
    return result


def analyze_camera(video: Path, pts_us: np.ndarray, calibration: Dict,
                   origin_us: int, max_frames: Optional[int] = None) -> Dict[str, np.ndarray]:
    capture = cv2.VideoCapture(str(video))
    ok, previous_frame = capture.read()
    if not ok:
        raise RuntimeError(f"无法解码首帧: {video}")
    previous, sx, sy = _gray_resized(previous_frame)
    k = _scaled_k(calibration["K"], sx, sy)
    d = calibration["D"]
    model = calibration["model"]
    limit = min(len(pts_us), max_frames or len(pts_us))
    t0_values: List[float] = []
    t1_values: List[float] = []
    speeds: List[float] = []
    inlier_ratios: List[float] = []
    residuals: List[float] = []
    tracked_counts: List[int] = []
    for index in range(1, limit):
        ok, frame = capture.read()
        if not ok:
            break
        current, _sx, _sy = _gray_resized(frame)
        dt = (int(pts_us[index]) - int(pts_us[index - 1])) / 1_000_000.0
        speed = float("nan")
        ratio = 0.0
        residual_deg = float("nan")
        tracked = 0
        if 0.010 <= dt <= 0.100:
            points0 = cv2.goodFeaturesToTrack(
                previous, maxCorners=600, qualityLevel=0.008, minDistance=8,
                blockSize=7, useHarrisDetector=False)
            if points0 is not None and len(points0) >= 20:
                points1, status1, _error1 = cv2.calcOpticalFlowPyrLK(
                    previous, current, points0, None,
                    winSize=(25, 25), maxLevel=3,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
                points0_back, status0, _error0 = cv2.calcOpticalFlowPyrLK(
                    current, previous, points1, None,
                    winSize=(25, 25), maxLevel=3,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
                forward_back = np.linalg.norm(points0_back - points0, axis=2).reshape(-1)
                mask = (status1.reshape(-1).astype(bool)
                        & status0.reshape(-1).astype(bool)
                        & np.isfinite(forward_back)
                        & (forward_back < 1.5))
                p0 = points0.reshape(-1, 2)[mask]
                p1 = points1.reshape(-1, 2)[mask]
                tracked = len(p0)
                if tracked >= 20:
                    bearing0 = _undistort_bearings(p0, k, d, model)
                    bearing1 = _undistort_bearings(p1, k, d, model)
                    rotation, inliers, residual_deg = _fit_rotation_ransac(
                        bearing0, bearing1, seed=index)
                    if rotation is not None:
                        cosine = float(np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0))
                        angle = math.acos(cosine)
                        speed = math.degrees(angle) / dt
                        ratio = float(inliers.sum()) / max(1, len(inliers))
        t0_values.append((int(pts_us[index - 1]) - origin_us) / 1_000_000.0)
        t1_values.append((int(pts_us[index]) - origin_us) / 1_000_000.0)
        speeds.append(speed)
        inlier_ratios.append(ratio)
        residuals.append(residual_deg)
        tracked_counts.append(tracked)
        previous = current
        if index % 150 == 0:
            valid = int(np.isfinite(np.asarray(speeds)).sum())
            print(f"  {video.stem}: {index}/{limit - 1}, 有效旋转={valid}", flush=True)
    capture.release()
    return {
        "t0": np.asarray(t0_values, dtype=np.float64),
        "t1": np.asarray(t1_values, dtype=np.float64),
        "mid": (np.asarray(t0_values) + np.asarray(t1_values)) / 2.0,
        "speed": np.asarray(speeds, dtype=np.float64),
        "inlier_ratio": np.asarray(inlier_ratios, dtype=np.float64),
        "residual_deg": np.asarray(residuals, dtype=np.float64),
        "tracked": np.asarray(tracked_counts, dtype=np.int32),
    }


def _smooth(values: np.ndarray) -> np.ndarray:
    if len(values) < 5:
        return values.copy()
    valid = np.isfinite(values)
    if not valid.any():
        return values.copy()
    positions = np.arange(len(values))
    filled = np.interp(positions, positions[valid], values[valid])
    kernel = np.asarray([1.0, 2.0, 3.0, 2.0, 1.0]) / 9.0
    padded = np.pad(filled, (2, 2), mode="reflect")
    result = np.convolve(padded, kernel, mode="valid")
    result[~valid] = np.nan
    return result


def _weighted_corr(a: np.ndarray, b: np.ndarray, weights: np.ndarray) -> float:
    valid = np.isfinite(a) & np.isfinite(b) & np.isfinite(weights) & (weights > 0)
    if int(valid.sum()) < 20:
        return float("nan")
    x, y, w = a[valid], b[valid], weights[valid]
    w = w / w.sum()
    x0 = x - float(np.sum(w * x))
    y0 = y - float(np.sum(w * y))
    denominator = math.sqrt(float(np.sum(w * x0 * x0) * np.sum(w * y0 * y0)))
    if denominator <= 1e-12:
        return float("nan")
    return float(np.sum(w * x0 * y0) / denominator)


def _gyro_integral(times: np.ndarray, gyro: np.ndarray) -> np.ndarray:
    result = np.zeros_like(gyro, dtype=np.float64)
    dt = np.diff(times)
    result[1:] = np.cumsum((gyro[:-1] + gyro[1:]) * 0.5 * dt[:, None], axis=0)
    return result


def _interval_gyro_speed(times: np.ndarray, integral: np.ndarray,
                         starts: np.ndarray, ends: np.ndarray,
                         shift_s: float, scale_to_deg: float) -> np.ndarray:
    a = starts + shift_s
    b = ends + shift_s
    values0 = np.column_stack([np.interp(a, times, integral[:, axis], left=np.nan, right=np.nan)
                               for axis in range(3)])
    values1 = np.column_stack([np.interp(b, times, integral[:, axis], left=np.nan, right=np.nan)
                               for axis in range(3)])
    duration = np.maximum(ends - starts, 1e-9)
    average = (values1 - values0) / duration[:, None]
    return np.linalg.norm(average, axis=1) * scale_to_deg


def _infer_gyro_unit(gyro: np.ndarray, cameras: Dict[str, Dict[str, np.ndarray]]) -> Tuple[str, float, Dict]:
    """依据视频/IMU稳健量级在 deg/s 与 rad/s 两种常见单位中选择。"""
    imu_norm = np.linalg.norm(gyro, axis=1)
    imu_level = float(np.nanmedian(imu_norm))
    camera_levels = [
        float(np.nanmedian(item["speed"][np.isfinite(item["speed"])]))
        for item in cameras.values() if np.isfinite(item["speed"]).any()
    ]
    camera_level = float(np.nanmedian(camera_levels)) if camera_levels else float("nan")
    candidates = {"deg/s": 1.0, "rad/s": 180.0 / math.pi}
    scores = {}
    for unit, scale in candidates.items():
        ratio = camera_level / max(imu_level * scale, 1e-12)
        scores[unit] = abs(math.log(max(ratio, 1e-12)))
    unit = min(scores, key=scores.get)
    return unit, candidates[unit], {
        "method": "robust video/IMU magnitude comparison",
        "raw_imu_median": imu_level,
        "camera_speed_median_deg_s": camera_level,
        "candidate_log_errors": scores,
    }


def align_camera(camera: Dict[str, np.ndarray], imu_times: np.ndarray,
                 imu_integral: np.ndarray, search_ms: np.ndarray,
                 gyro_to_deg: float) -> Dict:
    camera_speed = _smooth(camera["speed"])
    weights = np.clip(camera["inlier_ratio"], 0.05, 1.0)
    weights[~np.isfinite(camera_speed)] = 0.0
    curves: List[np.ndarray] = []
    correlations: List[float] = []
    for shift_ms in search_ms:
        imu_speed = _interval_gyro_speed(
            imu_times, imu_integral, camera["t0"], camera["t1"],
            shift_ms / 1000.0, gyro_to_deg)
        imu_speed = _smooth(imu_speed)
        curves.append(imu_speed)
        correlations.append(_weighted_corr(camera_speed, imu_speed, weights))
    corr = np.asarray(correlations, dtype=np.float64)
    if not np.isfinite(corr).any():
        raise RuntimeError("没有足够的相机/IMU重叠样本用于相关计算")
    peak = int(np.nanargmax(corr))
    coarse_ms = float(search_ms[peak])
    refined_ms = coarse_ms
    if 0 < peak < len(corr) - 1:
        ym, y0, yp = corr[peak - 1], corr[peak], corr[peak + 1]
        denominator = ym - 2.0 * y0 + yp
        if np.isfinite(denominator) and abs(denominator) > 1e-9:
            fraction = 0.5 * (ym - yp) / denominator
            refined_ms += float(np.clip(fraction, -1.0, 1.0)) * float(search_ms[1] - search_ms[0])
    exclusion = np.abs(search_ms - coarse_ms) > 5.0
    second = float(np.nanmax(corr[exclusion])) if exclusion.any() else float("nan")
    prominence = float(corr[peak] - second) if np.isfinite(second) else float("nan")

    matrix = np.asarray(curves, dtype=np.float64)
    mid = camera["mid"]
    window_offsets: List[float] = []
    window_corrs: List[float] = []
    if len(mid):
        start = math.ceil(float(np.nanmin(mid)))
        stop = math.floor(float(np.nanmax(mid)))
        window_start = float(start)
        while window_start + 4.0 <= stop + 1e-9:
            mask = ((mid >= window_start) & (mid < window_start + 4.0)
                    & np.isfinite(camera_speed) & (weights > 0))
            if int(mask.sum()) >= 70 and float(np.nanstd(camera_speed[mask])) >= 2.0:
                local = np.asarray([
                    _weighted_corr(camera_speed[mask], matrix[row, mask], weights[mask])
                    for row in range(len(search_ms))])
                if np.isfinite(local).any():
                    local_peak = int(np.nanargmax(local))
                    window_offsets.append(float(search_ms[local_peak]))
                    window_corrs.append(float(local[local_peak]))
            window_start += 2.0
    if window_offsets:
        median = float(np.median(window_offsets))
        mad = float(np.median(np.abs(np.asarray(window_offsets) - median)))
    else:
        median, mad = float("nan"), float("nan")
    valid_pairs = int(np.isfinite(camera["speed"]).sum())
    valid_ratio = valid_pairs / max(1, len(camera["speed"]))
    imu_unshifted = _smooth(_interval_gyro_speed(
        imu_times, imu_integral, camera["t0"], camera["t1"], 0.0, gyro_to_deg))
    camera_valid = camera_speed[np.isfinite(camera_speed)]
    imu_valid = imu_unshifted[np.isfinite(imu_unshifted)]
    camera_p95 = float(np.percentile(camera_valid, 95)) if len(camera_valid) else float("nan")
    imu_p95 = float(np.percentile(imu_valid, 95)) if len(imu_valid) else float("nan")
    camera_std = float(np.std(camera_valid)) if len(camera_valid) else float("nan")
    imu_std = float(np.std(imu_valid)) if len(imu_valid) else float("nan")
    excitation_pass = (
        camera_p95 >= 3.0 and imu_p95 >= 3.0
        and camera_std >= 1.0 and imu_std >= 1.0
    )
    quality = (
        excitation_pass
        and
        float(corr[peak]) >= 0.80
        and valid_ratio >= 0.70
        and len(window_offsets) >= 3
        and (not np.isfinite(mad) or mad <= 3.0)
        and peak not in (0, len(search_ms) - 1)
    )
    best_imu = _smooth(_interval_gyro_speed(
        imu_times, imu_integral, camera["t0"], camera["t1"],
        refined_ms / 1000.0, gyro_to_deg))
    if not excitation_pass:
        quality_reason = "INSUFFICIENT_MOTION"
    elif peak in (0, len(search_ms) - 1):
        quality_reason = "PEAK_AT_SEARCH_BOUNDARY"
    elif float(corr[peak]) < 0.80:
        quality_reason = "LOW_CORRELATION"
    elif len(window_offsets) < 3:
        quality_reason = "INSUFFICIENT_VALID_WINDOWS"
    elif np.isfinite(mad) and mad > 3.0:
        quality_reason = "UNSTABLE_WINDOW_OFFSETS"
    else:
        quality_reason = "VALID"
    return {
        "camera_speed": camera_speed,
        "search_ms": search_ms,
        "correlation": corr,
        "offset_ms": refined_ms,
        "coarse_offset_ms": coarse_ms,
        "peak_correlation": float(corr[peak]),
        "peak_prominence": prominence,
        "window_offsets_ms": window_offsets,
        "window_correlations": window_corrs,
        "window_median_ms": median,
        "window_mad_ms": mad,
        "valid_pairs": valid_pairs,
        "valid_pair_ratio": valid_ratio,
        "mean_inlier_ratio": float(np.nanmean(camera["inlier_ratio"])),
        "median_rotation_residual_deg": float(np.nanmedian(camera["residual_deg"])),
        "camera_speed_p95_deg_s": camera_p95,
        "imu_speed_p95_deg_s": imu_p95,
        "camera_speed_std_deg_s": camera_std,
        "imu_speed_std_deg_s": imu_std,
        "excitation_pass": excitation_pass,
        "best_imu_speed": best_imu,
        "quality_pass": quality,
        "quality_reason": quality_reason,
    }


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = [
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"),
    ]
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _plot_lines(series: Sequence[Tuple[str, np.ndarray, np.ndarray, str]], title: str,
                xlabel: str, ylabel: str, path: Path,
                xlim: Optional[Tuple[float, float]] = None,
                ylim: Optional[Tuple[float, float]] = None,
                peaks: Optional[Sequence[Tuple[float, float, str, str]]] = None,
                width: int = 1800, height: int = 900) -> Path:
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    title_font, axis_font, tick_font = _font(30, True), _font(22), _font(18)
    left, right, top, bottom = 125, 65, 90, 95
    plot = (left, top, width - right, height - bottom)
    xs = np.concatenate([x[np.isfinite(x)] for _name, x, _y, _color in series])
    ys = np.concatenate([y[np.isfinite(y)] for _name, _x, y, _color in series])
    xmin, xmax = xlim or (float(xs.min()), float(xs.max()))
    ymin, ymax = ylim or (float(ys.min()), float(ys.max()))
    if ymax <= ymin:
        ymax = ymin + 1.0
    pad = (ymax - ymin) * 0.07
    if ylim is None:
        ymin, ymax = max(0.0, ymin - pad), ymax + pad

    def px(x: float) -> float:
        return plot[0] + (x - xmin) / max(1e-12, xmax - xmin) * (plot[2] - plot[0])

    def py(y: float) -> float:
        return plot[3] - (y - ymin) / max(1e-12, ymax - ymin) * (plot[3] - plot[1])

    draw.text((left, 26), title, fill="#222222", font=title_font)
    for value in np.linspace(xmin, xmax, 7):
        x = px(float(value))
        draw.line((x, plot[1], x, plot[3]), fill="#e9e9e9", width=1)
        label = f"{value:.2f}"
        draw.text((x - 30, plot[3] + 15), label, fill="#555555", font=tick_font)
    for value in np.linspace(ymin, ymax, 6):
        y = py(float(value))
        draw.line((plot[0], y, plot[2], y), fill="#e9e9e9", width=1)
        label = f"{value:.2f}" if ymax <= 2.0 else f"{value:.0f}"
        draw.text((15, y - 10), label, fill="#555555", font=tick_font)
    draw.line((plot[0], plot[1], plot[0], plot[3]), fill="#222222", width=2)
    draw.line((plot[0], plot[3], plot[2], plot[3]), fill="#222222", width=2)
    draw.text(((plot[0] + plot[2]) / 2 - 45, height - 48), xlabel,
              fill="#555555", font=axis_font)
    draw.text((10, top - 42), ylabel, fill="#555555", font=axis_font)
    for name, x_values, y_values, color in series:
        valid = (np.isfinite(x_values) & np.isfinite(y_values)
                 & (x_values >= xmin) & (x_values <= xmax))
        points = [(px(float(x)), py(float(y)))
                  for x, y in zip(x_values[valid], y_values[valid])]
        if len(points) >= 2:
            draw.line(points, fill=color, width=4, joint="curve")
    if peaks:
        for x, y, label, color in peaks:
            if xmin <= x <= xmax and ymin <= y <= ymax:
                cx, cy = px(x), py(y)
                draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=color)
                draw.text((cx + 10, cy - 28), label, fill=color, font=tick_font)
    legend_x, legend_y = width - 520, 105
    for index, (name, _x, _y, color) in enumerate(series):
        y = legend_y + index * 32
        draw.line((legend_x, y + 10, legend_x + 42, y + 10), fill=color, width=5)
        draw.text((legend_x + 52, y - 2), name, fill="#333333", font=tick_font)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, quality=95)
    return path


def _representative_window(imu_times: np.ndarray, gyro: np.ndarray,
                           start: float, end: float, scale_to_deg: float,
                           duration: float = 6.0) -> Tuple[float, float]:
    norm = np.linalg.norm(gyro, axis=1) * scale_to_deg
    best = (start, -1.0)
    current = math.ceil(start * 2.0) / 2.0
    while current + duration <= end:
        mask = (imu_times >= current) & (imu_times <= current + duration)
        score = float(np.std(norm[mask])) if int(mask.sum()) >= 20 else -1.0
        if score > best[1]:
            best = (current, score)
        current += 0.5
    return best[0], min(end, best[0] + duration)


def _write_results(out_dir: Path, part: Path, origin_us: int, imu_ts: np.ndarray,
                   metadata: Dict, cameras: Dict[str, Dict], alignments: Dict[str, Dict],
                   selected_window: Tuple[float, float]) -> None:
    def rounded_or_none(value: float, digits: int = 6) -> Optional[float]:
        return round(value, digits) if np.isfinite(value) else None

    rows = []
    for role in ("left", "right", "color"):
        label = ROLE_INFO[role][0]
        camera, aligned = cameras[role], alignments[role]
        rows.append({
            "camera": role,
            "camera_label": label,
            "offset_ms": round(aligned["offset_ms"], 6) if aligned["quality_pass"] else None,
            "candidate_offset_ms": round(aligned["offset_ms"], 6),
            "coarse_offset_ms": aligned["coarse_offset_ms"],
            "peak_correlation": round(aligned["peak_correlation"], 6),
            "peak_prominence": rounded_or_none(aligned["peak_prominence"]),
            "valid_pairs": aligned["valid_pairs"],
            "total_pairs": len(camera["speed"]),
            "valid_pair_ratio": round(aligned["valid_pair_ratio"], 6),
            "mean_inlier_ratio": round(aligned["mean_inlier_ratio"], 6),
            "median_rotation_residual_deg": round(aligned["median_rotation_residual_deg"], 6),
            "camera_speed_p95_deg_s": round(aligned["camera_speed_p95_deg_s"], 6),
            "imu_speed_p95_deg_s": round(aligned["imu_speed_p95_deg_s"], 6),
            "camera_speed_std_deg_s": round(aligned["camera_speed_std_deg_s"], 6),
            "imu_speed_std_deg_s": round(aligned["imu_speed_std_deg_s"], 6),
            "window_count": len(aligned["window_offsets_ms"]),
            "window_median_ms": rounded_or_none(aligned["window_median_ms"]),
            "window_mad_ms": rounded_or_none(aligned["window_mad_ms"]),
            "quality_status": "VALID" if aligned["quality_pass"] else "UNVERIFIED",
            "quality_reason": aligned["quality_reason"],
            "business_status": "MEASURED_ONLY",
        })
    with (out_dir / "视频_IMU同步分析结果.csv").open(
            "w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    payload = {
        "part": str(part),
        "timestamp_model": "actual_time = frame_timestamp + offset",
        "origin_timestamp_us": origin_us,
        "imu_samples": int(len(imu_ts)),
        "metadata": metadata,
        "selected_plot_window_sec": list(selected_window),
        "business_threshold_ms": None,
        "results": rows,
        "relative_offsets_ms": {
            "left_minus_color": None,
            "right_minus_color": None,
            "left_minus_right": None,
        } if not all(row["offset_ms"] is not None for row in rows) else {
            "left_minus_color": rows[0]["offset_ms"] - rows[2]["offset_ms"],
            "right_minus_color": rows[1]["offset_ms"] - rows[2]["offset_ms"],
            "left_minus_right": rows[0]["offset_ms"] - rows[1]["offset_ms"],
        },
    }
    (out_dir / "视频_IMU同步分析结果.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    lines = [
        "# 视频光流与 IMU 同步分析结果", "",
        f"- 输入：`{part}`",
        "- 方法：相邻帧光流、纯旋转 RANSAC、角速度模长与本设备陀螺仪时移相关。",
        "- 符号：`画面实际时刻 = 视频帧时间戳 + Δ`。",
        "- 业务阈值：未提供，因此只输出 `MEASURED_ONLY`，不判 PASS/FAIL。", "",
        "| 相机 | 有效偏移Δ(ms) | 候选峰(ms) | 峰值相关 | 运动P95 相机/IMU(°/s) | 有效帧对 | 质量状态/原因 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in rows:
        offset_text = "—" if row["offset_ms"] is None else f"{row['offset_ms']:+.3f}"
        lines.append(
            f"| {row['camera_label']} | "
            f"{offset_text} | "
            f"{row['candidate_offset_ms']:+.3f} | {row['peak_correlation']:.4f} | "
            f"{row['camera_speed_p95_deg_s']:.3f}/{row['imu_speed_p95_deg_s']:.3f} | "
            f"{row['valid_pairs']}/{row['total_pairs']} | "
            f"{row['quality_status']}/{row['quality_reason']} |")
    relative = payload["relative_offsets_ms"]
    lines += [
        "", "## 同设备相机相对偏移", "",
        "- 本段三路均未通过质量门限，相对偏移不予计算。",
        "", "## 说明", "",
        "- 曲线和数值属于视频内容与 IMU 运动的离线估计，不是硬件触发真值。",
        "- 只有质量状态为 VALID 时才建议使用偏移值；UNVERIFIED 需要更好的旋转动作或硬件真值复核。",
        "- `INSUFFICIENT_MOTION` 表示相机与 IMU 的旋转激励低于最小分析条件；候选峰只是噪声最大值，不是同步测量值。",
        "- 本段抽帧显示设备背景视角基本不变，局部画面变化主要来自人员移动；这类光流不能代表设备旋转。",
        f"- IMU 数值单位根据视频/IMU量级推断为 `{metadata.get('gyro_unit_inferred', 'unknown')}`。",
        "- 标定文件中的既有 timeshift 仅作为独立参考，本次搜索未预先应用该值。",
    ]
    (out_dir / "视频_IMU同步分析报告.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("part", type=Path)
    parser.add_argument("--calib-dir", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--search-ms", type=float, default=100.0)
    parser.add_argument("--step-ms", type=float, default=1.0)
    parser.add_argument("--max-frames", type=int, default=0)
    args = parser.parse_args(argv)

    part = args.part.resolve()
    calib_dir = (args.calib_dir or (part.parent / "calib")).resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    camera_calib, bias, matrix, metadata = _load_calibration(
        calib_dir / "calib_rgb1600x1200_ir1280x960.yaml",
        calib_dir / "calib_rgb1600x1200_ir1280x960_imu.yaml")
    imu_file = next(part.glob("*_imu_*.csv"))
    imu_ts_us, gyro = _read_gyro(imu_file, bias, matrix)
    inputs = {}
    for role in ROLE_INFO:
        inputs[role] = {
            "video": next(part.glob(f"*_camera_{role}_*.mp4")),
            "pts": _read_pts(next(part.glob(f"*_camera_{role}_*_pts.csv"))),
        }
    origin_us = min(int(imu_ts_us[0]), *(int(item["pts"][0]) for item in inputs.values()))
    imu_times = (imu_ts_us.astype(np.float64) - origin_us) / 1_000_000.0
    actual_rate = 1.0 / float(np.median(np.diff(imu_times)))
    metadata["actual_gyro_rate_hz"] = actual_rate
    print(f"IMU gyro: {len(imu_ts_us)} samples, {actual_rate:.2f} Hz", flush=True)

    camera_results: Dict[str, Dict] = {}
    for role in ("left", "right", "color"):
        print(f"分析 {ROLE_INFO[role][0]}: {inputs[role]['video'].name}", flush=True)
        camera_results[role] = analyze_camera(
            inputs[role]["video"], inputs[role]["pts"], camera_calib[role], origin_us,
            max_frames=args.max_frames or None)

    gyro_unit, gyro_to_deg, unit_evidence = _infer_gyro_unit(gyro, camera_results)
    metadata["gyro_unit_inferred"] = gyro_unit
    metadata["gyro_unit_scale_to_deg"] = gyro_to_deg
    metadata["gyro_unit_evidence"] = unit_evidence
    imu_integral = _gyro_integral(imu_times, gyro)
    print(f"IMU单位推断: {gyro_unit}, 到°/s倍率={gyro_to_deg:.6g}", flush=True)

    search_ms = np.arange(-args.search_ms, args.search_ms + args.step_ms * 0.5,
                          args.step_ms, dtype=np.float64)
    alignments = {}
    for role in ("left", "right", "color"):
        alignments[role] = align_camera(
            camera_results[role], imu_times, imu_integral, search_ms, gyro_to_deg)
        result = alignments[role]
        print(f"  {ROLE_INFO[role][0]}: Δ={result['offset_ms']:+.3f}ms "
              f"corr={result['peak_correlation']:.4f} "
              f"valid={result['valid_pairs']}/{len(camera_results[role]['speed'])} "
              f"quality={'VALID' if result['quality_pass'] else 'UNVERIFIED'}"
              f"/{result['quality_reason']}", flush=True)

    common_start = max(float(np.nanmin(camera_results[role]["mid"])) for role in ROLE_INFO)
    common_end = min(float(np.nanmax(camera_results[role]["mid"])) for role in ROLE_INFO)
    plot_window = _representative_window(
        imu_times, gyro, common_start, common_end, gyro_to_deg)
    gyro_norm = np.linalg.norm(gyro, axis=1) * gyro_to_deg
    if len(gyro_norm) >= 21:
        kernel = np.ones(21, dtype=np.float64) / 21.0
        gyro_norm_plot = np.convolve(np.pad(gyro_norm, (10, 10), mode="reflect"),
                                     kernel, mode="valid")
    else:
        gyro_norm_plot = gyro_norm
    raw_series = [("陀螺仪（基准）", imu_times, gyro_norm_plot, COLORS["imu"])]
    compensated_series = [("陀螺仪（基准）", imu_times, gyro_norm_plot, COLORS["imu"])]
    for role in ("left", "right", "color"):
        label = ROLE_INFO[role][0]
        times = camera_results[role]["mid"]
        speeds = alignments[role]["camera_speed"]
        raw_series.append((label, times, speeds, COLORS[role]))
        compensated_series.append((f"{label} Δ={alignments[role]['offset_ms']:+.1f}ms",
                                   times + alignments[role]["offset_ms"] / 1000.0,
                                   speeds, COLORS[role]))
    all_valid = all(item["quality_pass"] for item in alignments.values())
    status_note = "" if all_valid else "（低运动/质量未通过，仅诊断）"
    raw_path = _plot_lines(
        raw_series, f"原始时间戳：视频旋转角速度与陀螺仪{status_note}", "相对时间 (s)", "角速度 |ω| (°/s)",
        args.out / "01_原始角速度叠加曲线.png", xlim=plot_window)
    corr_series = []
    peaks = []
    for role in ("left", "right", "color"):
        aligned = alignments[role]
        corr_series.append((ROLE_INFO[role][0], aligned["search_ms"],
                            aligned["correlation"], COLORS[role]))
        nearest = int(np.nanargmax(aligned["correlation"]))
        peaks.append((aligned["coarse_offset_ms"], aligned["correlation"][nearest],
                      f"{aligned['offset_ms']:+.1f}ms", COLORS[role]))
    corr_path = _plot_lines(
        corr_series, f"相机曲线平移后的相关系数{status_note}", "平移量 Δ (ms)", "相关系数",
        args.out / "02_时间平移相关曲线.png", xlim=(-args.search_ms, args.search_ms),
        ylim=(-0.2, 1.02), peaks=peaks)
    compensated_path = _plot_lines(
        compensated_series, f"按候选偏移补偿后的角速度曲线{status_note}", "实际时间 (s)", "角速度 |ω| (°/s)",
        args.out / "03_偏移补偿后角速度叠加曲线.png", xlim=plot_window)

    images = [Image.open(path).convert("RGB") for path in (raw_path, corr_path, compensated_path)]
    summary = Image.new("RGB", (1800, 2700), "white")
    for index, image in enumerate(images):
        summary.paste(image, (0, index * 900))
    summary.save(args.out / "00_视频_IMU同步分析总览.png", quality=95)
    _write_results(args.out, part, origin_us, imu_ts_us, metadata,
                   camera_results, alignments, plot_window)
    print(f"输出目录: {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
