from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
# -*- coding: utf-8 -*-
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sys
import tempfile
from pathlib import Path
from PySide6.QtWidgets import QApplication
import ego_checker.ui.window as gui
from tests.fixtures.recording_fixture import create_recording_fixture

app = QApplication([])
scratch = _REPOSITORY / 'build' / 'smoke'
scratch.mkdir(parents=True, exist_ok=True)
temporary = tempfile.TemporaryDirectory(prefix='checker-worker-', dir=scratch)
root = create_recording_fixture(Path(temporary.name) / 'recordings')
original = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
out = root  # 未指定输出 -> 默认根目录
params = dict(frame_count_ms=1, interval_ms=10, row_align_ms=10, cam_sync_ms=10,
              imu_sync_ms=1, rgb_drop_mult=1.5, imu_drop_mult=1.5)
options = dict(whitelist=None, capture_oos=False, capture_synced=False, sei_align=True)

logs = []
progs = []
failures = []
completed = []
worker = gui.AnalysisWorker(str(root), str(out), params, options)
worker.log.connect(logs.append)
worker.progress.connect(lambda n, i, t: progs.append((n, i, t)))
worker.failed.connect(failures.append)
worker.done.connect(lambda *args: completed.append(args))
worker.run()
assert not failures and len(completed) == 1, failures
assert [r.business_status for r in completed[0][0]] == ['PASS', 'FAIL']
assert len(completed[0]) == 3, completed[0]
assert Path(completed[0][1]) == out
report = Path(completed[0][2])
assert report.is_file() and report.suffix == '.html'
assert 'part0_sync' in report.read_text(encoding='utf-8')
assert 'part1_drop' in report.read_text(encoding='utf-8')
assert not (out / 'frame_dumps').exists(), 'Capture is disabled'
assert {p for p in root.rglob('*') if p.is_file()} == set(original) | {report}, 'Unexpected output files'
assert all(path.read_bytes() == content for path, content in original.items())

print("=== 运行时日志 (前20行) ===")
for l in logs[:20]:
    print(l)
print("...")
print("=== 进度最后3条 ===")
for p in progs[-3:]:
    print(p)
print("=== 输出到根目录? ===")
print("HTML:", report)
print("sei under source:", list((root / "sei_extracted").rglob("*.csv"))[:3])
print("DONE")
temporary.cleanup()
assert not Path(temporary.name).exists(), 'Temporary fixture was not removed'
