from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    # 生成小型合成 mcap (2 相机视频 + IMU) 并验证提取与检查
    import sys, os
    import tempfile
    from pathlib import Path
    import ego_checker.app.api as fc
    import ego_checker.media.video as fe

    BASE = 1700000000000000


    def varint(n):
        out = b""
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out += bytes([b | 0x80])
            else:
                out += bytes([b])
                return out


    def video_msg(ts):
        """foxglove.CompressedVideo: field3=data(含timestamp_us), field4=format."""
        payload = b"timestamp_us=" + str(ts).encode()
        return b"\x1a" + varint(len(payload)) + payload + b"\x22" + varint(4) + b"h264"


    def imu_msg(ts):
        """IMU 消息: 数据含 'timestamp_us':N 以便提取."""
        return b'{"timestamp_us":' + str(ts).encode() + b"}"
        # 兜底用 log_time, 也可返回任意字节


    def build_mcap(path, n=60):
        from mcap.writer import Writer
        with open(path, "wb") as f:
            w = Writer(f)
            w.start()
            sch = w.register_schema("CompressedVideo", "protobuf", b"schema-data")
            ch_left = w.register_channel("/devices/EGO/camera/left", "protobuf", sch)
            ch_right = w.register_channel("/devices/EGO/camera/right", "protobuf", sch)
            imu_sch = w.register_schema("Imu", "jsonschema", b"{}")
            ch_imu = w.register_channel("/devices/EGO/imu", "json", imu_sch)
            for i in range(n):
                t = BASE + i * 33333
                w.add_message(ch_left, t * 1000, video_msg(t), t * 1000)
                w.add_message(ch_right, t * 1000, video_msg(t), t * 1000)
            for i in range(2000):
                t = BASE + i * 1000
                w.add_message(ch_imu, t * 1000, imu_msg(t), t * 1000)
            w.finish()


    tmp = Path(tempfile.mkdtemp())
    mc = tmp / "synth.mcap"
    build_mcap(mc)

    # 直接测提取
    cams, imu = fe.extract_mcap_timestamps(mc)
    print("extracted roles:", {k: len(v) for k, v in cams.items()}, "imu:", len(imu))

    # 走 discover_parts + analyze_part
    parts, err = fc.discover_parts(tmp)
    print("parts:", [(p["name"], p.get("mcap") is not None) for p in parts])
    r = fc.analyze_part(parts[0])
    print("overall_pass:", r.overall_pass, " error:", r.error)
    print("frame_count:", r.frame_count.passed, " imu_drop:", r.imu_drop.passed if r.imu_drop else None)
    print("cam_sync:", {k: (v.passed, v.max_diff_us) for k, v in r.cam_sync.items()})
    print("imu_sync:", {k: (v.passed, v.max_diff_us) for k, v in r.imu_sync.items()})
    print("DONE")


if __name__ == '__main__':
    main()
