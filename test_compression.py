import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app import Library, PROJECT, ROUTES
from duplicates import TOOLS


class CompressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=PROJECT)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.data = self.base / "data"
        self.root = self.base / "films"
        self.root.mkdir()
        self.source = self.root / "测试.mp4"
        self.source.write_bytes(b"original" * 100)
        self.lib = Library(self.data)
        self.rid = self.lib.catalog.add_root(self.root)
        self.assertTrue(hasattr(self.lib, "compression"), "缺少压缩队列")
        self.addCleanup(self.lib.compression.close)

    def call(self, action, **args):
        self.assertIn("compression/" + action, ROUTES)
        return self.lib.dispatch("compression/" + action, args)

    def wait(self):
        self.lib.compression.worker.join(30)
        status = self.call("status")
        self.assertFalse(status["running"])
        return status

    def resize_source(self, size):
        with self.source.open("r+b") as f:
            f.truncate(size)
        self.lib.catalog.rescan(self.rid)

    def test_night_pause_restart_and_clear(self):
        with patch("compression.in_window", return_value=False):
            self.call("start", root=self.rid, night=True)
            with self.assertRaises(ValueError):
                self.call("start", root=self.rid)
            self.call("pause")
            self.assertEqual(self.wait()["pending"], 1)
        self.lib = Library(self.data)
        self.addCleanup(self.lib.compression.close)
        self.assertTrue(self.call("status")["night"])
        self.assertFalse(self.call("status")["running"])
        self.assertEqual(self.call("clear")["pending"], 0)
        self.assertEqual(self.source.read_bytes(), b"original" * 100)

    def test_only_indexed_files_and_separate_output(self):
        for args in (dict(files=[9999]), dict(files=[]), dict(root=self.rid, files=[1]), dict(path="bad")):
            with self.assertRaises(ValueError):
                self.call("start", **args)
        self.lib.catalog.add_root(self.data)
        with self.assertRaises(ValueError):
            self.call("start", root=self.rid)

    def test_new_only_default_after_rescan_preserves_all_reports(self):
        for i in range(4):
            (self.root / f"old-{i}.mp4").write_bytes(b"old")
        self.lib.catalog.rescan(self.rid)
        with self.lib.catalog.connect() as db:
            db.executemany("""INSERT INTO compression_reports(file,state,reason,size,output,finished,replaced)
                VALUES(?,?,'previous',1000,800,'previous',?)""",
                [(1,"ok",1), (2,"ok",0), (3,"failed",0), (4,"skipped",0), (5,"review",0)])
        before = self.call("status")["items"]
        new = self.root / "new.mp4"
        new.write_bytes(b"new")
        other = self.base / "other"
        other.mkdir()
        (other / "another.mp4").write_bytes(b"other")
        rid2 = self.lib.catalog.add_root(other)
        self.lib.catalog.rescan(self.rid)
        with patch("compression.in_window", return_value=False):
            data = self.call("start", root=self.rid, replace=True, night=True)
            self.call("pause")
            self.wait()
        self.assertEqual((data["total"], data["pending"]), (1, 1))
        self.assertEqual(data["new_counts"], {self.rid: 1, rid2: 1})
        with self.lib.catalog.connect() as db:
            row = db.execute("""SELECT f.path,q.sample,q.replace_original,q.recovery FROM compression_queue q
                                JOIN files f ON f.id=q.file""").fetchone()
            self.assertEqual(tuple(row), (str(new), 1, 1, ""))
        self.call("resume", night=False)
        result = self.wait()
        self.assertEqual([r for r in result["items"] if r["name"] != new.name], before)
        self.assertEqual(result["new_counts"].get(self.rid, 0), 0)
        with self.assertRaisesRegex(ValueError, "没有新增视频"):
            self.call("start", root=self.rid)
        self.assertEqual(self.call("status")["pending"], 0)
        self.lib.compression.enqueue(dict(root=self.rid, new_only=False))
        self.assertEqual(self.call("status")["pending"], 6)

    def test_new_only_rejects_invalid_or_conflicting_scope(self):
        for data in (dict(root=self.rid, new_only="false"), dict(files=[1], new_only=True),
                     dict(root=self.rid, recovery="h264", new_only=True)):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "处理范围"):
                self.lib.compression.enqueue(data)

    def test_disconnect_low_space_and_changed_source(self):
        for target, value in [("compression.shutil.disk_usage", type("Disk", (), {"free": 1})),
                              ("compression.volume", None)]:
            with patch("compression.in_window", return_value=False):
                self.call("start", files=[1], night=True)
                self.call("pause")
                self.wait()
            with patch(target, return_value=value):
                self.call("resume", night=False)
                self.assertEqual(self.wait()["pending"], 1)
            self.call("clear")
        self.source.write_bytes(b"changed")
        self.call("start", files=[1])
        self.assertEqual(self.wait()["items"][0]["state"], "failed")

    def test_interrupt_during_encoding_keeps_pending_and_removes_partial(self):
        started = threading.Event()

        def block(source, partial, sample, progress, check, **options):
            partial.write_bytes(b"partial")
            started.set()
            while True:
                check()
                time.sleep(.02)

        with patch("compression.transcode", block):
            self.call("start", files=[1])
            self.assertTrue(started.wait(3))
            self.call("pause")
            self.assertEqual(self.wait()["pending"], 1)
        self.assertFalse(list(self.data.rglob("*.mp4")))
        with patch("compression.transcode", side_effect=RuntimeError("校验失败")):
            self.call("resume")
            self.assertEqual(self.wait()["items"][0]["state"], "failed")

    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_pause_after_finishes_replacement_then_resumes_next_file(self):
        other = self.root / "next.mp4"
        other.write_bytes(b"second" * 100)
        self.lib.catalog.rescan(self.rid)
        started, finish = threading.Event(), threading.Event()

        def encode(source, partial, sample, progress, check, **options):
            partial.write_bytes(b"verified")
            started.set()
            finish.wait(5)
            check()

        with patch("compression.transcode", encode):
            self.call("start", files=[1, 2], replace=True)
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(self.call("pause-after")["pause_after"])
                self.assertTrue(self.call("status")["running"])
            finally:
                finish.set()
            paused = self.wait()
            self.assertFalse(paused["pause_after"])
            self.assertEqual(paused["pending"], 1)
            self.assertTrue(paused["replace"])
            self.assertEqual(self.source.read_bytes(), b"verified")
            self.assertEqual(other.read_bytes(), b"second" * 100)
            self.call("resume")
            self.assertEqual(self.wait()["pending"], 0)
            self.assertEqual(other.read_bytes(), b"verified")

    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_terminate_interrupts_current_clears_pending_and_preserves_completed(self):
        for n in [2, 3]:
            (self.root / f"{n}.mp4").write_bytes(b"keep" * 100)
        self.lib.catalog.rescan(self.rid)
        started = threading.Event()

        def encode(source, partial, sample, progress, check, **options):
            partial.write_bytes(b"encoded")
            if source != self.source:
                started.set()
                self.lib.compression.stop.wait(5)
                check()

        with patch("compression.transcode", encode):
            self.call("start", files=[1, 2, 3], replace=True)
            self.assertTrue(started.wait(3))
            self.call("pause-after")
            data = self.call("terminate")
        self.assertFalse(data["running"])
        self.assertEqual(data["pending"], 0)
        self.assertEqual(len(data["items"]), 1)
        self.assertTrue(data["items"][0]["replaced"])
        self.assertEqual(self.source.read_bytes(), b"encoded")
        self.assertFalse(list(self.root.glob(".encoding-*")))
        for n in [2, 3]:
            self.assertEqual((self.root / f"{n}.mp4").read_bytes(), b"keep" * 100)

    def test_terminate_during_night_wait(self):
        with patch("compression.in_window", return_value=False):
            self.call("start", root=self.rid, night=True)
            data = self.call("terminate")
        self.assertFalse(data["running"])
        self.assertEqual(data["pending"], 0)
        self.assertFalse(data["items"])

    def test_gpu_profile_for_sample_and_full_but_software_verification(self):
        from compression import ffmpeg
        commands = []
        def capture(args, **options):
            commands.append(args)
            raise OSError("test")
        from health import Pause
        with patch("compression.subprocess.Popen", capture):
            for dest, start in [(self.base / "sample", 60), (self.base / "full", None), (None, None)]:
                with self.assertRaises(Pause):
                    ffmpeg(self.source, dest, 20, lambda n: None, lambda: None, start)
        for args in commands[:2]:
            for key, value in [("-hwaccel", "cuda"), ("-c:v", "hevc_nvenc"), ("-preset", "p6"),
                               ("-cq", "33"), ("-rc", "vbr"), ("-b:v", "0"), ("-c:a", "copy")]:
                self.assertIn(key, args)
                self.assertEqual(args[args.index(key) + 1], value)
        self.assertNotIn("-hwaccel", commands[2])
        self.assertNotIn("hevc_nvenc", commands[2])

    @patch.multiple("compression", MIN_BATCH_BYTES=50, MIN_SAVED_BYTES=10)
    def test_batch_refills_four_slots_and_drains_before_pausing(self):
        for n in range(2, 7):
            (self.root / f"{n}.mp4").write_bytes(b"x" * 100)
        self.lib.catalog.rescan(self.rid)
        entered = queue.Queue()
        gates = {p: threading.Event() for p in self.root.iterdir()}

        def encode(source, partial, sample, progress, check, **options):
            progress("压缩", 33)
            entered.put(source)
            gates[source].wait(6)
            check()
            partial.write_bytes(b"verified")

        with patch("compression.transcode", encode):
            self.call("start", root=self.rid, replace=True)
            try:
                first = entered.get(timeout=3)
                self.assertIn("active", self.call("status"))
                active = {first, *(entered.get(timeout=3) for _ in range(3))}
                self.assertEqual(len(active), 4)
                status = self.call("status")
                self.assertEqual([r["progress"] for r in status["active"]], [33] * 4)
                gates[first].set()
                self.assertNotIn(entered.get(timeout=3), active)
                self.assertTrue(self.call("pause-after")["pause_after"])
            finally:
                for gate in gates.values():
                    gate.set()
            status = self.wait()
            self.assertEqual(status["pending"], 1)
            self.assertEqual(status["active"], [])
            self.assertEqual(sum(r["replaced"] for r in status["items"]), 5)
            self.call("resume")
            self.assertEqual(self.wait()["pending"], 0)
            self.assertTrue(all(p.read_bytes() == b"verified" for p in gates))

    @patch("compression.MIN_BATCH_BYTES", 50)
    def test_batch_termination_interrupts_all_workers(self):
        for n in range(2, 6):
            (self.root / f"{n}.mp4").write_bytes(b"x" * 100)
        self.lib.catalog.rescan(self.rid)
        ready = threading.Barrier(5)

        def encode(source, partial, sample, progress, check, **options):
            partial.write_bytes(b"temp")
            ready.wait(5)
            self.lib.compression.stop.wait(5)
            check()

        with patch("compression.transcode", encode):
            self.call("start", root=self.rid, replace=True)
            self.assertIn("active", self.call("status"))
            ready.wait(5)
            status = self.call("terminate")
        self.assertFalse(status["running"])
        self.assertFalse(status["items"])
        self.assertEqual(status["pending"], 0)
        self.assertEqual(len(list(self.root.iterdir())), 5)
        self.assertEqual(self.source.read_bytes(), b"original" * 100)

    @patch("compression.MIN_BATCH_BYTES", 50)
    def test_batch_reserves_space_for_all_active_inputs(self):
        (self.root / "second.mp4").write_bytes(b"x" * 800)
        self.lib.catalog.rescan(self.rid)

        def encode(source, partial, sample, progress, check, **options):
            self.lib.compression.stop.wait(3)
            check()

        with patch("compression.shutil.disk_usage", return_value=type("Disk", (), {"free": 1024**3 + 1000})), \
                patch("compression.transcode", encode):
            self.call("start", root=self.rid, replace=True)
            data = self.wait()
        self.assertIn("空间", data["message"])
        self.assertEqual(data["pending"], 2)
        self.assertFalse(data["items"])

    def test_database_error_pauses_workers(self):
        with patch.object(self.lib.catalog, "connect", side_effect=OSError("无法读取待办")):
            self.lib.compression.run()
        self.assertIn("无法读取待办", self.call("status")["message"])

    @patch.multiple("compression", MIN_BATCH_BYTES=50, MIN_SAVED_BYTES=10)
    def test_failure_continues_and_small_savings_not_published(self):
        for n in [2, 3]:
            (self.root / f"{n}.mp4").write_bytes(b"x" * 100)
        self.lib.catalog.rescan(self.rid)

        def encode(source, partial, sample, progress, check, **options):
            if source == self.source:
                raise RuntimeError("解码失败")
            partial.write_bytes(b"x" * (86 if source.stem == "2" else 85))

        with patch("compression.transcode", encode):
            self.call("start", root=self.rid)
            data = self.wait()
        self.assertEqual(data["pending"], 0)
        self.assertCountEqual([r["state"] for r in data["items"]], ["ok", "failed", "skipped"])
        self.assertEqual(data["saved"], 15)
        outputs = list(self.data.rglob("*.mp4"))
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].read_bytes(), b"x" * 85)
        self.assertEqual(self.source.read_bytes(), b"original" * 100)

    def test_existing_copy_is_not_replaced(self):
        out = Path(self.call("status")["folder"]) / str(self.rid) / self.source.name
        out.parent.mkdir(parents=True)
        out.write_bytes(b"keep")
        self.call("start", files=[1])
        self.assertEqual(self.wait()["items"][0]["state"], "skipped")
        self.assertEqual(out.read_bytes(), b"keep")

    def test_progress_survives_reopen_and_only_verified_copy_plays(self):
        self.resize_source(40_000_000)
        self.assertIn("compression/play", ROUTES)
        with patch("compression.in_window", return_value=False):
            self.call("start", files=[1], night=True)
            self.call("pause")
            self.wait()
        self.assertEqual(Library(self.data).compression.status()["total"], 1)
        with self.assertRaises(ValueError):
            self.call("play", file=1)

        def encode(source, partial, sample, progress, check, **options):
            partial.write_bytes(b"copy")

        with patch("compression.transcode", encode):
            self.call("resume", night=False)
            self.wait()
            self.call("start", root=self.rid, new_only=False)
            self.assertEqual(self.wait()["items"][0]["state"], "ok")
        played = []
        self.lib.player = played.append
        self.call("play", file=1, path=str(self.source))
        self.assertEqual(played, [str(next(self.data.rglob("*.mp4")))])
        Path(played[0]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.call("play", file=1)
        self.call("start", root=self.rid, new_only=False)
        self.assertEqual(self.wait()["items"][0]["state"], "skipped")
        self.assertEqual(Path(played[0]).read_bytes(), b"tampered")

    def test_health_exceptions_are_not_reencoded(self):
        with self.lib.catalog.connect() as db:
            db.execute("INSERT INTO health_reports(file,state) VALUES(1,'review')")
        self.call("start", root=self.rid)
        data = self.wait()
        self.assertEqual(data["items"][0]["state"], "skipped")
        self.assertIn("体检", data["items"][0]["reason"])

    def test_previous_decode_failure_checks_original_before_encoding(self):
        for issue in ("转码失败 · [h264 @ test] missing reference",
                      "严格解码失败 · [aac @ test] invalid data"):
            with self.subTest(issue=issue), self.lib.catalog.connect() as db:
                db.execute("INSERT OR REPLACE INTO compression_reports(file,state,reason) VALUES(1,'failed',?)",
                           (issue,))
            original = self.source.read_bytes()
            with patch("compression.metadata", return_value=self.video_info(300)), \
                    patch("compression.probe"), patch("compression.ffmpeg", side_effect=RuntimeError(issue)) as run:
                self.call("start", files=[1], replace=True)
                row = self.wait()["items"][0]
            self.assertEqual(row["state"], "failed")
            self.assertEqual(run.call_count, 1)
            self.assertIsNone(run.call_args.args[1])
            self.assertIn("原片", row["reason"])
            self.assertEqual(self.source.read_bytes(), original)

    def test_clean_precheck_reuses_audio_hash_and_checks_output(self):
        with self.lib.catalog.connect() as db:
            db.execute("INSERT INTO compression_reports(file,state,reason) VALUES(1,'failed','[dec:h264 @ test]')")
        source, result = self.video_info(300), self.video_info(300)
        for info in (source, result):
            info["chapters"] = []
            for track in info["streams"]:
                track["start_time"] = "0"
        result["streams"][0].update(codec_name="hevc", codec_tag_string="hvc1")
        with patch("compression.metadata", side_effect=[source, result]), patch("compression.probe"), \
                patch("compression.ffmpeg", side_effect=[["a"], ["a"], ["b"]]) as run:
            self.call("start", files=[1], replace=True)
            row = self.wait()["items"][0]
        self.assertEqual([c.args[1] is None for c in run.call_args_list], [True, False, True])
        self.assertIn("副本音频数据与原片不一致", row["reason"])

    def test_recovery_groups_isolate_long_jumps_and_audio(self):
        from compression import recovery_group
        for reason, group in [
            ("副本校验不符 · 视频帧数 501 → 500", "tail"),
            ("副本校验不符 · 视频帧数 501 → 495", "manual"),
            ("副本校验不符 · 视频帧数 501 → 500，视频时长 80 → 134", "manual"),
            ("副本校验不符 · 视频时长 80.11 → 80.04", "end"),
            ("成品时间戳读取异常 · st: 0 edit list: 2 Missing key frame while searching", "edit"),
            ("视频时间戳最大偏差 240.022 ms，原片", "join"),
            ("视频时间戳最大偏差 75583.333 ms，原片", "manual"),
            ("整片转码失败 · [vost#0:0/hevc_nvenc @ x] Non-monotonic DTS", "join"),
            ("原片严格解码失败 · [null @ x] non monotonically increasing dts", "manual"),
            ("[h264 @ x] error", "h264"), ("[aac @ x] error", "aac"),
            ("[h264 @ x] error [aac @ y] error", "aac"),
            ("专项处理失败 · [h264 @ x] error", "manual"),
        ]:
            self.assertEqual(recovery_group(reason), group, reason)

    def test_recovery_only_enqueues_matching_failures_and_never_replaces(self):
        self.resize_source(50_000_000)
        issue = "副本校验不符 · 视频帧数 501 → 500"
        with self.lib.catalog.connect() as db:
            db.execute("INSERT INTO compression_reports(file,state,reason,size) VALUES(1,'failed',?,50000000)", (issue,))
        self.assertEqual(self.call("status")["items"][0]["group"], "tail")
        for args in (dict(root=self.rid, recovery="h264"), dict(root=self.rid, recovery="manual"),
                     dict(root=self.rid, recovery="container", replace=True), dict(files=[1], recovery="container")):
            with self.assertRaises(ValueError):
                self.call("start", **args)
        with patch("compression.in_window", return_value=False):
            self.call("start", root=self.rid, recovery="container", night=True)
            self.call("pause")
            self.assertTrue(self.wait()["recovery"])
        def encode(source, partial, sample, progress, check, **options):
            self.assertFalse(sample)
            self.assertEqual(options["recovery"], "tail")
            partial.write_bytes(b"review")
            return "片尾校验通过"
        with patch("compression.transcode", side_effect=encode):
            self.call("resume", night=False)
            status = self.wait()
        self.assertEqual(status["items"][0]["state"], "review", status)
        self.assertEqual(status["saved"], 0)
        self.assertEqual(self.source.stat().st_size, 50_000_000)
        self.assertIn("review", Path(self.lib.compression.copy_path(1)).parts)

    def test_recovery_top10_ignores_other_reports(self):
        for i in range(13):
            (self.root / f"{i}.mp4").write_bytes(b"x" * (100+i))
        self.lib.catalog.rescan(self.rid)
        with self.lib.catalog.connect() as db:
            db.execute("""INSERT INTO compression_reports(file,state,reason,size)
                SELECT file,CASE WHEN file=1 THEN 'ok' ELSE 'failed' END,
                CASE WHEN size=112 THEN '[aac @ x]' ELSE '[h264 @ x]' END,size FROM media""")
        self.lib.compression.enqueue(dict(root=self.rid, recovery="top10"))
        with self.lib.catalog.connect() as db:
            rows = db.execute("SELECT size,recovery,replace_original FROM compression_queue ORDER BY size").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(n, "h264", 0) for n in range(102,112)])

    def test_recovery_rejects_nonlocal_damage_and_unrelated_errors(self):
        from compression import damage_note
        self.assertIn("12.0", damage_note([(12., "[h264 @ x] error while decoding MB 0 7"),
                                           (12.1, "[dec:h264 @ x] corrupt decoded frame")]))
        for logs in ([(2., "[aac @ x] broken")], [(3., "[mp4 @ x] write failed")],
                     [(3., "[h264 @ x] unknown error")],
                     [(i*8., "[h264 @ x] error while decoding MB 0 7") for i in range(4)]):
            with self.assertRaises(RuntimeError):
                damage_note(logs)

    def test_recovery_pilot_only_for_diagnosed_unchanged_failures(self):
        self.resize_source(50_000_000)
        (self.root / "other.mp4").write_bytes(b"unselected")
        self.lib.catalog.rescan(self.rid)
        reason = "专项处理失败 · 视频异常过多或范围过大，请人工复核。上次记录 · [h264 @ x]"
        with self.lib.catalog.connect() as db:
            db.execute("""INSERT INTO compression_reports(file,state,reason,size,finished)
                          SELECT file,'failed',?,size,'previous' FROM media""", (reason,))
        selection = self.data / "h264-pilot.json"
        modified = self.source.stat().st_mtime_ns
        self.assertEqual({r["group"] for r in self.call("status")["items"]}, {"manual"})
        for when, stamp in (("older", modified), ("previous", modified+1)):
            selection.write_text(json.dumps({"1": [50_000_000, stamp, when]}))
            with self.assertRaises(ValueError):
                self.lib.compression.enqueue(dict(root=self.rid, recovery="pilot"))
        selection.write_text(json.dumps({"1": [50_000_000, modified, "previous"]}))
        self.assertEqual({r["id"]: r["group"] for r in self.call("status")["items"]}, {1:"pilot", 2:"manual"})
        with self.assertRaises(ValueError):
            self.call("start", root=self.rid, recovery="pilot", replace=True)
        def encode(source, partial, sample, progress, check, **opts):
            self.assertEqual(opts["recovery"], "pilot")
            self.assertTrue(opts["repair"])
            partial.write_bytes(b"verified")
            return "已核对"
        with patch("compression.transcode", side_effect=encode) as run:
            self.call("start", root=self.rid, recovery="pilot")
            status = self.wait()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(status["total"], 0)
        self.assertEqual({r["id"]: r["state"] for r in status["items"]}, {1:"review", 2:"failed"})
        self.assertEqual(self.source.stat().st_size, 50_000_000)
        self.assertEqual(Path(self.lib.compression.copy_path(1)).read_bytes(), b"verified")
        with self.assertRaises(ValueError):
            self.lib.compression.enqueue(dict(root=self.rid, recovery="pilot"))

    def test_recovery_pilot_selects_only_listed_h264_failures(self):
        from compression import CompressionQueue
        selection = {"1": [100, 123, "previous"]}
        row = dict(id=1, size=100, modified=123, finished="previous", reason="原片严格解码 · [h264 @ x]")
        self.assertEqual(CompressionQueue.group(row, selection), "pilot")
        for key, value in (("id",2), ("size",101), ("modified",124), ("finished","later")):
            self.assertEqual(CompressionQueue.group({**row,key:value}, selection), "h264")
        for reason in ("[aac @ x] error [h264 @ y]", "专项处理失败 · [h264 @ x]", "视频时间戳最大偏差 135.0 ms"):
            self.assertNotEqual(CompressionQueue.group({**row,"reason":reason}, selection), "pilot")

    def test_recovery_frame_positions_and_bounded_pilot(self):
        from compression import DamageScan, damage_note
        line = "[h264 @ x] [error] error while decoding MB 2 3"
        logs = [(i*6., line) for i in range(16)]
        self.assertIn("16 处", damage_note(logs, pilot=True))
        for bad in (logs + [(100.,line)], [(0.,line),(.51,line)], [(0.,line)]*101,
                    [(0.,"[aac @ x] invalid")], [(1.,"[h264 @ x] unknown")]):
            with self.assertRaises(RuntimeError):
                damage_note(bad, pilot=True)
        scan = DamageScan(3, pilot=True)
        def frame(t):
            return f"[Parsed_showinfo_0 @ x] [info] n:  0 pts:   0 pts_time:{t} duration: 1".encode()
        for raw in [frame(22), line.encode(), frame(22.04), b"[dec:h264 @ x] [warning] corrupt decoded frame",
                    frame(22.08)]:
            scan.read(raw)
        self.assertIn("1 处", scan.finish())
        self.assertEqual([t for t, _ in scan.logs], [22.04,22.08])
        for times, error in [([1,2], "帧数"), ([1,2,2], "重复"), ([1,2,1.9], "倒退"),
                             ([1,"nan",3], "无效"), ([1,"",3], "无效")]:
            scan = DamageScan(3, pilot=True)
            for t in times:
                scan.read(frame(t))
            with self.assertRaisesRegex(RuntimeError, error):
                scan.finish()

    def test_recovery_two_passes_count_each_warning_once(self):
        from compression import DamageScan
        scans = []
        for address in ("0000aaaa", "0000bbbb"):
            scan = DamageScan(16, pilot=True)
            for n in range(16):
                for i in range(4):
                    scan.read(f"[h264 @ {address}] [error] error while decoding MB 0 {i}".encode())
                scan.read(f"[Parsed_showinfo_0 @ {address}] [info] n:{n} pts_time:{n*10}".encode())
            scan.finish()
            scans.append(scan)
        self.assertIn("16 处", scans[0].combined_note(scans[1]))

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_recovery_pilot_multiple_corrupt_frames(self):
        import compression
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=14", "-f", "lavfi", "-i",
                        "anullsrc=d=14", "-c:v", "libx264", "-bf", "0", "-crf", "10",
                        "-g", "24", "-c:a", "aac", str(self.source)], check=True)
        packets = []
        compression.probe(self.source, ["-select_streams","v","-show_entries",
                          "packet=size,pos","-of","csv=p=0"], packets.append, [], lambda: None)
        with self.source.open("r+b") as f:
            for n in (30,102,174,246):
                size, pos = map(int, packets[n].split(",")[:2])
                f.seek(pos + size//3)
                f.write(bytes(size//2))
        with self.assertRaisesRegex(RuntimeError, "超过 3 处"):
            compression.transcode(self.source, self.base / "normal.mp4", False, lambda *a: None,
                                  lambda: None, repair=True, recovery="h264")
        note = compression.transcode(self.source, self.base / "pilot.mp4", False, lambda *a: None,
                                     lambda: None, repair=True, recovery="pilot")
        for text in ("4 处", "00:00:01", "00:00:04", "00:00:07", "00:00:10", "逐包音视频时间戳一致"):
            self.assertIn(text, note)
        audio = []
        compression.probe(self.source, ["-select_streams","a","-show_entries",
                          "packet=size,pos","-of","csv=p=0"], audio.append, [], lambda: None)
        size, pos = map(int, audio[20].split(",")[:2])
        with self.source.open("r+b") as f:
            f.seek(pos)
            f.write(bytes([255])*size)
        with self.assertRaisesRegex(RuntimeError, "aac @"):
            compression.transcode(self.source, self.base / "bad-audio.mp4", False, lambda *a: None,
                                  lambda: None, repair=True, recovery="pilot")
        self.assertFalse((self.base / "bad-audio.mp4").exists())

    def test_recovery_checks_decoded_frames_and_discard_position(self):
        from compression import visible_timeline
        video = dict(nb_frames="4", time_base="1/1000", start_pts=0, duration_ts=120)
        def scan(path, args, consume, warnings, check):
            for i in range(4):
                consume(f"packet|pts={i*40}|flags={'_D_' if i in discarded else '___'}")
            for pts in frames:
                consume(f"frame|pts={pts}|duration=40")
        with patch("compression.probe", side_effect=scan):
            discarded, frames = [3], [0,40,80]
            self.assertEqual(visible_timeline(self.source, video, lambda: None, tail=True)[0], frames)
            for discarded, frames in [([], [0,40,80]), ([3], [0,40,81]), ([0], [40,80,120]),
                                      ([2,3], [0,40]), ([3], [0,40,80,120])]:
                with self.assertRaises(RuntimeError):
                    visible_timeline(self.source, video, lambda: None, tail=True)

    def test_recovery_rejects_large_changes_and_bad_audio(self):
        import compression
        video = dict(time_base="1/1000", start_pts=0, duration_ts=500)
        with self.assertRaisesRegex(RuntimeError, "倒退"):
            compression.timeline_filter(video, [0,300,199], 40, "join")
        with self.assertRaisesRegex(RuntimeError, "末帧"):
            compression.timeline_filter(video, [0,40,80], 40, "end")
        self.assertIn("eq(N,2),120", compression.timeline_filter(video, [0,340,380], 40, "end"))
        self.resize_source(50_000_000)
        with self.lib.catalog.connect() as db:
            db.execute("INSERT INTO compression_reports(file,state,reason,size) VALUES(1,'failed','[h264 @ x]',50000000)")
        with patch("compression.metadata", return_value=self.video_info(300)), \
                patch("compression.ffmpeg", side_effect=RuntimeError("[aac @ test] channel element")) as run:
            self.call("start", root=self.rid, recovery="h264")
            item = self.wait()["items"][0]
        self.assertEqual(item["group"], "manual")
        self.assertIn("aac @", item["reason"])
        self.assertEqual(run.call_count, 1)
        self.assertFalse(list(self.data.rglob("*.mp4")))

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_recovery_checks_all_frames_and_local_damage(self):
        import compression
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=6", "-f", "lavfi", "-i",
                        "anullsrc=d=6", "-c:v", "libx264", "-bf", "0", "-crf", "10",
                        "-g", "24", "-c:a", "aac", str(self.source)], check=True)
        for group in ("edit", "join", "end", "h264"):
            with self.subTest(group=group):
                if group == "h264":
                    packets = []
                    compression.probe(self.source, ["-select_streams","v","-show_entries",
                                      "packet=size,pos","-of","csv=p=0"], packets.append, [], lambda: None)
                    size, pos = map(int, packets[30].split(",")[:2])
                    with self.source.open("r+b") as f:
                        f.seek(pos + size//3)
                        f.write(bytes(size//2))
                    with self.assertRaisesRegex(RuntimeError, "H.264"):
                        compression.ffmpeg(self.source, None, 6, lambda n: None, lambda: None)
                note = compression.transcode(self.source, self.base / (group+".mp4"), False, lambda *a: None,
                                             lambda: None, repair=True, recovery=group)
                self.assertIn("时间戳", note)
                if group == "h264":
                    self.assertIn("约", note)

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_recovery_discard_and_gap(self):
        import compression
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        clean = self.base / "clean.mp4"
        subprocess.run([str(ff), "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=6", "-f", "lavfi", "-i",
                        "anullsrc=d=6", "-c:v", "libx264", "-bf", "0", "-crf", "10",
                        "-video_track_timescale", "12288", "-movie_timescale", "1000",
                        "-c:a", "aac", str(clean)], check=True)
        for group in ("join", "tail"):
            with self.subTest(group=group):
                if group == "tail":
                    data = bytearray(clean.read_bytes())
                    start = data.index(b"elst") + 12
                    self.assertEqual(int.from_bytes(data[start:start+4], "big"), 6000)
                    data[start:start+4] = (5957).to_bytes(4, "big")
                    self.source.write_bytes(data)
                else:
                    subprocess.run([str(ff), "-v", "error", "-y", "-i", str(clean), "-c", "copy",
                                    "-bsf:v", "setts=ts='if(gte(N,60),TS+2458,TS)'", str(self.source)], check=True)
                output = self.base / (group+".mp4")
                updates = []
                note = compression.transcode(self.source, output, False, lambda stage,n: updates.append((stage,n)),
                                             lambda: None, repair=True, recovery=group)
                self.assertIn("逐包音视频时间戳一致", note)
                self.assertIn(("核对可见帧和接缝", 100), updates)
                self.assertIn(("核对副本可见帧", 100), updates)
                video = compression.metadata(output, lambda: None)["streams"][0]
                self.assertEqual(int(video["nb_frames"]), 143 if group == "tail" else 144)

    def test_limit_consecutive_failures(self):
        for i in range(10):
            (self.root / f"sample-{i}.mp4").write_bytes(b"video")
        self.lib.catalog.rescan(self.rid)
        with patch("compression.transcode", side_effect=RuntimeError("解码失败")):
            self.call("start", files=list(range(1, 12)))
            status = self.wait()
        self.assertEqual(status["pending"], 1)
        self.assertEqual(len(status["items"]), 10)
        self.assertIn("连续 10 部", status["message"])

    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_repair_only_publishes_review_copy_and_never_overwrites(self):
        from compression import RetryTiming
        original = self.source.read_bytes()

        def encode(source, partial, sample, progress, check, repair=False, **options):
            if not repair:
                partial.write_bytes(b"failed attempt")
                raise RetryTiming("Non-monotonic DTS")
            partial.write_bytes(b"review")
            return "视频时间戳最大偏差 42 ms"

        with patch("compression.transcode", encode):
            self.call("start", files=[1], replace=True)
            status = self.wait()
            row = status["items"][0]
            self.assertEqual(row["state"], "review", row)
            self.assertIn("42 ms", row["reason"])
            self.assertFalse(row["replaced"])
            self.assertEqual(status["saved"], 0)
            path = self.data / "compressed" / "review" / str(self.rid) / self.source.name
            self.assertEqual(self.lib.compression.copy_path(1), str(path))
            self.assertEqual(path.read_bytes(), b"review")
            self.call("start", files=[1], replace=True)
            self.assertEqual(self.wait()["items"][0], row)
            self.assertEqual(self.source.read_bytes(), original)
            self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_timing_analysis_allows_only_bounded_video_drift_for_review(self):
        from compression import RetryTiming, verify_timing

        def packets(path, options, consume, warnings, check):
            for row in ["0,0", "1,0", "0,0.040", "1,0.040"] if path == self.source else rows:
                consume(row)

        with patch("compression.probe", packets):
            rows = ["0,0", "1,0", "0,0.081", "1,0.040"]
            check = lambda: None
            note = verify_timing(self.source, self.base / "output", check, repair=True)
            self.assertIn("41.000 ms", note)
            with self.assertRaisesRegex(RetryTiming, "视频.*41.000 ms.*0.040"):
                verify_timing(self.source, self.base / "output", check)
            for rows in (["0,0", "1,0", "0,0.160", "1,0.040"],
                         ["0,0", "1,0", "0,0", "1,0.040"],
                         ["0,0", "1,0", "0,0.040", "1,0.041"],
                         ["0,0", "1,0", "1,0.040"]):
                with self.assertRaisesRegex(RuntimeError, "时间戳") as raised:
                    verify_timing(self.source, self.base / "output", check, repair=True)
                self.assertNotIsInstance(raised.exception, RetryTiming)

    def test_timing_read_issues_identify_file_and_never_ignore_warnings(self):
        from compression import RetryTiming, verify_timing

        def packets(path, options, consume, warnings, check):
            consume("0,0")
            consume("1,0.001" if issue == "audio" and path == output else "1,0")
            if path == target:
                if issue == "missing":
                    consume("0,N/A")
                elif issue != "audio":
                    warnings.append(issue)

        output = self.base / "output"
        with patch("compression.probe", packets):
            for target, issue, pattern in ((self.source, "invalid data", "原片.*invalid data"),
                                           (output, "bad packet", "成品.*bad packet"),
                                           (output, "missing", "成品.*视频.*第 2"),
                                           (output, "audio", "音频.*1.000 ms")):
                with self.subTest(issue=issue), self.assertRaisesRegex(RuntimeError, pattern) as raised:
                    verify_timing(self.source, output, lambda: None)
                self.assertNotIsInstance(raised.exception, RetryTiming)

    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_video_drift_retries_once_and_only_publishes_verified_review(self):
        from compression import verify_timing
        attempts = []
        original = self.source.read_bytes()

        def encode(source, partial, sample, progress, check, repair=False, **options):
            attempts.append(repair)
            partial.write_bytes(b"encoded")

            def packets(path, options, consume, warnings, check):
                consume("0,0")
                consume("1,0")
                consume("0,0.040" if path == source else ("0,0.041" if repair else "0,0.210"))

            with patch("compression.probe", packets):
                return verify_timing(source, partial, check, repair)

        with patch("compression.transcode", encode):
            self.call("start", files=[1], replace=True)
            row = self.wait()["items"][0]
        self.assertEqual(attempts, [False, True])
        self.assertEqual(row["state"], "review")
        self.assertIn("1.000 ms", row["reason"])
        self.assertEqual(self.source.read_bytes(), original)

    def test_compatibility_retry_is_bounded_and_sticks_for_full_encode(self):
        from compression import transcode
        for issue in ("[h264 @ test] decode_slice_header error", "[dec:h264 @ test] corrupt decoded frame",
                      "Hardware frames are smaller than the encoder"):
            calls = []

            def probe(path, options, consume, warnings, check):
                if "frame=width,height" in options:
                    consume("720,406")
                    consume("")
                else:
                    consume(options[options.index("-read_intervals")+1].split("%")[0] + ",10000")

            def encode(source, partial, duration, progress, check, start=None, **kwargs):
                calls.append((start, kwargs.get("compat")))
                if len(calls) == 1 or start is None:
                    partial.write_bytes(b"partial")
                    raise RuntimeError(issue)
                self.assertFalse(partial.exists())
                partial.write_bytes(b"small")

            self.resize_source(100_000_000)
            work = self.base / issue.split()[0].replace(":", "-")
            work.mkdir()
            with patch("compression.metadata", return_value=self.video_info(300)), \
                    patch("compression.probe", probe), patch("compression.ffmpeg", encode):
                with self.assertRaises(RuntimeError):
                    transcode(self.source, work / "output", True, lambda *a: None, lambda: None)
            self.assertEqual([start for start, _ in calls], [50, 50, 140, 230, None])
            self.assertFalse(calls[0][1])
            self.assertTrue(all(compat for _, compat in calls[1:]))

    def test_ffmpeg_invalid_input_is_a_file_failure_not_a_system_pause(self):
        from compression import ffmpeg
        popen = subprocess.Popen

        def bad_input(args, **options):
            return popen([sys.executable, "-c", "import sys; print('broken stream', file=sys.stderr); sys.exit(-22)"],
                         **options)

        with patch("compression.subprocess.Popen", bad_input):
            with self.assertRaisesRegex(RuntimeError, "broken stream"):
                ffmpeg(self.source, self.data / "unused.mp4", 10, lambda n: None, lambda: None)

    def test_verified_original_retries_failed_sample_without_input_seek(self):
        import compression
        popen = subprocess.Popen
        commands = []

        def capture(args, **options):
            commands.append(args)
            if len(commands) == 1:
                script = "print('SHA256=abc')"
            else:
                script = "import sys; print('[h264 @ test] corrupt decoded frame', file=sys.stderr)"
            return popen([sys.executable, "-c", script], **options)

        with patch("compression.metadata", return_value=self.video_info(300)), \
                patch("compression.probe"), patch("compression.subprocess.Popen", capture):
            with self.assertRaisesRegex(RuntimeError, "试压"):
                compression.transcode(self.source, self.base / "output", True, lambda *a: None,
                                      lambda: None, precheck=True)
        self.assertEqual(len(commands), 3)
        self.assertLess(commands[1].index("-ss"), commands[1].index("-i"))
        last = commands[-1]
        self.assertEqual(last.count("-ss"), 1)
        self.assertGreater(last.index("-ss"), last.index("-i"))
        self.assertEqual(last[last.index("-ss")+1], "50")
        self.assertEqual(last[last.index("-t")+1], "20")

    def test_decode_errors_identify_track_and_progress(self):
        from compression import ffmpeg
        popen = subprocess.Popen

        def damaged(args, **options):
            script = f"import sys; print('out_time_us=12500000'); print('[{codec} @ test] issue', file=sys.stderr)"
            return popen([sys.executable, "-c", script], **options)

        with patch("compression.subprocess.Popen", damaged):
            codec = "aac"
            with self.assertRaisesRegex(RuntimeError, "AAC.*12.5"):
                ffmpeg(self.source, None, 300, lambda n: None, lambda: None)
            codec = "dec:h264"
            with self.assertRaisesRegex(RuntimeError, "试压.*50.*H.264"):
                ffmpeg(self.source, self.base / "sample", 20, lambda n: None, lambda: None, 50)

    def test_bad_probe_does_not_block_the_next_file(self):
        popen = subprocess.Popen

        def bad_input(args, **options):
            return popen([sys.executable, "-c", "import sys; sys.exit(-22)"], **options)

        with patch("health.subprocess.Popen", bad_input):
            self.call("start", files=[1])
            data = self.wait()
        self.assertEqual(data["pending"], 0)
        self.assertEqual(data["items"][0]["state"], "failed")

    def test_batch_size_and_duration_filters(self):
        self.resize_source(49_999_999)
        with patch("compression.metadata") as probe:
            self.call("start", root=self.rid, replace=True)
            row = self.wait()["items"][0]
        self.assertEqual(row["state"], "skipped")
        self.assertIn("50 MB", row["reason"])
        probe.assert_not_called()
        self.resize_source(50_000_000)
        with patch("compression.metadata", return_value=self.video_info(299.999)), patch("compression.ffmpeg") as encode:
            self.call("start", root=self.rid, new_only=False)
            row = self.wait()["items"][0]
        self.assertEqual(row["state"], "skipped")
        self.assertIn("5 分钟", row["reason"])
        encode.assert_not_called()

    @staticmethod
    def video_info(duration):
        video = dict(codec_type="video", codec_name="h264", width=720, height=406,
                     pix_fmt="yuv420p", nb_frames=20000, duration=duration)
        audio = dict(codec_type="audio", codec_name="aac", duration=duration)
        return dict(streams=[video, audio], format=dict(duration=duration))

    def test_metadata_failure_reports_differences_before_replacement(self):
        source, result = self.video_info(300), self.video_info(300.2)
        for info in (source, result):
            info["chapters"] = []
            for track in info["streams"]:
                track["start_time"] = "0"
        source["streams"][0]["sample_aspect_ratio"] = "406:405"
        result["streams"][0].update(codec_name="hevc", codec_tag_string="hvc1", nb_frames=19999)
        result["streams"][1]["start_time"] = "0.06"
        original = self.source.read_bytes()
        with patch("compression.metadata", side_effect=[source, result]), \
                patch("compression.probe"), patch("compression.ffmpeg"):
            self.call("start", files=[1], replace=True)
            row = self.wait()["items"][0]
        self.assertEqual(row["state"], "failed")
        for detail in ("像素宽高比 406:405 → 1:1", "视频帧数 20000 → 19999",
                       "音频起始时间 0 → 0.06", "总时长 300 → 300.2"):
            self.assertIn(detail, row["reason"])
        self.assertEqual(self.source.read_bytes(), original)

    def test_batch_projects_sample_ratio_to_whole_file(self):
        def packets(path, args, consume, warnings, check):
            if "frame=width,height" in args:
                consume("720,406")
                return
            start = args[args.index("-read_intervals") + 1].split("%")[0]
            consume(f"{start},10000")

        def encode(source, partial, duration, progress, check, start=None, **kwargs):
            if start is None:
                raise RuntimeError("开始整片编码")
            partial.write_bytes(b"x" * encoded)

        for size, encoded, expected in [(100_000_000, 8501, "15%"), (50_000_000, 8001, "10 MB"),
                                        (100_000_000, 8500, None), (50_000_000, 8000, None)]:
            with self.subTest(size=size, encoded=encoded):
                self.resize_source(size)
                with patch("compression.metadata", return_value=self.video_info(300)), \
                        patch("compression.probe", packets), patch("compression.ffmpeg", encode):
                    self.call("start", root=self.rid, new_only=False)
                    row = self.wait()["items"][0]
                if expected:
                    self.assertEqual(row["state"], "skipped")
                    self.assertIn("试压", row["reason"])
                    self.assertIn(expected, row["reason"])
                else:
                    self.assertEqual(row["reason"], "开始整片编码")
        self.assertFalse(list(self.data.rglob("*.mp4")))

    def test_single_requires_both_savings_even_when_replacing(self):
        def encode(source, partial, sample, progress, check, **options):
            self.assertFalse(sample)
            with partial.open("wb") as f:
                f.truncate(size - saved)

        for size, saved, expected in [(100_000_000, 14_999_999, "15%"), (40_000_000, 9_999_999, "10 MB"),
                                      (100_000_000, 15_000_000, None), (40_000_000, 10_000_000, None)]:
            with self.subTest(size=size, saved=saved):
                self.resize_source(size)
                with patch("compression.transcode", encode):
                    self.call("start", files=[1], replace=True)
                    row = self.wait()["items"][0]
                if expected:
                    self.assertEqual(row["state"], "skipped")
                    self.assertIn(expected, row["reason"])
                    self.assertEqual(self.source.stat().st_size, size)
                else:
                    self.assertTrue(row["replaced"])
                    self.assertEqual(self.source.stat().st_size, size - saved)

    @patch.multiple("compression", MIN_BATCH_BYTES=50, MIN_SAVED_BYTES=10)
    def test_replacement_is_opt_in_and_survives_pause(self):
        with self.assertRaises(ValueError):
            self.call("start", files=[1], replace="false")
        with patch("compression.in_window", return_value=False):
            self.call("start", root=self.rid, replace=True, night=True)
            self.call("pause")
            self.assertTrue(self.wait()["replace"])
        self.lib = Library(self.data)
        self.addCleanup(self.lib.compression.close)
        self.assertTrue(self.call("status")["replace"])
        with self.lib.catalog.connect() as db:
            db.execute("UPDATE media SET favorite=1,played=123 WHERE file=1")
            db.execute("INSERT INTO health_reports(file,state) VALUES(1,'ok')")
        old_copy = self.data / "compressed" / str(self.rid) / self.source.name
        old_copy.parent.mkdir(parents=True)
        old_copy.write_bytes(b"stale")

        def encode(source, partial, sample, progress, check, **options):
            self.assertEqual(partial.parent.parent, source.parent)
            self.assertEqual(source.read_bytes(), b"original" * 100)
            partial.write_bytes(b"verified")
            self.lib.catalog.rescan(self.rid)
            self.assertEqual(self.lib.catalog.roots()[0]["count"], 1)

        with patch("compression.transcode", encode):
            self.call("resume", night=False)
            data = self.wait()
        self.assertEqual(data["items"][0]["state"], "ok", data)
        self.assertTrue(data["items"][0]["replaced"])
        self.assertEqual(self.source.read_bytes(), b"verified")
        self.assertEqual(old_copy.read_bytes(), b"stale")
        self.assertEqual(self.lib.compression.copy_path(1), str(self.source))
        with self.lib.catalog.connect() as db:
            row = db.execute("SELECT size,modified,favorite,played FROM media WHERE file=1").fetchone()
            self.assertEqual(tuple(row), (8, self.source.stat().st_mtime_ns, 1, 123))
            self.assertFalse(db.execute("SELECT 1 FROM health_reports").fetchone())
        self.call("start", root=self.rid, replace=True, new_only=False)
        self.assertEqual(self.wait()["saved"], 792)

    def test_interior_timing_change_blocks_replacement(self):
        import compression
        self.assertTrue(hasattr(compression, "verify_timing"))

        def packets(path, options, consume, warnings, check):
            for row in ("0,0", "1,0", "0,0.040" if path == self.source else "0,0.045", "0,0.08"):
                consume(row)

        with patch("compression.probe", packets):
            with self.assertRaisesRegex(RuntimeError, "时间戳"):
                compression.verify_timing(self.source, self.base / "output", lambda: None)

    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_replacement_errors_leave_original_and_cleanup(self):
        for problem in ("decode", "small", "locked", "pause", "source_changed"):
            with self.subTest(problem=problem):
                original = self.source.read_bytes()

                def encode(source, partial, sample, progress, check, **options):
                    partial.write_bytes(original if problem == "small" else b"temp")
                    if problem == "decode":
                        raise RuntimeError("解码失败")
                    if problem == "pause":
                        self.lib.compression.stop.set()
                    if problem == "source_changed":
                        source.write_bytes(b"new external original")

                with patch("compression.transcode", encode), patch("compression.os.replace", side_effect=PermissionError("locked")):
                    self.call("start", files=[1], replace=True)
                    data = self.wait()
                self.assertEqual(self.source.read_bytes(), b"new external original" if problem == "source_changed" else original)
                self.assertEqual(list(self.root.iterdir()), [self.source])
                if problem == "pause":
                    self.assertEqual(data["pending"], 1)
                    self.call("clear")
                else:
                    self.assertEqual(data["items"][0]["state"], "skipped" if problem == "small" else "failed")
                with self.lib.catalog.connect() as db:
                    self.assertEqual(db.execute("SELECT size FROM media").fetchone()[0], len(original))

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_sequential_sample_keeps_only_requested_interval(self):
        import compression
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=40", "-f", "lavfi", "-i",
                        "sine=duration=40", "-c:v", "libx264", "-c:a", "aac", str(self.source)], check=True)
        output = self.base / "sample.mp4"
        video = compression.metadata(self.source, lambda: None)["streams"][0]
        compression.ffmpeg(self.source, output, 20, lambda n: None, lambda: None, start=15,
                           compat=video, sequential=True)
        v, a = compression.metadata(output, lambda: None)["streams"]
        self.assertEqual(int(v["nb_frames"]), 480)
        self.assertAlmostEqual(float(a["duration"]), 20, delta=.05)

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_real_resolution_change_uses_compatibility_mode(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        stream = self.base / "mixed.h264"
        with stream.open("wb") as out:
            for dims in ["720x406,setsar=406/405:max=406", "320x240"]:
                subprocess.run([str(ff), "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc2=rate=24:duration=4:size={dims}", "-c:v", "libx264",
                                "-bf", "0", "-crf", "10", "-f", "h264", "pipe:1"], stdout=out, check=True)
        subprocess.run([str(ff), "-v", "error", "-y", "-r", "24", "-i", str(stream),
                        "-f", "lavfi", "-i", "sine=duration=8", "-c:v", "copy", "-c:a", "aac",
                        str(self.source)], check=True)
        self.lib.catalog.rescan(self.rid)
        import compression
        with patch("compression.ffmpeg", wraps=compression.ffmpeg) as encode:
            self.call("start", files=[1])
            row = self.wait()["items"][0]
        self.assertEqual(row["state"], "ok", row["reason"])
        compat = encode.call_args_list[0].kwargs["compat"]
        self.assertEqual(compat["width"], 720)
        self.assertEqual(compat["sample_aspect_ratio"], "406:405")
        output = compression.metadata(self.lib.compression.copy_path(1), lambda: None)
        self.assertEqual(output["streams"][0]["sample_aspect_ratio"], "406:405")

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_recovery_across_resolution_and_pts_regression(self):
        import compression
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        stream = self.base / "change.h264"
        with stream.open("wb") as out:
            for dims in ("480x270", "720x406"):
                subprocess.run([str(ff), "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc2=rate=24:duration=2:size={dims}", "-c:v", "libx264",
                                "-bf", "0", "-f", "h264", "pipe:1"], stdout=out, check=True)
        clean = self.base / "clean.mp4"
        subprocess.run([str(ff), "-v", "error", "-r", "24", "-i", str(stream),
                        "-f", "lavfi", "-i", "anullsrc=d=4", "-c:v", "copy", "-c:a", "aac",
                        "-video_track_timescale", "12288", str(clean)], check=True)
        subprocess.run([str(ff), "-v", "error", "-y", "-i", str(clean), "-c", "copy",
                        "-bsf:v", "setts=pts='if(eq(N,47),PTS+660,PTS)'", str(self.source)], check=True)
        video = compression.metadata(self.source, lambda: None)["streams"][0]
        pts, _ = compression.visible_timeline(self.source, video, lambda: None)
        self.assertLess(pts[48], pts[47])
        note = compression.transcode(self.source, self.base / "output.mp4", False,
                                     lambda *a: None, lambda: None, repair=True, recovery="join")
        self.assertIn("最大偏差", note)

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_real_duplicate_video_timestamp_requires_review(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        clean = self.base / "clean.mp4"
        subprocess.run([str(ff), "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=6", "-f", "lavfi", "-i", "sine=duration=6",
                        "-c:v", "libx264", "-bf", "0", "-crf", "10", "-video_track_timescale", "12288",
                        "-c:a", "aac", str(clean)], check=True)
        subprocess.run([str(ff), "-v", "error", "-y", "-i", str(clean), "-c", "copy",
                        "-bsf:v", "setts=pts='if(eq(N,50),PTS+512,PTS)'", str(self.source)], check=True)
        original = self.source.read_bytes()
        self.lib.catalog.rescan(self.rid)
        self.call("start", files=[1], replace=True)
        row = self.wait()["items"][0]
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(row["state"], "review", row)
        self.assertFalse(row["replaced"])
        self.assertTrue(Path(self.lib.compression.copy_path(1)).is_file())

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_replace_only_successful_real_encode(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24:duration=6", "-f", "lavfi", "-i",
                        "sine=duration=6", "-c:v", "libx264", "-crf", "10", "-c:a", "aac",
                        str(self.source)], check=True)
        initial = self.source.stat().st_size
        bad = self.root / "broken.mp4"
        bad.write_bytes(b"preserve me")
        self.lib.catalog.rescan(self.rid)
        import compression
        with patch("compression.ffmpeg", wraps=compression.ffmpeg) as encode:
            self.call("start", files=[1, 2], replace=True)
            data = self.wait()
        self.assertIsNone(encode.call_args_list[0].kwargs["compat"])
        self.assertCountEqual([r["state"] for r in data["items"]], ["ok", "failed"], data)
        self.assertLessEqual(self.source.stat().st_size, initial * .85)
        self.assertIn(b"hvc1", self.source.read_bytes())
        self.assertEqual(bad.read_bytes(), b"preserve me")
        self.assertFalse(list(self.data.rglob("*.mp4")))

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_irregular_timestamps_do_not_round_to_same_frame_when_verifying(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=160x96:rate=24:duration=24", "-f", "lavfi", "-i",
                        "sine=duration=24", "-vf", "settb=1/90000,setpts=PTS-150*max(0\\,N-550)",
                        "-c:v", "libx264", "-crf", "10", "-enc_time_base:v", "1/90000",
                        "-fps_mode", "passthrough", "-c:a", "aac", str(self.source)], check=True)
        self.lib.catalog.rescan(self.rid)
        self.call("start", files=[1])
        row = self.wait()["items"][0]
        self.assertEqual(row["state"], "ok", row["reason"])

    @unittest.skipUnless(os.environ.get("FILM_MEDIA_TEST"), "需要本机 FFmpeg")
    def test_real_encode_verify_and_reopen(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        subprocess.run([str(ff), "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=4:duration=300", "-f", "lavfi", "-i",
                        "sine=duration=300", "-vf", "setsar=16/15", "-c:v", "libx264",
                        "-b:v", "1500k", "-minrate", "1500k", "-maxrate", "1500k",
                        "-bufsize", "3000k", "-x264-params", "nal-hrd=cbr",
                        "-c:a", "aac", str(self.source)], check=True)
        initial = self.source.read_bytes()
        self.assertGreaterEqual(len(initial), 50_000_000)
        for n in range(3):
            (self.root / f"copy-{n}.mp4").write_bytes(initial)
        (self.root / "small.mp4").write_bytes(b"tiny")
        self.lib.catalog.rescan(self.rid)
        self.call("start", root=self.rid)
        deadline = time.monotonic() + 10
        while len(self.call("status")["active"]) < 4 and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(len(self.call("status")["active"]), 4)
        data = self.wait()
        self.assertEqual(data["pending"], 0, data["message"])
        self.assertCountEqual([r["state"] for r in data["items"]], ["ok"] * 4 + ["skipped"], data)
        self.assertEqual(self.source.read_bytes(), initial)
        outputs = list(self.data.rglob("*.mp4"))
        self.assertEqual(len(outputs), 4)
        self.assertTrue(all(output.stat().st_size < len(initial) for output in outputs))
        self.assertEqual(Library(self.data).dispatch("compression/status", {})["saved"],
                         sum(len(initial) - output.stat().st_size for output in outputs))
