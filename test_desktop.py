"""Optional Windows playback test. Only generated test patterns are opened."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import app


@unittest.skipUnless(os.environ.get("FILM_DESKTOP_TEST"), "opt-in WebView2 / libmpv test")
class DesktopTest(unittest.TestCase):
    def test_play_and_return(self):
        self.assertTrue((app.PROJECT / "desktop.py").exists(), "Desktop player is missing")
        sys.path.insert(0, str(app.DESKTOP_RUNTIME))
        import webview
        import desktop

        with tempfile.TemporaryDirectory(dir=app.PROJECT) as tmp:
            base = Path(tmp)
            folder = base / "test videos"
            folder.mkdir()
            clip = folder / "测试 01.mp4"
            ffmpeg = app.PROJECT.parent / "video-dedup/tools/ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
            subprocess.run([ffmpeg, "-v", "error", "-n", "-f", "lavfi", "-i",
                            "testsrc2=size=640x360:rate=24:duration=30", "-c:v", "libx264",
                            "-preset", "ultrafast", clip], check=True, timeout=15)
            clip.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:24,000\nTEST\n", "utf-8")
            broken = folder / "测试 02.mp4"
            broken.write_bytes(b"not a valid video")
            with app.create_server(base / "state", 0) as server:
                server.library.catalog.add_root(folder)
                errors = []
                ready = threading.Event()

                def wait(predicate):
                    for _ in range(150):
                        if predicate():
                            return
                        time.sleep(.1)
                    self.fail("Timed out: " + str(predicate.__code__.co_firstlineno))

                def check(window):
                    try:
                        wait(lambda: window.evaluate_js("!!document.querySelector('.work')"))
                        wait(lambda: window.evaluate_js(
                            "(() => { const v = document.querySelector('.cover video:not([hidden])');"
                            "return !!v && v.muted && v.paused && v.currentTime > 0 && v.readyState >= 2; })()"))
                        self.assertFalse(window.evaluate_js("!!document.querySelector('.cover canvas')"))
                        window.run_js("document.querySelector('.work').click()")
                        window.run_js("document.querySelector('.file-record button').click()")
                        wait(lambda: getattr(server.library.player, "engine", None) is not None)
                        view = server.library.player
                        mpv = view.engine
                        wait(lambda: (mpv.time_pos or 0) > .2)
                        self.assertEqual(Path(mpv.path), clip)
                        self.assertGreater(mpv.wid, 0)
                        self.assertEqual(mpv.width, 640)
                        self.assertTrue(any(t["type"] == "sub" for t in mpv.track_list))
                        print("Desktop video output", mpv.current_vo, "decoder", mpv.hwdec_current, flush=True)
                        from System import Action
                        ui = lambda fn: window.native.Invoke(Action(fn))
                        ui(view.pause.PerformClick)
                        wait(lambda: mpv.pause)
                        ui(view.bar.Items[2].PerformClick)
                        wait(lambda: mpv.speed == 1.25)
                        mpv.command("seek", 12, "absolute+exact")
                        wait(lambda: abs((mpv.time_pos or 0) - 12) < .2)
                        ui(view.full.PerformClick)
                        wait(lambda: window.native.is_fullscreen)
                        ui(view.full.PerformClick)
                        wait(lambda: not window.native.is_fullscreen)
                        ui(view.back.PerformClick)
                        wait(lambda: mpv.idle_active and window.native.webview.Visible)
                        self.assertTrue(window.evaluate_js("document.querySelector('dialog').open"))
                        item = server.library.catalog.local("测试 01")[0]["files"][0]
                        saved = server.library.dispatch("resume", {"id": item["id"]})
                        self.assertAlmostEqual(saved["seconds"], 12, delta=1)
                        window.run_js("document.querySelector('.file-record button').click()")
                        wait(lambda: (mpv.time_pos or 0) > 10)
                        ui(view.full.PerformClick)
                        wait(lambda: window.native.is_fullscreen)
                        mpv.command("seek", 29.8, "absolute+exact")
                        wait(lambda: mpv.idle_active and window.native.webview.Visible)
                        self.assertFalse(window.native.is_fullscreen)
                        self.assertFalse(mpv.fullscreen)
                        window.run_js("document.querySelector('dialog').close()")
                        wait(lambda: not window.evaluate_js("document.querySelector('dialog').open"))
                        window.run_js("document.querySelectorAll('.work')[1].click()")
                        window.run_js("document.querySelector('.file-record button').click()")
                        wait(lambda: window.evaluate_js("document.querySelector('#panel-status').textContent.includes('播放失败')"))
                        self.assertTrue(window.native.webview.Visible)
                        ready.set()
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        window.destroy()

                def run_check():
                    while not webview.windows:
                        time.sleep(.05)
                    window = webview.windows[0]
                    window.events.loaded.wait(15)
                    check(window)

                threading.Thread(target=run_check, daemon=True).start()
                desktop.run(server)
                if errors:
                    raise errors[0]
                self.assertTrue(ready.is_set())
