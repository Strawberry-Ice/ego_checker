from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
# -*- coding: utf-8 -*-
import sys
import tempfile
from pathlib import Path
import ego_checker.app.api as fc
import ego_checker.media.video as fe
from tests.fixtures.recording_fixture import create_recording_fixture, create_fixture_videos

temporary = tempfile.TemporaryDirectory(prefix='checker-extra-')
root = create_recording_fixture(Path(temporary.name) / 'recordings')
create_fixture_videos(root)

parts, err = fc.discover_parts(root)
assert not err and len(parts) == 2, err
print("parts:", [(p["name"], list(p["cameras"].keys())) for p in parts])

# 生成的视频没有 SEI 时间戳，应跳过对齐判定且不生成空 CSV。
for p in parts:
    r = fc.analyze_part(p)
    cam_ts = {role: c.timestamps for role, c in r.cameras.items()}
    print(f"\nPart {r.name}: 视频文件 {list(fe.find_camera_mp4s(p['path']).keys())}")
    sei_res = fe.run_sei_alignment(p["path"], cam_ts, Path(temporary.name) / 'sei_test' / r.name, log=print)
    assert sei_res and all(v['count'] == 0 and v['mismatch'] == -1 for v in sei_res.values())
    print("  SEI res:", {k: {kk: vv for kk, vv in v.items() if kk not in ('only_sei','only_csv')} for k, v in sei_res.items()})

# 帧截取
print("\n--- 帧截取 ---")
p = parts[0]
r = fc.analyze_part(p)
oos_map = {}
for role, sr in r.cam_sync.items():
    if sr.abnormal:
        oos_map[role] = [a.row_index for a in sr.abnormal]
synced_map = {}
for role, c in r.cameras.items():
    n = c.count
    if n:
        synced_map[role] = sorted(set(round((n - 1) * k / 9) for k in range(10)))
print("oos frames:", {k: len(v) for k, v in oos_map.items()},
      "synced frames:", {k: len(v) for k, v in synced_map.items()})
groups = [{role: indices[i] for role, indices in synced_map.items()} for i in range(10)]
st = fe.capture_part_frames(p["path"], Path(temporary.name) / 'frames' / r.name,
                            oos_map, groups, log=print)
print("capture result:", st)
assert st['synced'] and all(count == 10 for count in st['synced'].values()), st
temporary.cleanup()
