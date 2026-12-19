from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    import sys, os
    import ego_checker.app.api as fc

    # 30fps 合成
    base = 1700000000000000
    ts30 = [base + i * 33333 for i in range(120)]
    print("30fps rate=", fc.auto_detect_rate(ts30),
          "expected_us=", fc.expected_interval_us(ts30),
          "expected_ms=", fc.expected_interval_us(ts30)/1000)

    # 60fps
    ts60 = [base + i * 16667 for i in range(120)]
    print("60fps rate=", fc.auto_detect_rate(ts60),
          "expected_ms=", fc.expected_interval_us(ts60)/1000)

    # part0042 实测
    import glob
    from pathlib import Path
    import argparse
    parser = argparse.ArgumentParser(description='比较合成帧率和可选CSV帧率')
    parser.add_argument('camera_csv', nargs='?', type=Path)
    args = parser.parse_args()
    csvs = [str(args.camera_csv)] if args.camera_csv else []
    if csvs:
        ts, rows, e = fc.read_csv_timestamps(Path(csvs[0]))
        ts = fc.normalize_ts(ts)
        print("part0042 left: rate=", fc.auto_detect_rate(ts),
              "expected_ms=", fc.expected_interval_us(ts)/1000)
    print("DONE")


if __name__ == '__main__':
    main()
