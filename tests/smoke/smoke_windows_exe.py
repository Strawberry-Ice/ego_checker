"""Validate the real GUI-subsystem EXE, including headless CLI report generation."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import csv
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import re

from tests.fixtures.recording_fixture import create_recording_fixture


exe = Path(sys.argv[1]).resolve()
with exe.open('rb') as stream:
    stream.seek(0x3C)
    pe_offset = struct.unpack('<I', stream.read(4))[0]
    stream.seek(pe_offset)
    assert stream.read(4) == b'PE\0\0', 'Missing PE header'
    stream.seek(pe_offset + 24 + 68)
    subsystem = struct.unpack('<H', stream.read(2))[0]
assert subsystem == 2, f'Expected Windows GUI subsystem, got {subsystem}'

scratch = _REPOSITORY / 'build' / 'windows' / 'exe_smoke'
scratch.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='checker-exe-', dir=scratch) as temporary:
    root = Path(temporary)
    for name, include_drops, expected in (('normal', False, 0), ('dropped', True, 1)):
        data = create_recording_fixture(root / name / '录制输入', include_drops=include_drops)
        baseline = None
        for workers in (1, 2):
            out = root / name / f'分析输出_{workers}'
            log_root = exe.parent / 'log'
            before = set(log_root.glob('*.log'))
            completed = subprocess.run(
                [str(exe), '--cli', str(data), '--out', str(out), '--analysis-workers', str(workers)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=90,
            )
            assert completed.returncode == expected, f'{name}/{workers}: CLI returned {completed.returncode}'
            reports = list(out.glob('*.html'))
            assert len(reports) == 1, 'Expected one HTML report'
            assert list(out.iterdir()) == reports, 'Unexpected data or evidence export'
            text = reports[0].read_text(encoding='utf-8')
            assert 'part0_sync' in text and ('part1_drop' if include_drops else 'part1_sync') in text
            normalized = re.sub(r'(?<=生成时间: )\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?= ｜ 分析根目录:)',
                                '<generation-time>', text)
            if baseline is None:
                baseline = normalized
            else:
                assert baseline == normalized, f'{name}: serial and parallel HTML differ'
            logs = set(log_root.glob('*.log')) - before
            main_logs = {path for path in logs if path.name.startswith('analysis_')}
            assert len(main_logs) == 1, 'Expected one parent-owned analysis log; child must not start the application'
            actual_log = next(iter(main_logs)).read_text(encoding='utf-8-sig')
            assert f'实际进程数={workers}' in actual_log, 'Requested concurrency was reduced; packaged spawn is unverified'
            journals = logs - main_logs
            assert len(journals) == (workers if workers > 1 else 0), 'Missing worker journals'
            for path in journals:
                journal = path.read_text(encoding='utf-8-sig')
                assert all(event in journal for event in ('worker_started', 'worker_ready', 'worker_exit'))
                assert '20261118.1' in journal and 'paused.flag' in journal
    failed = subprocess.run(
        [str(exe), '--cli', str(root / 'missing-input')],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=90,
    )
    assert failed.returncode == 1, 'Invalid input should return a failure status'
print('GUI-subsystem EXE: serial/spawned normal/fault HTML equality and failure exit status verified')
