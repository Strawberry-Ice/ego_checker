"""帧截取的 Windows 长命令故障注入，以及真实 FFmpeg 输出与资源清理回归。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from concurrent.futures import ThreadPoolExecutor
import ast
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ego_checker.media.video as fe


class FrameCaptureCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fsync test 中文 ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def fake_decode(self, argv, **kwargs):
        # 替代故障注入：旧实现的大量帧号导致与现场相同的 WinError 206。
        command = subprocess.list2cmdline(argv)
        if len(command.encode("utf-16-le")) // 2 + 1 > 32767:
            raise OSError(206, "[WinError 206] 文件名或扩展名太长。")
        self.assertNotIn("-vf", argv)
        filter_file = Path(argv[argv.index("-filter_script:v") + 1])
        self.assertTrue(filter_file.is_file())
        self.filters.append((filter_file, filter_file.read_text(encoding="utf-8")))
        self.assertLess(len(command), 2000)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        for number, content in self.images.items():
            (filter_file.parent / f"f_{number:05d}.jpg").write_bytes(content)
        return self.process

    def prepare_fake(self, *, returncode=0):
        from unittest.mock import Mock
        self.filters = []
        self.images = {}
        self.process = Mock(returncode=returncode)

    def test_many_frames_keep_full_filter_but_short_windows_command(self):
        self.prepare_fake()
        indexes = list(range(0, 12000, 2))
        first, last = indexes[0], indexes[-1]
        self.images = {0: b"first" * 30, len(indexes) - 1: b"last" * 40}
        groups = {i: None for i in reversed(indexes)}
        groups[last] = ["Group1", "Group2"]
        with patch.object(fe.subprocess, "Popen", side_effect=self.fake_decode), \
                patch.object(fe, "_ffmpeg_vfr_args", return_value=["-vsync", "0"]):
            count = fe._capture_role_frames(self.root / "input 中文.mp4", groups,
                                           self.root / "output", "left")
        self.assertEqual(count, 3)
        filter_file, body = self.filters[0]
        self.assertGreater(len(body), 32767)
        self.assertTrue(body.startswith("select="))
        self.assertEqual([int(index) for index in re.findall(r"eq\(n\\,(\d+)\)", body)], indexes)
        self.assertEqual((self.root / "output" / f"left_f{first:05d}.jpg").read_bytes(), self.images[0])
        for group in ("Group1", "Group2"):
            self.assertEqual((self.root / "output" / group / f"left_f{last:05d}.jpg").read_bytes(),
                             self.images[len(indexes) - 1])
        self.assertFalse(filter_file.parent.exists())

    def test_failed_decoder_cleans_filter_without_success(self):
        self.prepare_fake(returncode=1)
        messages = []
        with patch.object(fe.subprocess, "Popen", side_effect=self.fake_decode), \
                patch.object(fe, "_ffmpeg_vfr_args", return_value=["-vsync", "0"]):
            count = fe._capture_role_frames(self.root / "input.mp4", {3: None},
                                           self.root / "output", "left", log=messages.append)
        self.assertEqual(count, 0)
        self.assertTrue(any("ffmpeg 失败" in message for message in messages))
        self.assertFalse(self.filters[0][0].parent.exists())

    def test_timeout_kills_reaps_and_cleans_filter(self):
        self.prepare_fake()
        self.process.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 1), None]
        with patch.object(fe.subprocess, "Popen", side_effect=self.fake_decode), \
                patch.object(fe, "_ffmpeg_vfr_args", return_value=["-vsync", "0"]):
            count = fe._capture_role_frames(self.root / "input.mp4", {3: None},
                                           self.root / "output", "left", timeout=1)
        self.assertEqual(count, 0)
        self.process.kill.assert_called_once_with()
        self.assertEqual(self.process.wait.call_count, 2)
        self.assertFalse(self.filters[0][0].parent.exists())

    def test_process_start_error_cleans_filter_and_preserves_error(self):
        filters = []

        def cannot_start(argv, **kwargs):
            filters.append(Path(argv[argv.index("-filter_script:v") + 1]))
            raise FileNotFoundError("ffmpeg missing")

        with patch.object(fe.subprocess, "Popen", side_effect=cannot_start), \
                patch.object(fe, "_ffmpeg_vfr_args", return_value=["-vsync", "0"]):
            with self.assertRaisesRegex(FileNotFoundError, "ffmpeg missing"):
                fe._capture_role_frames(self.root / "input.mp4", {0: None}, self.root / "output", "left")
        self.assertFalse(filters[0].parent.exists())

    def test_empty_selection_does_not_start_decoder_or_create_output(self):
        with patch.object(fe.subprocess, "Popen") as popen:
            count = fe._capture_role_frames(self.root / "input.mp4", {}, self.root / "output", "left")
        self.assertEqual(count, 0)
        popen.assert_not_called()
        self.assertFalse((self.root / "output").exists())

    def test_balanced_expression_preserves_selection_and_bounds_depth(self):
        # 独立解析表达式，核对选中/未选中帧，并模拟 FFmpeg 8 的 100 层限制。
        indexes = [0, 3, 7] + list(range(10000, 22000, 2))
        expression = fe._frame_select_expression(indexes)
        tree = ast.parse(expression.replace("\\,", ","), mode="eval")

        def depth(node):
            return 1 + max((depth(child) for child in ast.iter_child_nodes(node)), default=0)

        self.assertLess(depth(tree), 30)
        selected = set(indexes)
        code = compile(tree, "<frame select>", "eval")
        for index in (0, 1, 2, 3, 4, 7, 8, 9999, 10000, 10001, 21998, 21999, 22000):
            self.assertEqual(eval(code, {"__builtins__": {}, "eq": lambda a, b: int(a == b)},
                                  {"n": index}), int(index in selected))
        self.assertEqual(fe._frame_select_expression([]), "0")
        self.assertEqual(fe._frame_select_expression([4]), "eq(n\\,4)")

    def test_gui_finishes_reports_after_many_abnormal_frame_captures(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        import ego_checker.app.api as core
        import ego_checker.ui.window as gui

        app = QApplication.instance() or QApplication([])
        source = self.root / "recording"
        source.mkdir()
        for role, offset in (("left", 0), ("right", 16000)):
            name = f"EGO_SN_20261008_120000_camera_{role}_part0001"
            with (source / f"{name}_pts.csv").open("w", encoding="utf-8") as stream:
                stream.write("timestamp_us\n")
                for index in range(6000):
                    stream.write(f"{1700000000000000 + index * 33333 + offset}\n")
            # 本用例注入子进程边界，不将占位视频称为真实解码证据。
            (source / f"{name}.mp4").touch()
        params = {"cam_sync_ms": 1.0}
        baseline, error = core.run_analysis(source, params)
        self.assertFalse(error)
        self.prepare_fake()
        self.images = {0: b"first" * 30}
        done, failed = [], []
        worker = gui.AnalysisWorker(str(source), str(self.root / "reports"), params,
                                    {"capture_oos": True, "capture_synced": True,
                                     "synced_groups": 10})
        worker.done.connect(lambda *args: done.append(args))
        worker.failed.connect(failed.append)
        with patch.object(fe.subprocess, "Popen", side_effect=self.fake_decode), \
                patch.object(fe, "_ffmpeg_vfr_args", return_value=["-vsync", "0"]):
            worker.run()
        self.assertFalse(failed)
        self.assertEqual(len(done), 1)
        self.assertTrue(any(len(body) > 32767 for _, body in self.filters))
        self.assertEqual([r.checks for r in done[0][0]], [r.checks for r in baseline])
        self.assertFalse(done[0][0][0].overall_pass)  # 数据真异常不能被工具修复放过。
        for output in done[0][2:4]:
            self.assertGreater(Path(output).stat().st_size, 0)
        self.assertTrue(all(not file.parent.exists() for file, _ in self.filters))


@unittest.skipUnless(shutil.which("ffmpeg") or Path(fe.__file__).with_name("ffmpeg.exe").is_file(),
                     "需要本机或打包的 FFmpeg 才能验证真实解码结果")
class RealFrameCaptureTests(unittest.TestCase):
    def test_mcap_repeated_timestamps_capture_each_real_picture(self):
        from mcap.writer import Writer
        with tempfile.TemporaryDirectory(prefix="mcap real 中文 ") as temporary:
            root = Path(temporary)
            raw = root / "source.h264"
            subprocess.run([fe.ffmpeg_command(), "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "testsrc2=s=64x64:r=3:d=1",
                            "-c:v", "libx264", "-threads", "1", "-x264-params",
                            "aud=1:keyint=1:repeat-headers=1", "-f", "h264", str(raw)],
                           capture_output=True, timeout=30, check=True, **fe._ffmpeg_process_options())
            encoded = raw.read_bytes()
            starts = [match.start() for match in re.finditer(b"\x00\x00\x00?\x01\x09", encoded)]
            self.assertEqual(len(starts), 3)
            self.assertEqual(starts[0], 0)
            starts.append(len(encoded))
            source = root / "recording.mcap"
            timestamps = [100, 100, 101]
            with source.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema("foxglove.CompressedVideo", "protobuf", b"synthetic-schema")
                channel = writer.register_channel("/camera/left", "protobuf", schema)

                def varint(value):
                    encoded = bytearray()
                    while value > 0x7f:
                        encoded.append((value & 0x7f) | 0x80)
                        value >>= 7
                    encoded.append(value)
                    return bytes(encoded)

                for index, timestamp in enumerate(timestamps):
                    text = b"timestamp_us=" + str(timestamp).encode()
                    sei = b"\0\0\0\1\x06\x05" + bytes([16 + len(text)]) + b"EGO-4B000000_0L," + text + b"\x80"
                    video_payload = sei + encoded[starts[index]:starts[index + 1]]
                    length = bytearray()
                    size = len(video_payload)
                    while size >= 128:
                        length.append((size & 127) | 128)
                        size >>= 7
                    length.append(size)
                    seconds, micros = divmod(timestamp, 1_000_000)
                    stamp = b"\x08" + varint(seconds) + b"\x10" + varint(micros * 1000)
                    message = (b"\x0a" + varint(len(stamp)) + stamp
                               + b"\x12\x19camera_left_optical_frame"
                               + b"\x1a" + length + video_payload + b"\x22\x04h264")
                    writer.add_message(channel, 42, message, 42)
                writer.finish()
            original = source.read_bytes()
            expected = root / "expected"
            expected.mkdir()
            subprocess.run([fe.ffmpeg_command(), "-hide_banner", "-loglevel", "error", "-y",
                            "-i", str(raw), "-q:v", "2", "-start_number", "0", str(expected / "f_%05d.jpg")],
                           capture_output=True, timeout=30, check=True, **fe._ffmpeg_process_options())
            pictures = [(expected / f"f_{index:05d}.jpg").read_bytes() for index in range(3)]
            self.assertEqual(len(set(pictures)), 3)
            messages = []
            captured = root / "captured"
            result = fe.capture_mcap_frames(
                source, {"left_rgb": timestamps}, {"left_rgb": [1]},
                [{"left_rgb": index} for index in range(3)], captured, log=messages.append)
            self.assertEqual(result, {"oos": {"left_rgb": 1}, "synced": {"left_rgb": 3}}, messages)
            for index, picture in enumerate(pictures):
                actual = captured / "synced" / f"Group{index + 1}" / f"left_rgb_f{index:05d}.jpg"
                self.assertTrue(actual.is_file(), f"缺少第{index}个源画面：{actual}")
                self.assertEqual(actual.read_bytes(), picture)
            self.assertEqual((captured / "out_of_sync/left_rgb/left_rgb_f00001.jpg").read_bytes(), pictures[1])
            self.assertEqual(source.read_bytes(), original)

    def test_four_parallel_roles_select_expected_frames_and_groups(self):
        with tempfile.TemporaryDirectory(prefix="fsync real 中文 ") as tmp:
            root = Path(tmp)
            video = root / "input 中文.mp4"
            subprocess.run([fe.ffmpeg_command(), "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=0.8",
                            "-c:v", "libx264", "-threads", "1", str(video)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
                           check=True, **fe._ffmpeg_process_options())
            expected = root / "expected"
            expected.mkdir()
            subprocess.run([fe.ffmpeg_command(), "-hide_banner", "-loglevel", "error", "-y",
                            "-i", str(video), "-vsync", "0", "-q:v", "2", "-start_number", "0",
                            str(expected / "f_%05d.jpg")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
                           check=True, **fe._ffmpeg_process_options())
            # 用完整解码的第 0/3/7 帧作独立对照，不复制被测 select 表达式。
            messages = []
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(fe._capture_role_frames, video,
                                       {7: ["Group1", "Group2"], 0: None, 3: None},
                                       root / "captured" / role, role, messages.append, 30)
                           for role in ("left", "right", "side_left", "side_right")]
                self.assertEqual([future.result() for future in futures], [4, 4, 4, 4], messages)
            for role in ("left", "right", "side_left", "side_right"):
                for index, groups in ((0, [""]), (3, [""]), (7, ["Group1", "Group2"])):
                    for group in groups:
                        actual = root / "captured" / role / group / f"{role}_f{index:05d}.jpg"
                        self.assertEqual(actual.read_bytes(), (expected / f"f_{index:05d}.jpg").read_bytes())
            # 让真实 FFmpeg 解析超过 Windows 命令行上限的筛选文件。
            # 末尾帧号超出短视频，只有前面三帧应输出，不能产生多余图片。
            large_groups = {index: None for index in range(10000, 22000, 2)}
            large_groups.update({0: None, 3: None, 7: None})
            large_out = root / "large"
            # 实际 Windows FFmpeg 失败时保留退出码和 stderr，避免只看到零张图片。
            original_popen = subprocess.Popen
            children = []
            diagnostic_file = root / "ffmpeg-large.stderr"
            with diagnostic_file.open("wb") as diagnostic:
                def diagnostic_popen(*args, **kwargs):
                    kwargs["stderr"] = diagnostic
                    process = original_popen(*args, **kwargs)
                    children.append(process)
                    return process

                with patch.object(fe.subprocess, "Popen", side_effect=diagnostic_popen):
                    count = fe._capture_role_frames(video, large_groups, large_out, "large",
                                                   log=messages.append, timeout=30)
            evidence = [messages, [process.returncode for process in children],
                        diagnostic_file.read_text(encoding="utf-8", errors="replace")[-2000:]]
            self.assertEqual(count, 3, evidence)
            self.assertEqual(sorted(p.name for p in large_out.glob("*.jpg")),
                             ["large_f00000.jpg", "large_f00003.jpg", "large_f00007.jpg"])
            for index in (0, 3, 7):
                self.assertEqual((large_out / f"large_f{index:05d}.jpg").read_bytes(),
                                 (expected / f"f_{index:05d}.jpg").read_bytes())


if __name__ == "__main__":
    unittest.main()
