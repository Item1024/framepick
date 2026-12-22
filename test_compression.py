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

        def block(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
            partial.write_bytes(b"copy")

        with patch("compression.transcode", encode):
            self.call("resume", night=False)
            self.wait()
            self.call("start", root=self.rid)
            self.assertEqual(self.wait()["items"][0]["state"], "ok")
        played = []
        self.lib.player = played.append
        self.call("play", file=1, path=str(self.source))
        self.assertEqual(played, [str(next(self.data.rglob("*.mp4")))])
        Path(played[0]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.call("play", file=1)
        self.call("start", root=self.rid)
        self.assertEqual(self.wait()["items"][0]["state"], "skipped")
        self.assertEqual(Path(played[0]).read_bytes(), b"tampered")

    def test_health_exceptions_are_not_reencoded(self):
        with self.lib.catalog.connect() as db:
            db.execute("INSERT INTO health_reports(file,state) VALUES(1,'review')")
        self.call("start", root=self.rid)
        data = self.wait()
        self.assertEqual(data["items"][0]["state"], "skipped")
        self.assertIn("体检", data["items"][0]["reason"])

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

        def encode(source, partial, sample, progress, check, repair=False):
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
        from compression import verify_timing

        def packets(path, options, consume, warnings, check):
            for row in ["0,0", "1,0", "0,0.040", "1,0.040"] if path == self.source else rows:
                consume(row)

        with patch("compression.probe", packets):
            rows = ["0,0", "1,0", "0,0.081", "1,0.040"]
            check = lambda: None
            note = verify_timing(self.source, self.base / "output", check, repair=True)
            self.assertIn("41.000 ms", note)
            with self.assertRaisesRegex(RuntimeError, "视频.*41.000 ms"):
                verify_timing(self.source, self.base / "output", check)
            for rows in (["0,0", "1,0", "0,0.160", "1,0.040"],
                         ["0,0", "1,0", "0,0", "1,0.040"],
                         ["0,0", "1,0", "0,0.040", "1,0.041"],
                         ["0,0", "1,0", "1,0.040"]):
                with self.assertRaisesRegex(RuntimeError, "时间戳"):
                    verify_timing(self.source, self.base / "output", check, repair=True)

    def test_compatibility_retry_is_bounded_and_sticks_for_full_encode(self):
        from compression import transcode
        for issue in ("[h264 @ test] decode_slice_header error", "Hardware frames are smaller than the encoder"):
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
            work = self.base / issue.split()[0]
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
            self.call("start", root=self.rid)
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
                    self.call("start", root=self.rid)
                    row = self.wait()["items"][0]
                if expected:
                    self.assertEqual(row["state"], "skipped")
                    self.assertIn("试压", row["reason"])
                    self.assertIn(expected, row["reason"])
                else:
                    self.assertEqual(row["reason"], "开始整片编码")
        self.assertFalse(list(self.data.rglob("*.mp4")))

    def test_single_requires_both_savings_even_when_replacing(self):
        def encode(source, partial, sample, progress, check, repair=False):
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

        def encode(source, partial, sample, progress, check, repair=False):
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
        self.call("start", root=self.rid, replace=True)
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

                def encode(source, partial, sample, progress, check, repair=False):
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
    @patch("compression.MIN_SAVED_BYTES", 10)
    def test_real_resolution_change_uses_compatibility_mode(self):
        ff = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
        stream = self.base / "mixed.h264"
        with stream.open("wb") as out:
            for dims in ["640x360", "320x240"]:
                subprocess.run([str(ff), "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc2=size={dims}:rate=24:duration=4", "-c:v", "libx264",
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
        self.assertEqual(encode.call_args_list[0].kwargs["compat"]["width"], 640)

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
