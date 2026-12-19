from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    import sys, os
    import tempfile
    from pathlib import Path
    import ego_checker.app.api as fc

    # 模拟带表头的 CSV: 表头占第1行, 数据从第2行开始
    tmp = Path(tempfile.mkdtemp())
    p = tmp / "camera_left.csv"
    lines = ["frame_index,timestamp_us"]
    base = 1700000000000000
    for i in range(3):
        lines.append(f"{i+1},{base + i*33333}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("CSV 文件内容:")
    for i, ln in enumerate(lines, 1):
        print(f"  行{i}: {ln}")

    ts, rows, err = fc.read_csv_timestamps(p)
    print("\n读取结果:")
    print("  timestamps[0] =", ts[0], "(首帧, 即CSV第2行)")
    print("  timestamps[-1] =", ts[-1], "(尾帧, 即CSV最后一行)")
    print("  rows =", rows, "(0基数据行下标; 对应CSV物理行号=行下标+2)")
    print("  首帧CSV物理行号 =", rows[0] + 2)
    print("  尾帧CSV物理行号 =", rows[-1] + 2)
    print("\n首帧/尾帧时间戳差值、帧数均取自跳过头后的数据:", ts[0], "→", ts[-1])


if __name__ == '__main__':
    main()
