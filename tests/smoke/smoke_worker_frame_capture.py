from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
# -*- coding: utf-8 -*-
# 完整管线验证: 直接驱动 AnalysisWorker.run() (含 SEI + 帧截取 + 报告)
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sys
import tempfile
from pathlib import Path
from PySide6.QtWidgets import QApplication
import ego_checker.ui.window as gui
from tests.fixtures.recording_fixture import create_recording_fixture, create_fixture_videos

app = QApplication([])
scratch = _REPOSITORY / 'build' / 'smoke'
scratch.mkdir(parents=True, exist_ok=True)
temporary = tempfile.TemporaryDirectory(prefix='checker-worker-', dir=scratch)
root = create_recording_fixture(Path(temporary.name) / 'recordings')
create_fixture_videos(root)
out = root / "fsync_output_pipeline"
params = dict(frame_count_ms=1, interval_ms=10, row_align_ms=10, cam_sync_ms=10,
              imu_sync_ms=1, rgb_drop_mult=1.5, imu_drop_mult=1.5)
options = dict(whitelist=None, capture_oos=True, capture_synced=True, sei_align=True)

logs = []
failures = []
completed = []
worker = gui.AnalysisWorker(str(root), str(out), params, options)
worker.log.connect(logs.append)
worker.failed.connect(failures.append)
worker.done.connect(lambda *args: completed.append(args))
worker.run()  # 直接同步运行
assert not failures and len(completed) == 1, failures
assert [r.business_status for r in completed[0][0]] == ['PASS', 'FAIL']
assert len(completed[0]) == 3, completed[0]
assert Path(completed[0][1]) == out
report = Path(completed[0][2])
assert report.is_file() and report.suffix == '.html'
assert 'part0_sync' in report.read_text(encoding='utf-8')
assert 'part1_drop' in report.read_text(encoding='utf-8')
assert {path.name for path in out.iterdir()} == {report.name, 'frame_dumps'}
assert len(list((out / 'frame_dumps').rglob('*.jpg'))) == 48
capture_root = out / 'frame_dumps'
assert not (capture_root / 'part0_sync').exists()
for result in completed[0][0]:
    if result.cam_sync and any(sync.abnormal for sync in result.cam_sync.values()):
        assert list((capture_root / 'out_of_sync' / result.name).glob('OOS_base_*'))
    assert list((capture_root / 'synced' / result.name).glob('Group*'))

print("=== log tail ===")
for l in logs[-15:]:
    print(l)

print("\n=== outputs ===")
for f in sorted(out.rglob("*")):
    if f.is_file():
        print(" ", f.relative_to(out), f.stat().st_size)
print("DONE")
temporary.cleanup()
assert not Path(temporary.name).exists(), 'Temporary fixture was not removed'
