import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from app import Library, PROJECT


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=PROJECT)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "films"
        self.root.mkdir()
        self.video = self.root / "sample.mp4"
        self.video.write_bytes(b"test")
        self.data = self.base / "data"
        self.lib = Library(self.data)
        self.rid = self.lib.catalog.add_root(self.root)
        self.assertTrue(hasattr(self.lib, "health"), "Missing read-only inspection queue")
        self.queue = self.lib.health
        self.addCleanup(self.queue.close)

    def wait(self):
        for _ in range(500):
            data = self.lib.dispatch("health/status", {})
            if not data["running"]:
                return data
            time.sleep(.02)
        self.fail("queue still running")

    def run_root(self, mode="deep"):
        self.lib.dispatch("health/start", {"root": self.rid, "mode": mode})
        return self.wait()

    def test_cache_depth_change_and_reopen(self):
        with patch("health.inspect_video", return_value={"state": "ok"}) as inspect:
            self.assertEqual(self.run_root("quick")["today"]["ok"], 1)
            self.run_root()
            self.run_root("quick")
            self.run_root()
            self.assertEqual(inspect.call_count, 2)
            self.video.write_bytes(b"changed")
            self.run_root()
            self.assertEqual(inspect.call_count, 3)
        saved = Library(self.data).dispatch("health/status", {})
        self.assertEqual(saved["items"][0]["mode"], "deep")
        self.assertEqual(saved["pending"], 0)

    def test_single_file_and_retry_after_error(self):
        (self.root / "other.mp4").touch()
        self.lib.catalog.rescan(self.rid)
        with patch("health.inspect_video", side_effect=[RuntimeError("broken"), {"state": "ok"}]):
            for state in ("failed", "ok"):
                self.lib.dispatch("health/start", {"file": 1, "mode": "deep"})
                data = self.wait()
                self.assertEqual(len(data["items"]), 1)
                self.assertEqual(data["items"][0]["state"], state)
        self.assertEqual(self.video.read_bytes(), b"test")

    def test_status_polls_again_if_job_finishes_during_report_read(self):
        import threading
        from contextlib import contextmanager
        connect = self.lib.catalog.connect
        release = threading.Event()
        self.queue.worker = threading.Thread(target=release.wait, args=(3,))
        self.queue.worker.start()

        @contextmanager
        def finishing():
            with connect() as db:
                yield db
            release.set()
            self.queue.worker.join()

        with patch.object(self.lib.catalog, "connect", finishing):
            self.assertTrue(self.queue.status()["running"])
        self.assertFalse(self.queue.status()["running"])

    def test_pause_resume_checks_disk_and_preserves_pending(self):
        with patch("health.in_window", return_value=False):
            self.lib.dispatch("health/start", {"root": self.rid, "mode": "deep", "night": True})
            self.lib.dispatch("health/pause", {})
            self.assertEqual(self.wait()["pending"], 1)
        other = Library(self.data)
        self.lib = other
        self.addCleanup(other.health.close)
        self.assertFalse(other.health.status()["running"])
        with patch("health.volume", return_value=-1), patch("health.inspect_video") as inspect:
            other.dispatch("health/resume", {"night": False})
            time.sleep(.1)
            self.assertEqual(other.health.status()["pending"], 1)
            self.assertIn("磁盘", other.health.status()["message"])
            inspect.assert_not_called()
        with patch("health.inspect_video", return_value={"state": "ok"}):
            other.dispatch("health/resume", {})
            self.assertEqual(self.wait()["pending"], 0)

    def test_stops_after_three_failures_and_can_clear(self):
        for i in range(4):
            (self.root / f"{i}.mp4").touch()
        with patch("health.inspect_video", side_effect=RuntimeError("same")):
            data = self.run_root()
            self.assertEqual(data["pending"], 2)
            self.assertEqual(data["today"]["failed"], 3)
            self.lib.dispatch("health/clear", {})
            self.assertEqual(self.wait()["pending"], 0)
            self.assertEqual(len(self.wait()["items"]), 3)

    def test_low_space_pauses_without_marking_source(self):
        with patch("health.shutil.disk_usage") as disk:
            disk.return_value.free = 1
            data = self.run_root()
            self.assertIn("空间", data["message"])
            self.assertEqual(data["pending"], 1)
            self.assertFalse(data["items"])

    def test_single_exception_does_not_block_next_file(self):
        (self.root / "second.mp4").touch()
        with patch("health.inspect_video", side_effect=[RuntimeError("bad"), {"state": "ok"}]):
            data = self.run_root()
            self.assertEqual(data["today"]["ok"], 1)
            self.assertEqual(data["today"]["failed"], 1)

    def test_rejects_arbitrary_paths_and_invalid_selection(self):
        for data in ({"path": str(self.video)}, {"file": 900}, {"root": 99},
                     {"root": self.rid, "mode": "compress"}):
            with self.assertRaises(ValueError):
                self.lib.dispatch("health/start", {"mode": "quick", **data})

    def test_force_check_can_refresh_an_unchanged_file(self):
        with patch("health.inspect_video", return_value={"state": "ok"}) as inspect:
            self.run_root()
            self.lib.dispatch("health/start", {"file": 1, "mode": "deep", "force": True})
            self.wait()
            self.assertEqual(inspect.call_count, 2)

    def test_silent_decoder_frame_loss_is_flagged(self):
        def partial(path, options, consume, warnings, check):
            if "-show_frames" in options:
                consume("frame|stream_index=0|best_effort_timestamp_time=0|duration_time=0.04")
            else:
                consume(json.dumps(dict(format=dict(duration="0.08"), streams=[
                    dict(index=0, codec_type="video", nb_frames="2")])))
        with patch("health.probe", partial):
            result = self.run_root()["items"][0]
        self.assertEqual(result["state"], "review")
        self.assertIn("解码 1 帧", self.lib.dispatch("health/detail", {"file": 1})["issues"][0])

    def test_comparison_restricted_to_registered_pair(self):
        folder = self.base / "整片压缩"
        folder.mkdir()
        selection = self.base / "1080p 对照"
        selection.mkdir()
        (selection / "选片.json").write_text(json.dumps({"source": str(self.video)}))
        copy = folder / "a.mp4"
        copy.write_bytes(b"copy")
        report = dict(file=copy.name, source_record="../1080p 对照/选片.json",
                      source_bytes=4, output_bytes=4, video_gap_seconds=[12, 14],
                      silence_seconds=[12, 13], savings_pct=0, full_decode_success=True)
        (folder / "a 检验.json").write_text(json.dumps(report))
        with patch("review.FOLDER", folder), patch("review.subprocess.Popen") as launch:
            info = self.lib.dispatch("review/list", {})["pairs"][0]
            self.lib.dispatch("review/play", {"id": info["id"], "start": 8})
            cmd = [str(x) for x in launch.call_args.args[0]]
            self.assertIn(str(self.video), cmd)
            self.assertIn("--external-file=" + str(copy), cmd)
            self.assertIn("--lavfi-complex=[vid1][vid2]hstack[vo]", cmd)
            for invalid in ("../a", str(copy)):
                with self.assertRaises(ValueError):
                    self.lib.dispatch("review/play", {"id": invalid})
            self.video.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                self.lib.dispatch("review/play", {"id": info["id"]})
            self.assertEqual(launch.call_count, 1)

    @unittest.skipUnless(os.getenv("FILM_MEDIA_TEST"), "opt-in local FFmpeg test")
    def test_real_decode_and_zero_region(self):
        tools = PROJECT.parent / "video-dedup/tools/ffmpeg-9.1-essentials_build/bin"
        fixture = self.base / "fixture.mp4"
        subprocess.run([tools / "ffmpeg.exe", "-v", "error", "-n", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=25:duration=4", "-f", "lavfi", "-i",
                        "sine=duration=4", "-map", "0:v", "-map", "1:a", "-map", "1:a",
                        "-c:v", "libx264", "-g", "25", "-c:a", "aac", fixture], check=True)
        self.video.write_bytes(fixture.read_bytes())
        self.video.with_suffix(".zh.srt").touch()
        good = self.run_root()["items"][0]
        self.assertEqual(good["state"], "ok", good)
        detail = self.lib.dispatch("health/detail", {"file": good["id"]})
        self.assertEqual(detail["streams"][0]["decoded"], 100)
        self.assertGreater(detail["streams"][2]["decoded"], 100)
        self.assertEqual(detail["subtitles"], ["sample.zh.srt"])
        body = bytearray(self.video.read_bytes())
        pos = body.index(b"mdat") + 50000
        body[pos:pos+24000] = bytes(24000)
        self.video.write_bytes(body)
        bad = self.run_root()["items"][0]
        self.assertEqual(bad["state"], "review", bad)
        detail = self.lib.dispatch("health/detail", {"file": bad["id"]})
        self.assertTrue(detail["issues"])
        self.assertTrue(detail["zero_packets"])
        self.assertEqual(self.video.read_bytes(), body)
