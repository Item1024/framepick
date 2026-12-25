"""Windows single-user film library, served only on the loopback interface."""

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import urlopen

from catalog import Catalog
from compression import CompressionQueue
from duplicates import DuplicateScan
from health import HealthQueue
import posters
from review import play_external, review
import providers


APP_ID = "framepick"
PROJECT = Path(__file__).resolve().parent
DESKTOP_RUNTIME = Path(os.environ.get("LOCALAPPDATA", PROJECT)) / "Framepick" / "runtime-py311"
STATIC = PROJECT / "static"
PORT = 8728
SOURCES = {"tmdb": "TMDB_READ_TOKEN", "tpdb": "THEPORNDB_TOKEN"}
OK = {"ok": True}


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def user_secret(value, decrypt=False):
    """Wrap stored tokens with the signed-in Windows user's DPAPI key."""
    buf = ctypes.create_string_buffer(value)
    src = Blob(len(value), ctypes.cast(buf, ctypes.c_void_p))
    dest = Blob()
    crypto = ctypes.windll.crypt32
    fn = crypto.CryptUnprotectData if decrypt else crypto.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dest)):
        raise ValueError("Windows 无法读取或保存凭据，请重新填写或使用环境变量。")
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


class Library:
    def __init__(self, data_dir):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = data_dir / "library.sqlite3"
        self.catalog = Catalog(self.db)
        self.preview = "/preview/" + secrets.token_urlsafe(24) + "/"
        with self.catalog.connect() as db:
            pref = db.execute("SELECT value FROM preferences WHERE name='hidden'").fetchone()
            self.hidden = bool(pref and pref[0])
        self.player = play_external
        self.duplicates = DuplicateScan(self.catalog, data_dir / "duplicates")
        self.health = HealthQueue(self.catalog)
        self.compression = CompressionQueue(self.catalog)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS credentials(source TEXT PRIMARY KEY, secret BLOB NOT NULL)")

    def configured(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            saved = dict(db.execute("SELECT source, 1 FROM credentials"))
        return {s: bool(saved.get(s) or os.environ.get(env)) for s, env in SOURCES.items()}

    def token(self, source):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT secret FROM credentials WHERE source=?", (source,)).fetchone()
        if row:
            return user_secret(row[0], decrypt=True).decode()
        return os.environ.get(SOURCES[source], "").strip()

    def save_tokens(self, data):
        with contextlib.closing(sqlite3.connect(self.db, timeout=15)) as db, db:
            for source, value in data.items():
                if source not in SOURCES or not isinstance(value, str) or len(value) > 4096:
                    raise ValueError("资料源或凭据格式无效。")
                value = value.strip()
                if value:
                    db.execute("INSERT OR REPLACE INTO credentials VALUES (?,?)",
                               (source, user_secret(value.encode())))
                else:
                    db.execute("DELETE FROM credentials WHERE source=?", (source,))

    def dispatch(self, route, data):
        catalog = self.catalog
        if route == "state":
            roots = catalog.roots()
            return {"roots": roots, "configured": self.configured(), "preview": self.preview, "hidden": self.hidden,
                    "count": sum(item["count"] for item in roots)}
        if route == "local":
            return {"works": catalog.local(data.get("q", ""), data.get("root_id"))}
        if route == "duplicates/status":
            return self.duplicates.status()
        if route == "duplicates/start":
            return self.duplicates.start()
        if route.startswith("health/"):
            return self.health.command(route.split("/")[1], data)
        if route == "compression/play":
            self.player(self.compression.copy_path(int(data["file"])))
            return OK
        if route.startswith("compression/"):
            return self.compression.command(route.split("/")[1], data)
        if route in ("review/list", "review/play"):
            return review(catalog, route, data)
        if route == "online":
            source = data["source"]
            if source not in SOURCES:
                raise ValueError("未知资料源。")
            token = self.token(source)
            if not token:
                raise ValueError("请先在资料源设置中填写访问令牌。")
            return providers.query(source, data.get("q", ""), token, int(data.get("page", 1)),
                                   data.get("person_id"))
        if route == "merge":
            return {"works": catalog.merge(data["works"], data.get("q", ""),
                                           data.get("include_local", True))}
        if route == "settings":
            self.save_tokens(data)
        elif route == "roots/add":
            value = data["path"].strip()
            if not value or not Path(value).is_absolute():
                raise ValueError("请输入文件夹的完整路径。")
            catalog.add_root(value)
        elif route == "roots/scan":
            catalog.rescan(int(data["id"]))
        elif route == "roots/remove":
            catalog.remove_root(int(data["id"]))
        elif route == "link":
            catalog.link(int(data["file_id"]), data["work"])
        elif route == "resume":
            path = catalog.file_path(int(data["id"]))
            # mpv names each watch-later file after the absolute path it was given.
            key = hashlib.md5(path.encode("utf-8"), usedforsecurity=False).hexdigest().upper()
            try:
                record = (self.db.parent / "watch-later" / key).read_text("utf-8")
            except (OSError, UnicodeError):
                return {"seconds": 0}
            start = re.search(r"(?m)^start=(\d{1,10}(?:\.\d+)?)$", record)
            return {"seconds": float(start[1]) if start else 0}
        elif route == "play":
            fid = int(data["id"])
            self.player(catalog.file_path(fid))
            with catalog.connect() as db:
                db.execute("UPDATE media SET played=? WHERE file=?", (time.time_ns() // 1000000, fid))
        elif route == "favorite":
            with catalog.connect() as db:
                if not db.execute("UPDATE media SET favorite=? WHERE file=?",
                                  (bool(data["value"]), int(data["id"]))).rowcount:
                    raise ValueError("找不到该文件，请重新扫描目录。")
        elif route == "history/clear":
            with catalog.connect() as db:
                db.execute("UPDATE media SET played=NULL WHERE played IS NOT NULL")
        elif route == "cover" or route.startswith("posters/"):
            return posters.dispatch(self, route, data)
        elif route == "pick":
            # Tk owns its event loop on the main thread of this short-lived process.
            result = subprocess.run([sys.executable, str(PROJECT / "app.py"), "--pick"],
                                    capture_output=True, check=False)
            if result.returncode:
                raise ValueError("系统目录选择器未能打开，请手动输入文件夹路径。")
            return {"path": result.stdout.decode("utf-8").strip()}
        else:
            raise KeyError(route)
        return OK


ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("build/app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
ROUTES = {"state", "local", "online", "merge", "settings", "roots/add", "roots/scan",
          "roots/remove", "link", "play", "resume", "pick", "duplicates/start", "duplicates/status",
          "health/status", "health/start", "health/pause", "health/resume", "health/clear",
          "compression/status", "compression/start", "compression/pause", "compression/resume", "compression/clear",
          "compression/pause-after", "compression/terminate", "compression/play",
          "health/detail", "review/list", "review/play", "cover", "favorite", "history/clear",
          "posters/privacy", "posters/plan", "posters/upload", "posters/reset", "posters/auto",
          "posters/select", "posters/preview"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, payload, mime="application/json"):
        if mime == "application/json":
            payload = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; "
                         "frame-ancestors 'none'; base-uri 'none'; img-src 'self' data:")
        self.end_headers()
        self.wfile.write(payload)

    def local_host(self):
        port = self.server.server_port
        return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def preview_video(self, identifier):
        lib = self.server.library
        if lib.hidden or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            return self.reply(403, {})
        try:
            path = Path(lib.catalog.file_path(int(identifier)))
            if path.suffix.lower() not in {".mp4", ".m4v", ".webm", ".mov"}:
                return self.reply(404, {})
            stream = path.open("rb")
        except (ValueError, OSError):
            return self.reply(404, {})
        with stream:
            size = os.fstat(stream.fileno()).st_size
            req = self.headers.get("Range")
            match = re.fullmatch(r"bytes=(\d{1,20})-(\d{0,20})", req or "bytes=0-")
            if not match:
                return self.reply(416, {})
            start = int(match[1])
            end = min(size - 1, int(match[2] or size))
            if start > end:
                return self.reply(416, {})
            self.send_response(206 if req else 200)
            self.send_header("Accept-Ranges", "bytes")
            if req:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Type", "video/webm" if path.suffix.lower() == ".webm" else "video/mp4")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(end-start+1))
            self.end_headers()
            with contextlib.suppress(OSError):
                stream.seek(start)
                left = end-start+1
                while left and not lib.hidden:
                    block = stream.read(min(65536, left))
                    if not block:
                        break
                    self.wfile.write(block)
                    left -= len(block)

    def do_GET(self):
        if not self.local_host():
            return self.reply(403, {"error": "仅接受本机连接。"})
        route = urlsplit(self.path).path
        if route.startswith(self.server.library.preview):
            return self.preview_video(route.removeprefix(self.server.library.preview))
        if route == "/api/identity":
            return self.reply(200, {"app": APP_ID})
        if route not in ASSETS:
            return self.reply(404, {"error": "未找到页面。"})
        name, mime = ASSETS[route]
        self.reply(200, (STATIC / name).read_bytes(), mime)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if (not self.local_host() or self.headers.get("X-Framepick-Client") != "1" or
                (origin and origin != "http://" + self.headers["Host"])):
            return self.reply(403, {"error": "请在帧选本机页面操作。"})
        route = self.path.removeprefix("/api/")
        if route not in ROUTES:
            return self.reply(404, {"error": "未知操作。"})
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not (0 < size <= 16 * 1024 * 1024) or self.headers.get_content_type() != "application/json":
                raise ValueError("请求格式或大小无效。")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("请求应为 JSON 对象。")
            result = self.server.library.dispatch(route, data)
        except (KeyError, TypeError, AttributeError):
            return self.reply(400, {"error": "请求缺少必要信息或格式无效。"})
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        except RuntimeError as error:
            return self.reply(502, {"error": str(error)})
        except (OSError, sqlite3.Error):
            return self.reply(500, {"error": "操作失败，请检查目录访问权限、磁盘连接或 mpv。"})
        self.reply(200, result)


def create_server(data_dir, port):
    library = Library(Path(data_dir))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.library = library
    return server


def pick_folder():
    import tkinter as tk
    from tkinter.filedialog import askdirectory
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        folder = askdirectory(parent=root, title="选择要加入帧选的媒体文件夹", mustexist=True)
        sys.stdout.buffer.write(folder.encode("utf-8"))
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser(description="帧选 · 本机作品库")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--data-dir", type=Path, default=PROJECT / "data")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--pick", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.pick:
        pick_folder()
        return
    url = f"http://127.0.0.1:{args.port}"
    try:
        server = create_server(args.data_dir, args.port)
    except OSError as error:
        if args.desktop and getattr(error, "winerror", 0) == 10048:
            raise RuntimeError("端口已被占用。如果帧选已打开，请切换到原窗口。使用旧版时，请先关闭原来的启动窗口。") from error
        if args.browser:
            try:
                with urlopen(url + "/api/identity", timeout=1) as res:
                    if json.load(res).get("app") == APP_ID:
                        webbrowser.open(url)
                        return
            except (OSError, ValueError):
                pass
        raise
    with server:
        if args.desktop:
            sys.path.insert(0, str(DESKTOP_RUNTIME))
            from desktop import run
            run(server)
            return
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"帧选已启动  {url}\n关闭窗口或按 Ctrl+C 退出。", flush=True)
        if args.browser:
            webbrowser.open(url)
        try:
            with contextlib.suppress(KeyboardInterrupt):
                server.serve_forever()
        finally:
            server.library.compression.close()
            server.library.health.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if "--desktop" not in sys.argv:
            raise
        ctypes.windll.user32.MessageBoxW(None, str(error), "帧选无法启动", 16)
        sys.exit(1)
