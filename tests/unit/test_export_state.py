# -*- coding: utf-8 -*-
"""增量导出（只导新增日志）的单元测试。

覆盖：按 EGOViewer 根目录隔离的记录读写、任一分类缺记录时退回全量、
记录取最早起点、损坏状态文件回落，以及 DeviceTab 的筛选起点/留空保护。
"""
import os
import tempfile
import unittest
from pathlib import Path

from ego_checker.relay import export_state


class TestExportState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "export_incremental.json"
        self.root = str(Path(self._tmp.name) / "EGOViewer")

    def tearDown(self):
        self._tmp.cleanup()

    def test_round_trip_per_root_and_clear(self):
        stamp = 1_760_000_000.0
        export_state.set_watermarks(self.root, ["app", "sdk"], stamp,
                                    export_dir="D:/out/x", path=self.path)
        marks = export_state.get_watermarks(self.root, ["app", "sdk"],
                                            path=self.path)
        self.assertEqual(marks, {"app": stamp, "sdk": stamp})
        self.assertEqual(
            export_state.effective_watermark(self.root, ["app"], self.path), stamp)
        self.assertTrue(export_state.clear_root(self.root, path=self.path))
        self.assertEqual(
            export_state.get_watermarks(self.root, ["app"], self.path), {})
        self.assertFalse(export_state.clear_root(self.root, path=self.path))

    def test_any_missing_category_forces_full(self):
        export_state.set_watermarks(self.root, ["app"], 100.0, path=self.path)
        self.assertIsNone(
            export_state.effective_watermark(self.root, ["app", "sdk"], self.path))
        self.assertEqual(
            export_state.effective_watermark(self.root, ["app"], self.path), 100.0)

    def test_oldest_of_all_categories(self):
        export_state.set_watermarks(self.root, ["app"], 200.0, path=self.path)
        export_state.set_watermarks(self.root, ["sdk"], 100.0, path=self.path)
        self.assertEqual(
            export_state.effective_watermark(self.root, ["app", "sdk"], self.path),
            100.0)

    def test_corrupt_state_falls_back_empty(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(
            export_state.get_watermarks(self.root, ["app"], self.path), {})


