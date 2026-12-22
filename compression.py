"""Four-way NVENC conversion with optional replacement after full verification."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

from catalog import inside
from duplicates import TOOLS
from health import Pause, in_window, probe, volume


class Skip(Exception):
    pass


class RetryTiming(Exception):
    pass


MIN_BATCH_BYTES = 50_000_000
MIN_SAVED_BYTES = 10_000_000
SLOTS = 4
ENCODE = ["-c:v", "hevc_nvenc", "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "33", "-b:v", "0",
          "-fps_mode", "passthrough", "-enc_time_base:v", "demux", "-tag:v", "hvc1", "-c:a", "copy",
          "-movflags", "+faststart"]


def metadata(path, check):
    lines = []
    probe(path, ["-show_streams", "-show_format", "-show_chapters", "-of", "json"],
          lines.append, [], check)
    return json.loads("".join(lines))


def ffmpeg(source, dest, duration, progress, check, start=None, *, compat=None, repair=False):
    bundled = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
    exe = str(bundled) if bundled.is_file() else shutil.which("ffmpeg")
    if not exe:
        raise Pause("找不到 FFmpeg，请检查工具目录。")
    args = [exe, "-nostdin", "-n", "-v", "error", "-xerror", "-err_detect", "explode",
            "-nostats", "-progress", "pipe:1", "-protocol_whitelist", "file", "-f", "mov"]
    preroll = min(start, 10) if start is not None and compat else 0
    if start is not None:
        args += ["-ss", str(start - preroll)]
    if dest and not compat:
        args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    else:
        args += ["-threads:v", "2"]
    args += ["-i", str(source), "-map", "0:v:0", "-map", "0:a"]
    if start is not None:
        args += ["-ss", str(preroll), "-t", str(duration), "-map_chapters", "-1"]
    filters = []
    if repair:
        # Keep the original cadence except where decoded timestamps stall or go backwards.
        filters.append("setpts='if(isnan(PREV_OUTPTS),PTS,max(PTS,PREV_OUTPTS+1))'")
    if compat:
        w, h = compat["width"], compat["height"]
        sar = compat.get("sample_aspect_ratio", "1:1").replace(":", "/")
        filters += [f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2",
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", f"setsar={sar}"]
        args += ["-filter_threads", "2"]
    if filters:
        args += ["-vf", ",".join(filters)]
    if dest:
        if repair:
            args += ["-bf", "0"]
        args += [*ENCODE, "-f", "mp4", str(dest)]
    else:
        # Avoid rounding variable-rate frames to the nominal fps during validation.
        args += ["-fps_mode", "passthrough", "-enc_time_base:v", "demux", "-f", "null", "-"]
    if start is None:
        # Hash the original compressed audio packets alongside the encode / strict decode.
        args += ["-map", "0:a", "-c:a", "copy", "-f", "hash", "-hash", "sha256", "pipe:1"]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    check()
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=errors, creationflags=flags)
        except OSError as error:
            raise Pause("无法启动 FFmpeg，请检查工具目录。") from error
        hashes = []
        last = time.monotonic()

        def read():
            nonlocal last
            for raw in proc.stdout:
                last = time.monotonic()
                if raw.startswith(b"out_time_us="):
                    value = raw.split(b"=")[1].strip()
                    if value.isdigit():
                        progress(min(100, int(value) / 10000 / duration))
                elif raw.startswith(b"SHA256="):
                    hashes.append(raw.strip())

        with proc:
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                while proc.poll() is None:
                    check()
                    if time.monotonic() - last > 180:
                        raise RuntimeError("FFmpeg 三分钟未报告进度")
                    try:
                        proc.wait(.5)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                reader.join()
        check()
        # Windows exposes FFmpeg's -EINVAL as 0xffffffea, not an NT crash.
        if proc.returncode & 0xf0000000 == 0xc0000000:
            raise Pause(f"FFmpeg 运行异常，系统代码 {proc.returncode}。")
        if proc.returncode or errors.tell():
            errors.seek(0)
            detail = errors.read(300).decode("utf-8", "replace").strip()
            if dest and not repair and "Non-monotonic DTS" in detail and "vost#0:0" in detail:
                raise RetryTiming(detail)
            raise RuntimeError(("转码失败" if dest else "严格解码失败") + " · " + detail)
        return hashes


def check_savings(original, encoded, full_size=None):
    saved = original - encoded
    stage = "整片" if full_size is None else "三段试压预计整片"
    if saved * 100 < original * 15:
        raise Skip(f"{stage}缩小不足 15%")
    # Scale the sample ratio to the source size without rounding at the threshold.
    estimated = saved if full_size is None else saved * full_size // original
    if estimated < MIN_SAVED_BYTES:
        raise Skip(f"{stage}节省不足 10 MB")


def sample_savings(source, folder, duration, progress, check, encode):
    original = encoded = 0
    for i, fraction in enumerate((.2, .5, .8)):
        start = int(duration * fraction) - 10
        sample = folder / f"sample-{i}.tmp"

        def packet(line):
            nonlocal original
            fields = line.strip().split(",")
            if len(fields) >= 2 and fields[1].isdigit() and start <= float(fields[0]) < start + 20:
                original += int(fields[1])

        probe(source, ["-read_intervals", f"{start}%{start+22}", "-show_entries",
                       "packet=pts_time,size", "-of", "csv=p=0"], packet, [], check)
        encode(sample, 20, lambda n: progress("试压", (100*i+n)/3), start)
        encoded += sample.stat().st_size
    if not original:
        raise RuntimeError("无法核对试压区间")
    check_savings(original, encoded, source.stat().st_size)


def verify_timing(source, partial, check, repair=False):
    def timestamps(path):
        times = ([], [])
        warnings = []

        def packet(line):
            fields = line.strip().split(",")
            if fields[0] in ("0", "1"):
                times[int(fields[0])].append(float(fields[1]))

        probe(path, ["-show_entries", "packet=stream_index,pts_time", "-of", "csv=p=0"],
              packet, warnings, check)
        if warnings or not all(times):
            raise RuntimeError("音视频时间戳读取异常")
        times[0].sort()  # B frames can have a different decode order.
        return times

    before, after = timestamps(source), timestamps(partial)
    for name, old, new in (("音频", before[1], after[1]), ("视频", before[0], after[0])):
        if len(old) != len(new):
            raise RuntimeError(f"{name}时间戳数量不一致，原片 {len(old)}，副本 {len(new)}")
        if repair and name == "视频" and any(x >= y for x, y in zip(new, new[1:])):
            raise RuntimeError("修复后视频时间戳仍有重复，已保留原片")
        if old != new:
            offsets = [round((y-x)*1_000_000) for x, y in zip(old, new)]
            delta = max(map(abs, offsets))
            kind = "整体偏移" if min(offsets) == max(offsets) else "偏差随时间变化"
            note = f"{name}时间戳最大偏差 {delta/1000:.3f} ms，{kind}"
            if not repair or name == "音频" or delta > 100_000:
                raise RuntimeError(note + "，已保留原片")
            return note
    return "逐包音视频时间戳一致"


def transcode(source, partial, sample, progress, check, repair=False):
    info = metadata(source, check)
    streams = info["streams"]
    if ([s["codec_type"] for s in streams] != ["video", "audio"]
            or streams[0]["codec_name"] != "h264" or streams[1]["codec_name"] != "aac"):
        raise Skip("仅处理单画面 H.264 和单音轨 AAC，其他轨道留待复核")
    video, audio = streams
    if (video.get("pix_fmt") != "yuv420p" or video["width"] % 2 or video["height"] % 2
            or any(s.get("rotation") for s in video.get("side_data_list", []))):
        raise Skip("像素格式、尺寸或旋转信息需复核")
    duration = float(info["format"]["duration"])
    if duration <= 0 or not video.get("nb_frames") or abs(float(video["duration"]) - float(audio["duration"])) > 1:
        raise Skip("帧数或音画时长需复核")
    if sample and duration < 300:
        raise Skip("批量压缩跳过时长不足 5 分钟的原片")
    compat = video if repair else None
    if not compat:
        progress("检查画面尺寸", 0)
        sizes = set()

        def frame(line):
            fields = line.strip().split(",")
            if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
                sizes.add((int(fields[0]), int(fields[1])))

        intervals = [f"{int(duration*f)}%+#5" for f in (.2, .5, .8)]
        intervals.append(f"{max(0, int(duration)-6)}%")
        probe(source, ["-select_streams", "v:0", "-read_intervals", ",".join(intervals),
                       "-show_entries", "frame=width,height", "-of", "csv=p=0"],
              frame, [], check)
        if sizes != {(video["width"], video["height"])}:
            compat = video

    def encode(dest, length, update, start=None):
        nonlocal compat
        try:
            return ffmpeg(source, dest, length, update, check, start, compat=compat, repair=repair)
        except RuntimeError as error:
            if compat or not any(msg in str(error) for msg in ("Hardware frames are smaller", "[h264 @")):
                raise
            compat = video
            progress("兼容重试", 0)
            check()
            dest.unlink(missing_ok=True)
            return ffmpeg(source, dest, length, update, check, start, compat=compat)

    if sample:
        sample_savings(source, partial.parent, duration, progress, check, encode)

    def update(n):
        progress("修复时间戳" if repair else "兼容压缩" if compat else "压缩", n)

    update(0)
    hashes = encode(partial, duration, update)
    progress("校验", 0)
    result = metadata(partial, check)
    v, a = result["streams"]
    if (v["codec_name"] != "hevc" or v.get("codec_tag_string") != "hvc1"
            or any(v.get(k) != video.get(k) for k in ("width", "height", "nb_frames", "pix_fmt"))
            or v.get("sample_aspect_ratio", "1:1") != video.get("sample_aspect_ratio", "1:1")
            or any(a.get(k) != audio.get(k) for k in ("codec_name", "sample_rate", "channels", "nb_frames"))
            or len(info["chapters"]) != len(result["chapters"])
            or abs(float(result["format"]["duration"]) - duration) > .1
            or any(abs(float(before[k]) - float(after[k])) > .05
                   for before, after in ((video, v), (audio, a)) for k in ("start_time", "duration"))):
        raise RuntimeError("副本的帧数、尺寸、音轨、章节或时间信息不符")
    # NVDEC can accept damaged frames that the strict software decoder rejects.
    original = ffmpeg(source, None, duration, lambda n: progress("校验原片", n), check, repair=repair)
    if original != hashes:
        raise RuntimeError("原片音频数据校验失败")
    verified = ffmpeg(partial, None, duration, lambda n: progress("校验成品", n), check)
    if len(hashes) != 1 or hashes != verified:
        raise RuntimeError("副本音频数据与原片不一致")
    progress("核对时间戳", 0)
    return verify_timing(source, partial, check, repair)


class CompressionQueue:
    def __init__(self, catalog):
        self.catalog = catalog
        self.folder = catalog.db_path.resolve().parent / "compressed"
        self.lock = threading.Lock()
        self.activity = threading.Lock()
        self.active = {}
        self.stop = threading.Event()
        self.pause_after = threading.Event()
        self.worker = None
        self.message = ""
        with catalog.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS compression_queue(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    device TEXT, size INTEGER, modified INTEGER, night INTEGER, sample INTEGER);
                CREATE TABLE IF NOT EXISTS compression_reports(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    state TEXT, reason TEXT, size INTEGER, output INTEGER, finished TEXT);
            """)
            for table, column in (("compression_queue", "replace_original"), ("compression_reports", "replaced")):
                if column not in {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")

    def status(self):
        running = bool(self.worker and self.worker.is_alive())
        with self.catalog.connect() as db:
            pending, night, replace = db.execute(
                "SELECT count(*),max(night),max(replace_original) FROM compression_queue").fetchone()
            total = db.execute("SELECT value FROM preferences WHERE name='compression_total'").fetchone()
            items = [dict(r) for r in db.execute("""SELECT f.id,f.name,c.* FROM compression_reports c
                JOIN files f ON f.id=c.file ORDER BY c.finished DESC,c.file DESC""")]
        saved = sum(r["size"] - r["output"] for r in items if r["state"] == "ok")
        with self.activity:
            active = [dict(job) for job in self.active.values()]
        return dict(running=running, pending=pending, night=bool(night), replace=bool(replace), message=self.message,
                    pause_after=running and self.pause_after.is_set(),
                    total=max(pending, total[0] if total and pending else 0),
                    active=active, current=active[0]["name"] if active else "",
                    progress=active[0]["progress"] if active else 0, folder=str(self.folder),
                    items=items, saved=saved, review_folder=str(self.folder / "review"))

    def copy_path(self, file):
        with self.catalog.connect() as db:
            row = db.execute("""SELECT f.root_id,f.path,r.path AS root,c.output,c.replaced,c.state
                FROM compression_reports c JOIN files f ON f.id=c.file JOIN roots r ON r.id=f.root_id
                WHERE c.state IN ('ok','review') AND c.file=?""", (file,)).fetchone()
        if row:
            path = Path(row["path"])
            if not row["replaced"]:
                folder = self.folder / "review" if row["state"] == "review" else self.folder
                path = folder / str(row["root_id"]) / path.relative_to(row["root"])
            if path.resolve() == path and path.is_file() and path.stat().st_size == row["output"]:
                return str(path)
        raise ValueError("没有可播放的已校验文件，文件可能已移走或更改。")

    def command(self, action, data):
        if action == "status":
            return self.status()
        with self.lock:
            if action in ("pause", "pause-after"):
                with self.activity:
                    if action == "pause-after" and self.active:
                        self.pause_after.set()
                    else:
                        if self.worker and self.worker.is_alive() and not self.stop.is_set():
                            self.message = "已暂停，继续时未完成的文件会从头压缩。"
                        self.stop.set()
                return self.status()
            if action == "terminate" and self.worker:
                self.stop.set()
                # Let the worker close its temporary files and finish any replacement transaction.
                self.worker.join()
            if self.worker and self.worker.is_alive():
                raise ValueError("请先暂停压缩。")
            if action in ("clear", "terminate"):
                with self.catalog.connect() as db:
                    db.execute("DELETE FROM compression_queue")
                self.message = "已清空压缩待办，已完成的操作不变。"
                return self.status()
            if action == "start":
                self.enqueue(data)
            elif action == "resume":
                with self.catalog.connect() as db:
                    if "night" in data:
                        db.execute("UPDATE compression_queue SET night=?", (bool(data["night"]),))
            else:
                raise ValueError("未知压缩操作。")
            self.stop.clear()
            self.pause_after.clear()
            self.failures = 0
            self.message = "准备压缩"
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()
            return self.status()

    def check_folder(self):
        if self.folder.resolve() != self.folder:
            raise ValueError("输出目录不能重定向。")
        for r in self.catalog.roots():
            root = Path(r["path"])
            if inside(root, self.folder) or inside(self.folder, root):
                raise ValueError("副本目录与片库重叠，请先移出重叠的片库目录。")

    def enqueue(self, data):
        if ("root" in data) == ("files" in data):
            raise ValueError("请选择一个目录或已收录的视频。")
        replace = data.get("replace", False)
        if type(replace) is not bool:
            raise ValueError("请选择有效的保存方式。")
        if not replace:
            self.check_folder()
        sample = "root" in data
        with self.catalog.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM compression_queue").fetchone():
                raise ValueError("请先继续或取消已有队列。")
            if sample:
                clause, args = "f.root_id=?", [int(data["root"])]
            else:
                args = data["files"]
                if not isinstance(args, list) or not args or any(type(i) is not int for i in args):
                    raise ValueError("请选择已收录的视频。")
                clause = "f.id IN (" + ",".join("?" for _ in args) + ")"
            rows = db.execute(f"""SELECT f.id,r.path,m.size,m.modified FROM files f
                    JOIN roots r ON r.id=f.root_id JOIN media m ON m.file=f.id WHERE {clause}""", args).fetchall()
            if not rows or (not sample and len(rows) != len(args)):
                raise ValueError("没有找到所选视频，请先重新扫描。")
            devices = {p: volume(Path(p)) for p in {r["path"] for r in rows}}
            if None in devices.values():
                raise ValueError("请先连接原磁盘。")
            db.execute("INSERT OR REPLACE INTO preferences VALUES('compression_total',?)", (len(rows),))
            db.executemany("INSERT INTO compression_queue VALUES(?,?,?,?,?,?,?)",
                           ((r["id"], str(devices[r["path"]]), r["size"], r["modified"],
                             bool(data.get("night")), sample, replace) for r in rows))

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(5)

    @staticmethod
    def record(db, task, state, reason, size):
        if not db.execute("DELETE FROM compression_queue WHERE file=?", (task["file"],)).rowcount:
            raise Pause("任务已移出片库。")
        if size is not None:
            db.execute("INSERT OR REPLACE INTO compression_reports VALUES(?,?,?,?,?,?,?)",
                       (task["file"], state, reason, task["size"], size, datetime.now().isoformat(timespec="seconds"),
                        state == "ok" and task["replace_original"]))

    def process(self, task, repair=False):
        root = Path(task["root"])
        replace = bool(task["replace_original"]) and not repair
        storage = root if replace else self.folder.parent

        def check():
            if self.stop.is_set():
                raise Pause("已暂停，继续时未完成的文件会从头压缩。")
            if str(volume(root)) != task["device"]:
                raise Pause("磁盘断开或卷标识改变，请接回原磁盘。")
            if shutil.disk_usage(storage).free < 1024**3:
                raise Pause("目标盘剩余不足 1 GB，已暂停。")

        def progress(stage, percent):
            with self.activity:
                self.active[task["file"]].update(stage=stage, progress=int(percent))

        def unchanged():
            stat = source.stat()
            if (stat.st_size, stat.st_mtime_ns) != (task["size"], task["modified"]) or not os.path.samestat(initial, stat):
                raise RuntimeError("原片有变化，请重新扫描后再试")

        check()
        source = Path(self.catalog.file_path(task["file"]))
        if source != Path(task["path"]) or not inside(source, root):
            raise Skip("源路径发生变化，请重新扫描")
        initial = source.stat()
        unchanged()
        if task["replaced"] and task["verified"] == task["size"]:
            return "ok", "", None
        if source.suffix.lower() != ".mp4":
            raise Skip("仅处理 MP4 文件")
        if task["health"] in ("review", "failed"):
            raise Skip("已有异常体检记录，需复核")
        dest = source
        # Sibling jobs may otherwise create a shared directory while Windows resolves it.
        with self.catalog.lock:
            if not replace:
                self.check_folder()
                folder = self.folder / "review" if repair else self.folder
                dest = folder / str(task["root_id"]) / source.relative_to(root)
                if dest.resolve() != dest:
                    raise Skip("目标已重定向，未写入")
                if dest.exists():
                    if (task["previous"] == ("review" if repair else "ok")
                            and dest.is_file() and dest.stat().st_size == task["verified"]):
                        return "ok", "", None  # Preserve the earlier successful report.
                    raise Skip("目标已存在，未覆盖")
            if task["sample"] and task["size"] < MIN_BATCH_BYTES:
                raise Skip("批量压缩跳过小于 50 MB 的原片")
            if not replace:
                dest.parent.mkdir(parents=True, exist_ok=True)
        with self.activity:
            self.active[task["file"]]["reserved"] = task["size"]
            reserved = sum(j.get("reserved", 0) for j in self.active.values())
            if shutil.disk_usage(storage).free < reserved + 1024**3:
                raise Pause("请预留并发原片的合计大小和 1 GB 可用空间。")
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".encoding-", ignore_cleanup_errors=True) as work:
            partial = Path(work) / "partial.tmp"
            published = False
            try:
                note = transcode(source, partial, task["sample"], progress, check, repair=repair)
                check()
                unchanged()
                output = partial.stat()
                size = output.st_size
                if not size or partial.resolve() != partial:
                    raise RuntimeError("临时文件异常")
                check_savings(task["size"], size)
                if replace:
                    with partial.open("r+b") as f:
                        os.fsync(f.fileno())
                with self.catalog.lock:
                    check()
                    if self.catalog.file_path(task["file"]) != str(source) or dest.resolve() != dest:
                        raise Pause("目录发生变化，请检查片库。")
                    if replace:
                        # Prepare the catalog changes first. A failed rename rolls them back.
                        with self.catalog.connect() as db:
                            self.record(db, task, "ok", "", size)
                            db.execute("UPDATE media SET size=?,modified=? WHERE file=?",
                                       (size, output.st_mtime_ns, task["file"]))
                            db.execute("DELETE FROM health_reports WHERE file=?", (task["file"],))
                            check()
                            unchanged()
                            os.replace(partial, source)
                            published = True
                        return "ok", "", size
                    self.check_folder()
                    # Windows rename fails if the destination appeared during the encode.
                    if os.name == "nt":
                        partial.rename(dest)
                    else:
                        os.link(partial, dest)
                if repair:
                    return "review", "已修复视频时间戳，仅另存副本，原片未替换。" + note, size
                return "ok", "", size
            except Exception as error:
                if published:
                    raise Pause("文件已替换，片库记录写入异常，请重新扫描后核对。") from error
                check()
                raise

    def run(self):
        try:
            with ThreadPoolExecutor(max_workers=SLOTS) as pool:
                workers = [pool.submit(self.consume) for _ in range(SLOTS)]
                for worker in workers:
                    worker.result()
            if not self.stop.is_set():
                with self.catalog.connect() as db:
                    pending = db.execute("SELECT 1 FROM compression_queue LIMIT 1").fetchone()
                self.message = "本批文件已处理，队列已暂停。" if pending else "队列已完成"
        except Exception as error:
            self.message = str(error)

    def claim(self):
        while True:
            with self.activity:
                if self.stop.is_set() or self.pause_after.is_set():
                    return
                # Keep claimed rows in SQLite so an interrupted batch can be resumed.
                with self.catalog.connect() as db:
                    rows = db.execute("""SELECT q.*,f.root_id,f.name,f.path,r.path AS root,h.state AS health,
                        c.output AS verified,c.replaced,c.state AS previous
                        FROM compression_queue q JOIN files f ON q.file=f.id JOIN roots r ON r.id=f.root_id
                        LEFT JOIN health_reports h ON h.file=q.file
                        LEFT JOIN compression_reports c ON c.file=q.file AND c.state IN ('ok','review')
                        ORDER BY q.file LIMIT ?""", (SLOTS,)).fetchall()
                task = next((row for row in rows if row["file"] not in self.active), None)
                if not task or (not task["sample"] and self.active):
                    return
                if not task["night"] or in_window():
                    self.message = "正在压缩"
                    self.active[task["file"]] = dict(id=task["file"], name=task["name"], stage="检查原片", progress=0)
                    return task
                if not self.active:
                    self.message = "等待夜间时段 00:00–07:00"
            self.stop.wait(1)

    def consume(self):
        while True:
            task = None
            try:
                task = self.claim()
                if not task:
                    return
                try:
                    try:
                        state, reason, size = self.process(task)
                    except RetryTiming:
                        state, reason, size = self.process(task, repair=True)
                except Pause:
                    raise
                except Skip as error:
                    state, reason, size = "skipped", str(error), 0
                except Exception as error:
                    state, reason, size = "failed", str(error)[:400], 0
                if not (task["replace_original"] and state == "ok" and size is not None):
                    with self.catalog.connect() as db:
                        self.record(db, task, state, reason, size)
                with self.activity:
                    self.failures = self.failures + 1 if state == "failed" else 0
                    if self.failures >= 10:
                        self.message = "连续 10 部失败，请检查记录。"
                        self.stop.set()
            except Exception as error:
                with self.activity:
                    if not self.stop.is_set() or "文件已替换" in str(error):
                        self.message = str(error)
                    self.stop.set()
                return
            finally:
                if task:
                    with self.activity:
                        del self.active[task["file"]]
