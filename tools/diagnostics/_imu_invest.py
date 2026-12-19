from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    import sys, os
    import glob
    from pathlib import Path
    import ego_checker.app.api as fc

    import argparse
    parser = argparse.ArgumentParser(description='分析单个IMU CSV的间隔')
    parser.add_argument('imu_csv', type=Path)
    csvs = [str(parser.parse_args().imu_csv)]
    ts, _, _ = fc.read_csv_timestamps(Path(csvs[0]))
    ts = fc.normalize_ts(ts)
    ts = sorted(set(ts))
    print("n=", len(ts), " first=", ts[0], " last=", ts[-1])
    gaps = [ts[i + 1] - ts[i] for i in range(len(ts) - 1)]
    over1500 = [g for g in gaps if g > 1500]
    over1000 = [g for g in gaps if g > 1000]
    print("总间隔数=", len(gaps), " >1500us=", len(over1500), " >1000us=", len(over1000))
    print("max间隔=", max(gaps) if gaps else 0)
    print("数据平均间隔=", fc.compute_expected_interval(ts), " 1/检测频率=", fc.expected_interval_us(ts))
    # 固定1.5ms, expected=数据平均
    exp_avg = fc.compute_expected_interval(ts)
    lost = 0
    for g in over1500:
        lost += min(max(1, round(g / max(1.0, exp_avg)) - 1), len(ts))
    print("固定1.5ms阈值(expected=数据平均): 事件=", len(over1500), " 丢失=", lost)
    # 固定1.5ms, expected=1ms(1/1000)
    lost2 = 0
    for g in over1500:
        lost2 += min(max(1, round(g / 1000.0) - 1), len(ts))
    print("固定1.5ms阈值(expected=1ms): 事件=", len(over1500), " 丢失=", lost2)


if __name__ == '__main__':
    main()
