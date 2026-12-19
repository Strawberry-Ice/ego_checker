"""流式跨段同步补偿：相机与 IMU 的首尾异常必须被相邻段边界样本补查通过."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.context import apply_streamed_triplet
from ego_checker.analysis.timing import check_cam_sync, check_imu_sync
from ego_checker.app.analyzer import extract_boundary_samples
from ego_checker.domain.models import CameraData, PartResult


def _segment(number, cam_times, imu_start, imu_count, *, imu_step=1_000):
    """构造一个已做段内同步检查的分段；相机时间戳显式给出."""
    directory = Path(f'/data/part{number:04d}')
    cam_file = directory / f'dev_camera_left_part{number:04d}.csv'
    imu_file = directory / f'dev_imu_part{number:04d}.csv'
    part = {'name': f'part{number:04d}', 'path': directory,
            'cameras': {'left': [str(cam_file)]}, 'imu': [str(imu_file)],
            'mcap': None}
    result = PartResult(name=part['name'], path=directory)
    result.cameras['left'] = CameraData(
        role='left', label='left', file=cam_file,
        timestamps=list(cam_times), rows=list(range(len(cam_times))))
    result.imu = [imu_start + i * imu_step for i in range(imu_count)]
    result.imu_frequency_hz = 1000.0
    result.imu_sync = check_imu_sync(result.cameras, result.imu,
                                     threshold_us=1000)
    for role, sr in result.imu_sync.items():
        result.checks[f'imu_sync_{role}'] = sr.passed
    extract_boundary_samples(result)
    return part, result


def _add_right(segment, right_times):
    """给分段补一路 right 相机并重新做段内相机同步."""
    part, result = segment
    left = result.cameras['left']
    right = CameraData(role='right', label='right',
                       file=left.file.with_name(left.file.name.replace('left', 'right')),
                       timestamps=list(right_times),
                       rows=list(range(len(right_times))))
    result.cameras['right'] = right
    result.cam_sync = check_cam_sync(result.cameras, threshold_us=1000)
    for role, sr in result.cam_sync.items():
        result.checks[f'cam_sync_{role}'] = sr.passed
    extract_boundary_samples(result)


class StreamedImuCompensationTests(unittest.TestCase):
    def test_previous_tail_resolves_head_anomaly(self):
        # 段1首帧 98_900 早于本段 IMU 起点 100_000，最近邻差 1100µs 超阈；
        # 其余帧都在本段 IMU 覆盖内。段0 IMU 尾部含 99_000，补查后差 100µs。
        prev = _segment(0, [5_000, 38_333], imu_start=0, imu_count=100)
        current = _segment(1, [98_900, 132_233, 165_566],
                           imu_start=100_000, imu_count=100)
        self.assertFalse(current[1].checks['imu_sync_left'])
        self.assertEqual(current[1].imu_sync['left'].over_count, 1)
        self.assertTrue(current[1].imu_sync['left'].edge_queries)
        apply_streamed_triplet(prev, current, None, {})
        self.assertTrue(current[1].checks['imu_sync_left'],
                        current[1].imu_sync['left'].detail)
        self.assertFalse(current[1].imu_sync['left'].abnormal)
        self.assertTrue(current[1].imu_sync['left'].context_matches)

    def test_next_head_resolves_tail_anomaly(self):
        # 段0末帧 100_400 晚于本段 IMU 终点 99_000，差 1400µs 超阈；
        # 段1 IMU 头部含 100_000，补查后差 400µs 应判 PASS。
        current = _segment(0, [5_000, 38_333, 100_400],
                           imu_start=0, imu_count=100)
        following = _segment(1, [133_733, 167_066],
                             imu_start=100_000, imu_count=100)
        self.assertFalse(current[1].checks['imu_sync_left'])
        self.assertEqual(current[1].imu_sync['left'].over_count, 1)
        apply_streamed_triplet(None, current, following, {})
        self.assertTrue(current[1].checks['imu_sync_left'],
                        current[1].imu_sync['left'].detail)


def _shifted_pair(number, left_times, right_times, imu_start, imu_count):
    """基准 left 与对端 right 时间轴错开的分段（模拟多设备切割相位差）."""
    segment = _segment(number, left_times, imu_start=imu_start, imu_count=imu_count)
    _add_right(segment, right_times)
    return segment


class StreamedCameraCompensationTests(unittest.TestCase):
    def test_previous_tail_resolves_head_anomaly(self):
        # 对端 right 比基准 left 早约 170ms 开始：段1 right 头 5 帧在本段
        # left 池中无近邻（超阈），查询点早于本段 left 池起点 → previous 待补；
        # 段0 left 尾部覆盖这些查询点（差 ≤100µs），补查后应判 PASS。
        prev = _shifted_pair(
            0, [200_000 + i * 33_333 for i in range(6)],
            [200_100 + i * 33_333 for i in range(6)],
            imu_start=0, imu_count=400)
        current = _shifted_pair(
            1, [371_000 + i * 33_333 for i in range(6)],
            [200_100, 233_433, 266_766, 300_100, 333_433]
            + [370_900 + i * 33_333 for i in range(6)],
            imu_start=400_000, imu_count=200)
        self.assertFalse(current[1].checks['cam_sync_left'])
        self.assertEqual(current[1].cam_sync['left'].over_count, 5)
        apply_streamed_triplet(prev, current, None, {})
        self.assertTrue(current[1].checks['cam_sync_left'],
                        current[1].cam_sync['left'].detail)
        self.assertFalse(current[1].cam_sync['left'].abnormal)
        self.assertEqual(current[1].cam_sync['left'].context_hits, 5)

    def test_split_direction_dispatch_keeps_both_compensations(self):
        # 滑动窗口先把 current 作为 following 补 previous（对照中间段），
        # 再作为中间段补 next；后一次单方向下发不得覆盖前一次的补偿。
        prev = _shifted_pair(
            0, [200_000 + i * 33_333 for i in range(6)],
            [200_100 + i * 33_333 for i in range(6)],
            imu_start=0, imu_count=400)
        current = _shifted_pair(
            1, [371_000 + i * 33_333 for i in range(6)],
            [200_100, 233_433, 266_766, 300_100, 333_433]
            + [370_900 + i * 33_333 for i in range(7)],
            imu_start=400_000, imu_count=250)
        following = _shifted_pair(
            2, [570_900 + i * 33_333 for i in range(6)],
            [571_000 + i * 33_333 for i in range(6)],
            imu_start=650_000, imu_count=200)
        # current right 末帧 570_899 晚于本段 left 终点 537_665（超阈）→ next 待补；
        # following left 首帧 570_900 与查询点差 1µs，补查后应通过。
        self.assertFalse(current[1].checks['cam_sync_left'])
        # 第一次：current 作为 following，previous 对照中间段 prev 补查。
        apply_streamed_triplet(None, prev, current, {})
        self.assertEqual(current[1].cam_sync['left'].context_hits, 5)
        # 第二次：current 作为中间段，只补 next（previous 邻居缺失）。
        apply_streamed_triplet(None, current, following, {})
        self.assertTrue(current[1].checks['cam_sync_left'],
                        current[1].cam_sync['left'].detail)
        self.assertFalse(current[1].cam_sync['left'].abnormal)


class StreamedMultiDeviceImuTests(unittest.TestCase):
    def test_devices_are_compensated_in_isolation(self):
        # 多设备：各设备相机只允许匹配本设备 IMU 候选，不得跨设备借样本。
        def segment(number, offset):
            directory = Path(f'/data/part{number:04d}')
            part = {'name': f'part{number:04d}', 'path': directory,
                    '_multi_device': True,
                    'cameras': {}, 'imu': [], 'mcap': None}
            result = PartResult(name=part['name'], path=directory,
                                multi_device=True)
            for device, delta in (('EGO', 0), ('Wrist', 500_000)):
                role = f'left__{device}'
                cam_file = directory / f'{device}_camera_left_part{number:04d}.csv'
                start = offset + delta
                times = ([start - 1_100] if offset else []) \
                    + [start + 33_333 * i for i in range(4)]
                result.cameras[role] = CameraData(
                    role=role, label=role, file=cam_file,
                    timestamps=times, rows=list(range(len(times))))
                result.camera_device_by_role[role] = device
                imu_start = offset + delta
                result.imu_by_device[device] = [imu_start + i * 1_000
                                                for i in range(100)]
                result.imu_frequency_hz_by_device[device] = 1000.0
                result.imu_row_by_timestamp_by_device[device] = {
                    t: i for i, t in enumerate(result.imu_by_device[device])}
            for device in ('EGO', 'Wrist'):
                cams = {role: cam for role, cam in result.cameras.items()
                        if result.camera_device_by_role[role] == device}
                result.imu_sync.update(check_imu_sync(
                    cams, result.imu_by_device[device], threshold_us=1000))
            for role, sr in result.imu_sync.items():
                result.checks[f'imu_sync_{role}'] = sr.passed
            extract_boundary_samples(result)
            return part, result

        prev = segment(0, 0)
        current = segment(1, 100_000)
        for sr in current[1].imu_sync.values():
            self.assertFalse(sr.passed)
            self.assertEqual(sr.over_count, 1)
        apply_streamed_triplet(prev, current, None, {})
        for sr in current[1].imu_sync.values():
            self.assertTrue(sr.passed, sr.detail)
            self.assertEqual(sr.context_hits, 1)
        # 上下文按设备/方向索引，边界样本与源行号都来自本设备。
        self.assertEqual(set(current[1].imu_sync_context), {'EGO', 'Wrist'})
        for device, samples in current[1].imu_sync_context.items():
            sample = samples['previous']
            delta = 0 if device == 'EGO' else 500_000
            self.assertEqual(sample.timestamps_us[-1], 99_000 + delta)
            self.assertEqual(sample.row_indices[-1], 99)


if __name__ == '__main__':
    unittest.main()