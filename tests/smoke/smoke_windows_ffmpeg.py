"""Run using pythonw.exe, exercising ffmpeg without a parent console."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import traceback
from unittest.mock import patch

import ego_checker.media.video as fe


out = Path('build/windows/ffmpeg-windowed')
out.mkdir(parents=True, exist_ok=True)
report = out.with_suffix('.json')
try:
    assert sys.stdout is None and sys.stderr is None, 'Expected windowed Python'
    assert ctypes.windll.kernel32.GetConsoleWindow() == 0, 'Unexpected parent console'
    video = out / 'input.mp4'
    subprocess.run(
        [fe.ffmpeg_command(), '-hide_banner', '-loglevel', 'error', '-y',
         '-f', 'lavfi', '-i', 'color=c=black:s=64x64:r=10:d=0.3',
         '-c:v', 'libx264', str(video)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=30,
    )
    original_popen = subprocess.Popen
    child_count = 0

    def hidden_child(*args, **kwargs):
        global child_count
        assert kwargs.get('creationflags', 0) & subprocess.CREATE_NO_WINDOW
        assert kwargs.get('stdin') == subprocess.DEVNULL
        child_count += 1
        return original_popen(*args, **kwargs)

    with patch.object(subprocess, 'Popen', hidden_child):
        assert fe.ffmpeg_available(), 'ffmpeg detection failed without a console'
        assert fe._capture_role_frames(video, {0: None, 1: None}, out / 'mp4', 'camera') == 2
        assert fe._decode_mcap_positions(video, {0: None, 1: None}, out / 'mcap', 'camera') == 2
        # 无控制台的 Windows Python 实际启动 FFmpeg，验证长筛选条件已离开命令行。
        large_selection = {i: None for i in range(10000, 22000, 2)}
        large_selection.update({0: None, 1: None})
        assert fe._capture_role_frames(video, large_selection, out / 'mp4-large', 'camera') == 2
    assert child_count == 5, f'Expected detection, probe and three decoders; got {child_count}'
    report.write_text(json.dumps({'ok': True, 'hidden_ffmpeg_children': child_count,
                                  'decoded_images': 6, 'large_selection_frames': len(large_selection)}),
                      encoding='utf-8')
except Exception:
    report.write_text(json.dumps({'ok': False, 'error': traceback.format_exc()}), encoding='utf-8')
    sys.exit(1)
