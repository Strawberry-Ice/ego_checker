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

    # 1) 无效 mcap: 应识别为 mcap part, 分析优雅失败不崩溃
    tmp = Path(tempfile.mkdtemp())
    d = tmp / "mcap_part"
    d.mkdir()
    (d / "bad.mcap").write_bytes(b"this is not a valid mcap file")

    parts, err = fc.discover_parts(tmp)
    print("parts:", [(p["name"], p.get("mcap") is not None) for p in parts])
    r = fc.analyze_part(parts[0])
    print("mcap part error:", r.error)
    print("overall_pass:", r.overall_pass)

    # 2) 混合目录: 有 mcap 应优先 mcap
    d2 = tmp / "mixed"
    d2.mkdir()
    (d2 / "rec.mcap").write_bytes(b"xxx")
    (d2 / "rec_camera_left.csv").write_text("frame_index,timestamp_us\n1,1700000000000000\n")
    parts2, err2 = fc.discover_parts(d2)
    print("mixed parts:", [(p["name"], p.get("mcap") is not None) for p in parts2])
    print("ALL OK")


if __name__ == '__main__':
    main()
