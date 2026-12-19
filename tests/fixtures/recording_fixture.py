"""Generate disposable CSV fixtures without storing test data in Git."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]

import csv
import json
from pathlib import Path
import subprocess


BASE_TIMESTAMP_US = 1_700_000_000_000_000
FPS = 30


def _write_csv(path: Path, timestamps) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["frame_index", "timestamp_us"])
        writer.writerows(enumerate(timestamps, start=1))


def create_recording_fixture(root: Path, *, include_drops: bool = True) -> Path:
    """Generate two disposable recording parts below the caller-owned directory."""
    imu_files = []
    for name, dropped_indices in (
        ("part0_sync", set()),
        ("part1_drop", {20, 21}) if include_drops else ("part1_sync", set()),
    ):
        directory = root / name
        camera = [BASE_TIMESTAMP_US + i * 1_000_000 // FPS for i in range(60)]
        right = [timestamp for i, timestamp in enumerate(camera) if i not in dropped_indices]
        imu = [BASE_TIMESTAMP_US + i * 1_000 for i in range(2_001)]
        _write_csv(directory / f"{name}_camera_left.csv", camera)
        _write_csv(directory / f"{name}_camera_right.csv", right)
        imu_path = directory / f"{name}_imu.csv"
        _write_csv(imu_path, imu)
        imu_files.append(imu_path.name)
    metadata = {
        "streams": {
            "imu": {
                "accel_enabled": True,
                "accel_sample_rate_hz": 1000,
                "gyro_enabled": True,
                "gyro_sample_rate_hz": 1000,
                "segments": [{"file": name} for name in imu_files],
            }
        }
    }
    (root / "meta_recording_fixture.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return root


def create_fixture_videos(root: Path) -> None:
    """Generate real videos for frame-capture checks; fail if FFmpeg cannot encode."""
    from ego_checker.media.video import ffmpeg_command

    for path in sorted(root.glob('*/*camera_*.csv')):
        with path.open(encoding='utf-8', newline='') as stream:
            count = sum(1 for _ in csv.DictReader(stream))
        subprocess.run(
            [ffmpeg_command(), '-hide_banner', '-loglevel', 'error', '-y',
             '-f', 'lavfi', '-i', f'testsrc=size=320x240:rate={FPS}',
             '-frames:v', str(count), '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
             str(path.with_suffix('.mp4'))],
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=30,
        )
