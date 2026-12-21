"""Windows desktop shell. The existing library page stays loaded behind the mpv view."""

import os
from pathlib import Path
import tempfile
import threading

import webview

from review import mpv_executable


class DesktopPlayer:
    def __init__(self, form, data):
        from System import Action
        from System.Drawing import Color, Font
        from System.Windows.Forms import DockStyle, Keys, Panel, ToolStrip, ToolStripButton, ToolStripLabel

        self.form = form
        self.data = data
        self.engine = None
        self.action = Action
        self.screen = Panel()
        self.screen.BackColor = Color.Black
        self.screen.Dock = DockStyle.Fill
        self.bar = ToolStrip()
        self.bar.Dock = DockStyle.Top
        self.bar.Font = Font("Microsoft YaHei UI", 10)
        self.bar.BackColor = Color.FromArgb(246, 243, 235)
        self.bar.AutoSize = False
        self.bar.Height = round(44 * form.DeviceDpi / 96)
        self.bar.GripStyle = getattr(type(self.bar.GripStyle), "Hidden")
        self.bar.Visible = self.screen.Visible = False
        form.Controls.Add(self.screen)
        form.Controls.Add(self.bar)
        self.screen.BringToFront()

        def button(label, click):
            item = ToolStripButton("  " + label + "  ")
            item.Click += lambda *_: click()
            self.bar.Items.Add(item)
            return item

        self.back = button("‹  返回片库", self.leave)
        self.pause = button("暂停 / 播放", lambda: self.engine.command("cycle", "pause"))
        button("倍速", lambda: self.engine.command("cycle-values", "speed", "1.25", "1.5", "2", "1"))
        button("字幕", lambda: self.engine.command("cycle", "sub"))
        self.full = button("全屏", self.toggle_full)
        self.decoder = ToolStripLabel()
        self.bar.Items.Add(self.decoder)
        form.KeyPreview = True

        def key_down(sender, event):
            if not self.screen.Visible:
                return
            actions = {Keys.Space: self.pause.PerformClick, Keys.F: self.toggle_full,
                       Keys.Escape: self.toggle_full if form.is_fullscreen else self.leave,
                       Keys.Left: lambda: self.engine.command("seek", -5),
                       Keys.Right: lambda: self.engine.command("seek", 5),
                       Keys.Up: lambda: self.engine.command("add", "volume", 5),
                       Keys.Down: lambda: self.engine.command("add", "volume", -5)}
            if event.KeyCode in actions:
                event.SuppressKeyPress = True
                actions[event.KeyCode]()

        form.KeyDown += key_down
        form.FormClosing += lambda *_: self.leave()

    def init_engine(self):
        # Load the standalone playback library only. Do not start Transub or load its scripts.
        folder = str(Path(mpv_executable()).parent)
        os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]
        import mpv
        watch = self.data / "watch-later"
        watch.mkdir(exist_ok=True)
        player = mpv.MPV(wid=self.screen.Handle.ToInt64() & 0xffffffff, vo="gpu", hwdec="auto",
                         config=False, load_scripts=False, ytdl=False, osc=True, input_default_bindings=True,
                         input_vo_keyboard=False, input_cursor=True, sub_auto="exact",
                         watch_later_dir=str(watch), watch_later_options="start", resume_playback=True)

        def post(fn):
            if not self.form.IsDisposed and not self.form.Disposing:
                self.form.BeginInvoke(self.action(fn))

        @player.event_callback("end-file")
        def ended(event):
            if event.data.reason in (mpv.MpvEventEndFile.EOF, mpv.MpvEventEndFile.ERROR):
                failed = event.data.reason == mpv.MpvEventEndFile.ERROR
                post(lambda: self.finish(failed))

        @player.property_observer("hwdec-current")
        def decoder(name, value):
            text = "硬件解码 · " + value if value and value != "no" else "软件解码"
            post(lambda: setattr(self.decoder, "Text", text))

        @player.property_observer("fullscreen")
        def fullscreen(name, enabled):
            if enabled is not None:
                post(lambda: self.set_full(enabled))

        self.engine = player

    def __call__(self, path):
        errors = []

        def open_file():
            if self.screen.Visible:
                errors.append("请先返回片库，再打开另一部视频。")
                return
            try:
                if not self.engine:
                    self.init_engine()
                self.form.webview.Visible = False
                self.bar.Visible = self.screen.Visible = True
                self.form.ActiveControl = self.bar
                self.engine.pause = False
                self.engine.play(path)
            except Exception as error:
                self.finish(False)
                errors.append(f"无法启动 mpv，请检查 libmpv-2.dll 和播放设置。{error}")

        self.form.Invoke(self.action(open_file))
        if errors:
            raise ValueError(errors[0])

    def set_full(self, enabled):
        if self.screen.Visible and self.form.is_fullscreen != enabled:
            self.form.toggle_fullscreen()
            self.bar.Visible = not enabled

    def toggle_full(self):
        self.engine.fullscreen = not self.form.is_fullscreen

    def finish(self, failed):
        if self.engine is not None:
            self.engine.fullscreen = False
        self.set_full(False)
        self.screen.Visible = self.bar.Visible = False
        self.form.webview.Visible = True
        self.form.webview.Focus()
        if failed:
            self.form.webview.ExecuteScriptAsync(
                "if (byId('panel').open) byId('panel-status').textContent = 'mpv 播放失败，请检查文件或硬盘连接。';"
                "else toast('mpv 播放失败，请检查文件或硬盘连接。')")

    def leave(self):
        if self.screen.Visible:
            if self.engine.time_pos is not None:
                self.engine.command("write-watch-later-config")
            self.engine.stop()
            self.finish(False)


def run(server):
    library = server.library
    window = webview.create_window("映目 · 个人作品库", f"http://127.0.0.1:{server.server_port}",
                                   width=1200, height=800, min_size=(720, 500), background_color="#101115")

    def attach():
        library.player = DesktopPlayer(window.native, library.db.parent)

    window.events.before_show += attach
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="film-shelf-", ignore_cleanup_errors=True) as cache:
            webview.start(gui="edgechromium", storage_path=cache)
    finally:
        server.shutdown()
        library.compression.close()
        library.health.close()
        if getattr(library.player, "engine", None):
            library.player.engine.terminate()
