"""Read-only, one-file-at-a-time media inspection for the local library."""

from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from duplicates import TOOLS


class Pause(Exception):
    pass


def volume(root):
    try:
        return root.stat().st_dev
    except OSError:
        return None


def in_window():
    return datetime.now().hour < 7


def probe(path, options, consume, warnings, check):
    bundled = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffprobe.exe"
    exe = str(bundled) if bundled.is_file() else shutil.which("ffprobe")
    if not exe:
        raise Pause("找不到 FFprobe，请检查工具目录。")
    args = [exe, "-v", "warning", "-threads", "2", "-protocol_whitelist", "file",
            "-format_whitelist", "mov,matroska,webm,avi,asf,flv,mpeg,mpegts,mpegvideo,h264,hevc",
            *options, "-i", str(path)]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                creationflags=flags)
    except OSError as error:
        raise Pause(f"无法启动 FFprobe，{error}") from error
    # Drain both pipes independently. Keep only the first diagnostic messages.
    last = time.monotonic()
    errors = []

    def read():
        nonlocal last
        try:
            for line in proc.stdout:
                last = time.monotonic()
                consume(line)
        except Exception as error:
            errors.append(error)
            proc.kill()

    def log():
        for line in proc.stderr:
            if len(warnings) < 12:
                warnings.append(line.strip()[:400])

    with proc:
        readers = [threading.Thread(target=fn, daemon=True) for fn in (read, log)]
        for reader in readers:
            reader.start()
        try:
            while proc.poll() is None:
                check()
                if time.monotonic() - last > 120:
                    raise RuntimeError("FFprobe 超过两分钟没有新数据")
                try:
                    proc.wait(.3)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                proc.kill()
            for reader in readers:
                reader.join()
    if errors:
        raise errors[0]
    if proc.returncode & 0xf0000000 == 0xc0000000:
        raise Pause(f"FFprobe 启动或运行异常，系统代码 {proc.returncode}。")
    if proc.returncode:
        raise RuntimeError("FFprobe 无法完成读取 · " + " ".join(warnings[:3]))


def fields(line):
    return dict(item.split("=", 1) for item in line.strip().split("|") if "=" in item)


def number(value):
    return float(value) if value and value != "N/A" else 0


def zero_packets(path, warnings, check):
    # Ignore padding outside media packets. Zero bytes alone do not prove damage.
    runs = []
    offset = 0
    with path.open("rb") as source:
        while block := source.read(2**20):
            check()
            for match in re.finditer(b"\0+", block):
                start, end = offset + match.start(), offset + match.end()
                if runs and runs[-1][1] == start:
                    runs[-1][1] = end
                elif end - start >= 4096 or end == offset + len(block):
                    runs.append([start, end])
            offset += len(block)
            runs = [r for r in runs if r[1] - r[0] >= 4096 or r[1] == offset]
            if len(runs) > 100:
                warnings.append("零值区过多，仅定位前 100 段。")
                break
    runs = [(a, b) for a, b in runs[:100] if b-a >= 4096]
    hits = {}

    def packet(line):
        if not line.startswith("packet|"):
            return
        data = fields(line)
        if data.get("pos", "N/A") == "N/A" or data.get("pts_time", "N/A") == "N/A":
            return
        pos, pts = int(data["pos"]), float(data["pts_time"])
        for a, b in runs:
            if pos < b and pos + int(data["size"]) > a:
                stream = data["stream_index"]
                item = hits.setdefault((a, stream), dict(offset=a, length=b-a, stream=stream,
                                                         start=pts, end=pts, count=0))
                item["count"] += 1
                item["start"] = min(pts, item["start"])
                item["end"] = max(pts + number(data.get("duration_time")), item["end"])

    if runs:
        probe(path, ["-show_packets", "-show_entries", "packet=stream_index,pos,size,pts_time,duration_time",
                     "-of", "compact"], packet, warnings, check)
    return list(hits.values())


def inspect_video(path, mode, progress, check):
    warnings, issues, lines = [], [], []
    entries = ("format=format_name,duration,size,bit_rate:chapter=id,start_time,end_time:"
               "stream=index,codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,time_base,"
               "sample_rate,channels,bit_rate,nb_frames,duration,start_time:stream_disposition=attached_pic")
    probe(path, ["-show_entries", entries, "-of", "json"], lines.append, warnings, check)
    data = json.loads("".join(lines))
    tracks = {s["index"]: s for s in data.get("streams", []) if s["codec_type"] in ("audio", "video")
              and not s.get("disposition", {}).get("attached_pic")}
    if not any(s["codec_type"] == "video" for s in tracks.values()):
        issues.append("未找到可检查的视频轨")
    data["subtitles"] = sorted(p.name for p in path.parent.iterdir()
                               if p.suffix.lower() in {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}
                               and p.name.casefold().startswith(path.stem.casefold() + "."))
    duration = number(data.get("format", {}).get("duration"))
    if not duration:
        issues.append("缺少有效时长")
    data["zero_packets"] = []
    if mode == "deep" and tracks:
        gaps = Counter()
        for track in tracks.values():
            track["decoded"] = 0

        def frame(line):
            if not line.startswith("frame|"):
                return
            f = fields(line)
            index = int(f["stream_index"])
            if index not in tracks:
                return
            track = tracks[index]
            track["decoded"] += 1
            raw = f.get("best_effort_timestamp_time")
            if raw in (None, "N/A"):
                track["missing_pts"] = track.get("missing_pts", 0) + 1
                return
            pts = float(raw)
            previous = track.get("last_pts", pts)
            if pts < previous or pts - track.get("end", pts) > .5:
                if gaps[index] < 5:
                    issues.append(f"轨道 {index} 时间戳跳变 {previous:.3f} → {pts:.3f} 秒")
                gaps[index] += 1
            track.setdefault("first_pts", pts)
            track["last_pts"] = pts
            track["end"] = pts + number(f.get("duration_time"))
            if duration and track["decoded"] % 100 == 0:
                progress(min(99, int(100 * max(0, pts - track["first_pts"]) / duration)))

        probe(path, ["-show_frames", "-show_entries",
                     "frame=stream_index,best_effort_timestamp_time,duration_time:frame_side_data=",
                     "-of", "compact"], frame, warnings, check)
        for index, track in tracks.items():
            count, expected = track["decoded"], int(number(track.get("nb_frames")))
            if not count or (track["codec_type"] == "video" and expected and count != expected):
                issues.append(f"轨道 {index} 解码 {count} 帧，标记 {expected or '未知'} 帧")
            if track.get("missing_pts"):
                issues.append(f"轨道 {index} 缺失 {track['missing_pts']} 个时间戳")
            length = number(track.get("duration"))
            if length and count and abs(track.get("end", 0)-track.get("first_pts", 0)-length) > .5:
                issues.append(f"轨道 {index} 解码时长与标记相差超过 0.5 秒")
        if warnings or issues:
            progress("定位异常数据包")
            data["zero_packets"] = zero_packets(path, warnings, check)
    data["issues"] = issues + warnings
    data["state"] = "review" if data["issues"] else "ok"
    return data


class HealthQueue:
    def __init__(self, catalog):
        self.catalog = catalog
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.message = ""
        self.current = ""
        self.progress = 0
        with catalog.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS health_queue(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL, device TEXT NOT NULL, night INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS health_reports(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    signature TEXT, mode TEXT, state TEXT, finished TEXT, detail TEXT);
            """)

    def status(self):
        # Keep polling if the worker commits its last report during this read.
        running = bool(self.worker and self.worker.is_alive())
        with self.catalog.connect() as db:
            pending, night = db.execute("SELECT count(*),max(night) FROM health_queue").fetchone()
            items = [dict(row) for row in db.execute("""
                SELECT f.name,f.id,h.mode,h.state,h.finished FROM health_reports h JOIN files f
                ON f.id=h.file ORDER BY h.finished DESC, f.id DESC""")]
        today = datetime.now().date().isoformat()
        return dict(running=running, message=self.message,
                    current=self.current, progress=self.progress, pending=pending, night=bool(night),
                    items=items, today=Counter(r["state"] for r in items if r["finished"].startswith(today)))

    def command(self, action, data):
        if action == "status":
            return self.status()
        if action == "detail":
            with self.catalog.connect() as db:
                row = db.execute("SELECT detail FROM health_reports WHERE file=?", (int(data["file"]),)).fetchone()
                if not row:
                    raise ValueError("没有这份体检记录。")
                return json.loads(row[0])
        with self.lock:
            if action == "pause":
                self.stop.set()
                return self.status()
            if self.worker and self.worker.is_alive():
                raise ValueError("请先暂停正在执行的体检。")
            if action == "start":
                self.enqueue(data)
            elif action == "clear":
                with self.catalog.connect() as db:
                    db.execute("DELETE FROM health_queue")
                self.message = "已取消待检查任务，已保存的报告仍可查阅。"
                return self.status()
            elif action == "resume":
                if "night" in data:
                    with self.catalog.connect() as db:
                        db.execute("UPDATE health_queue SET night=?", (bool(data["night"]),))
            else:
                raise ValueError("未知体检操作。")
            self.stop.clear()
            self.message = "准备体检"
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()
            return self.status()

    def enqueue(self, data):
        mode = data.get("mode")
        if mode not in ("quick", "deep") or ("root" in data) == ("file" in data):
            raise ValueError("请选择一个目录或文件及体检方式。")
        with self.catalog.connect() as db:
            if db.execute("SELECT 1 FROM health_queue").fetchone():
                raise ValueError("请先继续或取消上次待检查的任务。")
            if "root" in data:
                rid = int(data["root"])
                self.catalog.rescan(rid)
                rows = db.execute("SELECT id FROM files WHERE root_id=?", (rid,)).fetchall()
            else:
                rows = [(int(data["file"]),)]
            if not rows:
                raise ValueError("目录中没有可检查的视频。")
            root = db.execute("SELECT r.path FROM roots r JOIN files f ON r.id=f.root_id WHERE f.id=?",
                              (rows[0][0],)).fetchone()
            device = volume(Path(root[0])) if root else None
            if device is None:
                raise ValueError("请检查磁盘连接或重新扫描。")
            if "file" in data and data.get("force"):
                db.execute("UPDATE health_reports SET signature=NULL WHERE file=?", (rows[0][0],))
            db.executemany("INSERT INTO health_queue VALUES(?,?,?,?)",
                           ((r[0], mode, str(device), bool(data.get("night"))) for r in rows))

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(4)

    def run(self):
        failures = reused = 0
        last_error = None
        try:
            while not self.stop.is_set():
                with self.catalog.connect() as db:
                    task = db.execute("""SELECT q.*,f.path,r.path AS root,h.signature,h.mode AS checked,h.state
                        FROM health_queue q JOIN files f ON q.file=f.id JOIN roots r ON r.id=f.root_id
                        LEFT JOIN health_reports h ON h.file=f.id ORDER BY q.file LIMIT 1""").fetchone()
                if not task:
                    self.message = f"体检结束，复用 {reused} 份已有报告。"
                    return
                if task["night"] and not in_window():
                    self.message = "等待夜间时段 00:00–07:00"
                    self.stop.wait(15)
                    continue
                check_root = Path(task["root"])

                def check():
                    if self.stop.is_set():
                        raise Pause("已暂停，继续时从当前文件开头检查。")
                    if str(volume(check_root)) != task["device"]:
                        raise Pause("磁盘断开或卷标识改变，请接回原磁盘再继续。")
                    if shutil.disk_usage(self.catalog.db_path.parent).free < 256 * 1024**2:
                        raise Pause("报告盘可用空间不足 256 MB，已暂停。")

                check()
                self.current = Path(task["path"]).name
                self.message, self.progress = "正在体检", 0
                result, signature = None, ""
                try:
                    path = Path(self.catalog.file_path(task["file"]))
                    stat = path.stat()
                    signature = f"{task['device']}/{stat.st_size}/{stat.st_mtime_ns}"
                    if (signature == task["signature"] and task["state"] != "failed"
                            and (task["mode"] == "quick" or task["checked"] == "deep")):
                        reused += 1
                    elif path.suffix.lower() == ".iso":
                        result = dict(state="review", issues=["暂不支持 ISO 光盘映像"])
                    else:
                        result = inspect_video(path, task["mode"], lambda n: setattr(self, "progress", n), check)
                        if path.stat().st_mtime_ns != stat.st_mtime_ns or path.stat().st_size != stat.st_size:
                            raise RuntimeError("检查期间文件发生变化，请重试")
                except Pause:
                    raise
                except Exception as error:
                    result = dict(state="failed", issues=[str(error)[:1200]])
                check()
                with self.catalog.connect() as db:
                    if result:
                        result["path"] = task["path"]
                        db.execute("""INSERT OR REPLACE INTO health_reports
                            SELECT id,?,?,?,?,? FROM files WHERE id=?""",
                            (signature, task["mode"], result["state"], datetime.now().isoformat(timespec="seconds"),
                             json.dumps(result, ensure_ascii=False), task["file"]))
                    db.execute("DELETE FROM health_queue WHERE file=?", (task["file"],))
                self.current = ""
                if result and result["state"] == "failed":
                    key = result["issues"][0].split(" · ")[0]
                    failures = failures + 1 if last_error == key else 1
                    last_error = key
                    if failures >= 3:
                        raise Pause("连续三次同类失败，请查看报告后继续。")
                else:
                    failures = 0
            self.message = "已暂停"
        except Pause as reason:
            self.message = str(reason)
        except Exception as error:
            self.message = f"队列已暂停，{error}"
        finally:
            self.current = ""
