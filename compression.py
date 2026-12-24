"""Four-way NVENC conversion with optional replacement after full verification."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

from catalog import inside
from duplicates import TOOLS
from health import Pause, fields, in_window, probe, volume


class Skip(Exception):
    pass


class RetryTiming(RuntimeError):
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


def decode_issue(detail):
    if "h264 @" in detail:
        return "H.264 视频"
    if "aac @" in detail:
        return "AAC 音频"
    return ""


def recovery_group(reason):
    if reason.startswith("专项处理失败"):
        return "manual"
    if "aac @" in reason:
        return "aac"
    if "h264 @" in reason:
        return "h264"
    if reason.startswith("副本校验不符"):
        detail = reason.partition(" · ")[2]
        frames = re.fullmatch(r"视频帧数 (\d+) → (\d+)", detail)
        if frames and int(frames[1]) - int(frames[2]) == 1:
            return "tail"
        duration = re.fullmatch(r"视频时长 (\d+\.\d+) → (\d+\.\d+)", detail)
        if duration and 0 < float(duration[1]) - float(duration[2]) <= .1:
            return "end"
    if reason.startswith("成品时间戳读取异常") and "edit list:" in reason and "Missing key frame" in reason:
        return "edit"
    offset = re.match(r"视频时间戳最大偏差 (\d+\.\d+) ms", reason)
    if (offset and float(offset[1]) <= 500) or ("vost#0:0" in reason and "Non-monotonic DTS" in reason):
        return "join"
    return "manual"


def damage_note(logs, *, pilot=False):
    limit = 16 if pilot else 3
    span = .5 if pilot else 5
    regions = []
    for t, message in logs:
        if "h264 @" not in message or not any(s in message.lower() for s in (
                "corrupt decoded frame", "error while decoding mb", "unavailable for requested intra",
                "reference picture missing", "missing reference picture", "mmco:", "cabac",
                "concealing ", "decode_slice_header error", "out of range intra")):
            raise RuntimeError("存在容错范围外的错误 · " + message[:200])
        if not regions or t - regions[-1][1] > 2:
            regions.append([t, t])
        else:
            regions[-1][1] = t
    if len(logs) > 100:
        raise RuntimeError("视频解码告警超过 100 条，请人工复核")
    if len(regions) > limit:
        raise RuntimeError(f"视频告警共 {len(regions)} 处，超过 {limit} 处，请人工复核")
    for a, b in regions:
        if b-a > span:
            raise RuntimeError(f"视频 {a:.2f} 秒处告警跨度 {b-a:.2f} 秒，超过 {span} 秒")
    if not regions:
        return "本次整片解码未报告坏帧。"

    def stamp(t):
        minutes, ms = divmod(round(t*1000), 60000)
        return f"{minutes//60:02}:{minutes%60:02}:{ms/1000:06.3f}"

    times = "、".join(stamp(a) + ("–" + stamp(b) if b > a else "") for a, b in regions)
    return f"H.264 容错解码，{len(regions)} 处告警，约 {times} 附近可能花屏，请检查前后画面。"


class DamageScan:
    """Associate decoder warnings with the next displayed frame before timestamp repair."""
    def __init__(self, expected, pilot=False):
        self.expected = expected
        self.pilot = pilot
        self.frames = 0
        self.last = None
        self.problem = ""
        self.pending = []
        self.logs = []

    def read(self, raw):
        if b"Parsed_showinfo_" in raw and b"pts_time:" in raw:
            try:
                t = float(raw.split(b"pts_time:", 1)[1].split()[0])
            except (ValueError, IndexError):
                t = math.nan
            if not math.isfinite(t):
                self.problem = "容错解码画面时间无效"
                return
            if self.pilot and self.last is not None and t <= self.last:
                self.problem = f"原片在 {t:.3f} 秒处显示时间重复或倒退，需单独核对时间轴"
            self.frames += 1
            self.last = t
            if self.pending:
                self.logs.extend((t, line) for line in self.pending)
                self.pending.clear()
        elif re.search(rb"\[(warning|error|fatal|panic)\]", raw) or (b"h264 @" in raw and b"concealing " in raw):
            if len(self.logs) + len(self.pending) <= 100:
                self.pending.append(raw.decode("utf-8", "replace").strip()[:300])

    def finish(self):
        if self.problem:
            raise RuntimeError(self.problem)
        if not self.frames or self.frames != self.expected:
            raise RuntimeError(f"容错解码帧数不符，原片 {self.expected}，实际 {self.frames}")
        self.logs.extend((self.last, line) for line in self.pending)
        self.pending.clear()
        return damage_note(sorted(self.logs), pilot=self.pilot)

    def combined_note(self, encoded):
        # Both passes already checked every message. FFmpeg addresses vary between processes.
        positions = dict(self.logs + encoded.logs)
        return damage_note(sorted(positions.items()), pilot=self.pilot)


def ffmpeg(source, dest, duration, progress, check, start=None, *, compat=None, repair=False, sequential=False,
           damage=None, packet_filter=None):
    bundled = TOOLS / "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe"
    exe = str(bundled) if bundled.is_file() else shutil.which("ffmpeg")
    if not exe:
        raise Pause("找不到 FFmpeg，请检查工具目录。")
    detection = (["-hide_banner", "-v", "repeat+level+info", "-err_detect:a", "explode"] if damage is not None
                 else ["-v", "error", "-xerror", "-err_detect", "explode"])
    args = [exe, "-nostdin", "-n", *detection,
            "-nostats", "-progress", "pipe:1", "-protocol_whitelist", "file", "-f", "mov"]
    preroll = min(start, 10) if start is not None and compat else 0
    if sequential:
        preroll = start
    elif start is not None:
        args += ["-ss", str(start - preroll)]
    if dest and not compat:
        args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    else:
        args += ["-threads:v", "1" if damage is not None else "2"]
    args += ["-i", str(source), "-map", "0:v:0", "-map", "0:a"]
    if start is not None:
        args += ["-ss", str(preroll), "-t", str(duration), "-map_chapters", "-1"]
    filters = []
    if damage is not None:
        filters.append("showinfo=checksum=0")
        args += ["-filter_threads", "1"]
    if repair:
        # Keep the original cadence except where decoded timestamps stall or go backwards.
        filters.append("setpts='if(isnan(PREV_OUTPTS),PTS,max(PTS,PREV_OUTPTS+1))'")
    if compat:
        w, h = compat["width"], compat["height"]
        sar = compat.get("sample_aspect_ratio", "1:1").replace(":", "/")
        # Keep the full 16-bit SAR range. The setsar default rounds 406:405 to 1:1.
        filters += [f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2",
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", f"setsar={sar}:max=65535"]
        if damage is None:
            args += ["-filter_threads", "2"]
    if filters:
        args += ["-vf", ",".join(filters)]
    if dest:
        if repair:
            args += ["-bf", "0"]
        if packet_filter:
            args += ["-force_key_frames:v", "expr:eq(n,0)", "-forced-idr", "1", "-bsf:v", packet_filter]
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
                                    stderr=errors if damage is None else subprocess.PIPE, creationflags=flags)
        except OSError as error:
            raise Pause("无法启动 FFmpeg，请检查工具目录。") from error
        hashes = []
        last = time.monotonic()
        position = None

        def read():
            nonlocal last, position
            for raw in proc.stdout:
                last = time.monotonic()
                if raw.startswith(b"out_time_us="):
                    value = raw.split(b"=")[1].strip()
                    if value.isdigit():
                        position = int(value) / 1_000_000
                        progress(min(100, position * 100 / duration))
                elif raw.startswith(b"SHA256="):
                    hashes.append(raw.strip())

        def read_frames():
            for raw in proc.stderr:
                damage.read(raw)

        with proc:
            readers = [threading.Thread(target=read, daemon=True)]
            if damage is not None:
                readers.append(threading.Thread(target=read_frames, daemon=True))
            for reader in readers:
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
                for reader in readers:
                    reader.join()
        check()
        # Windows exposes FFmpeg's -EINVAL as 0xffffffea, not an NT crash.
        if proc.returncode & 0xf0000000 == 0xc0000000:
            raise Pause(f"FFmpeg 运行异常，系统代码 {proc.returncode}。")
        if damage is not None:
            damage.finish()
        if proc.returncode or errors.tell():
            errors.seek(0)
            detail = errors.read(300).decode("utf-8", "replace").strip()
            if dest and not repair and "Non-monotonic DTS" in detail and "vost#0:0" in detail:
                raise RetryTiming(detail)
            stage = "整片转码" if dest else "严格解码"
            if start is not None:
                stage = f"试压 {start}–{start+duration} 秒"
            track = decode_issue(detail)
            if track:
                stage += f" · {track}解码"
            where = f"，已处理约 {position:.1f} 秒" if position is not None else ""
            raise RuntimeError(f"{stage}失败{where} · {detail}")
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


def visible_timeline(path, video, check, tail=False, update=None):
    packets, frames, discarded, warnings = [], [], [], []
    duration = 0
    count = int(video["nb_frames"])

    def read(line):
        nonlocal duration
        data = fields(line)
        if line.startswith("packet|"):
            if "D" in data["flags"]:
                discarded.append(len(packets) + len(discarded))
            else:
                packets.append(int(data["pts"]))
        elif line.startswith("frame|"):
            frames.append(int(data["pts"]))
            duration = data.get("duration")
            if update and len(frames) % 250 == 0:
                update(min(99, len(frames)*100/count))

    probe(path, ["-select_streams", "v:0", "-err_detect", "explode", "-show_entries",
                 "packet=pts,flags:frame=pts,duration", "-of", "compact"], read, warnings, check)
    if warnings:
        raise RuntimeError("可见帧读取异常 · " + warnings[0])
    if (len(discarded) != int(tail) or any(i < count-2 for i in discarded)
            or len(packets) + len(discarded) != count):
        raise RuntimeError("未能确认仅有预期的片尾丢弃包")
    if not frames or sorted(frames) != sorted(packets):
        raise RuntimeError("实际解码画面与可见视频包的数量或显示时间不一致")
    if not duration or duration == "N/A" or int(duration) <= 0:
        raise RuntimeError("无法核对最后一帧的显示时长")
    if update:
        update(100)
    return frames, int(duration)


def timeline_filter(video, frames, duration, recovery):
    # With B frames disabled the packet number survives filter resets on resolution changes.
    num, scale = map(int, video["time_base"].split("/"))
    if num != 1:
        raise RuntimeError("不支持该视频时间单位")
    anchors = set()
    for i in range(1, len(frames)):
        gap = frames[i] - frames[i-1]
        if gap < -scale/10:
            raise RuntimeError(f"原片画面在 {frames[i]/scale:.3f} 秒处倒退超过 100 毫秒")
        if gap > scale/10 or gap < 0:
            anchors.update(range(max(0, i-2), min(len(frames), i+2)))
    if len(anchors) > 64:
        raise RuntimeError("时间轴接缝过多，请人工核对")
    pts = "PTS"
    for i in sorted(anchors):
        pts = f"if(eq(N,{i}),{frames[i]},{pts})"
    if recovery == "end":
        remaining = int(video["start_pts"]) + int(video["duration_ts"]) - frames[-1]
        if remaining <= 0 or abs(remaining-duration) > scale/10:
            raise RuntimeError("末帧结束位置与视频轨终点偏差超过 100 毫秒或无效")
        duration = remaining
    return (f"setts=ts='if(eq(N,0),{frames[0]},max(PREV_OUTPTS+1,{pts}))'"
            f":duration='if(eq(N,{len(frames)-1}),{duration},DURATION)'")


def verify_timing(source, partial, check, repair=False, *, tail=False):
    def timestamps(path, label):
        times = ([], [])
        warnings = []

        def packet(line):
            fields = line.strip().split(",")
            if fields[0] in ("0", "1"):
                index = int(fields[0])
                if tail and path == source and index == 0 and len(fields) > 2 and "D" in fields[2]:
                    return
                try:
                    times[index].append(float(fields[1]))
                except (IndexError, ValueError) as error:
                    name = ("视频", "音频")[index]
                    raise RuntimeError(f"{label}{name}第 {len(times[index])+1} 包时间戳无效") from error

        entries = "packet=stream_index,pts_time" + (",flags" if tail else "")
        probe(path, ["-show_entries", entries, "-of", "csv=p=0"],
              packet, warnings, check)
        if warnings:
            raise RuntimeError(f"{label}时间戳读取异常 · {warnings[0]}")
        if not all(times):
            raise RuntimeError(f"{label}时间戳缺失，视频 {len(times[0])} 包，音频 {len(times[1])} 包")
        times[0].sort()  # B frames can have a different decode order.
        return times

    before, after = timestamps(source, "原片"), timestamps(partial, "成品")
    for name, old, new in (("音频", before[1], after[1]), ("视频", before[0], after[0])):
        if len(old) != len(new):
            raise RuntimeError(f"{name}时间戳数量不一致，原片 {len(old)}，副本 {len(new)}")
        if repair and name == "视频" and any(x >= y for x, y in zip(new, new[1:])):
            raise RuntimeError("修复后视频时间戳仍有重复，已保留原片")
        if old != new:
            offsets = [round((y-x)*1_000_000) for x, y in zip(old, new)]
            peak = max(range(len(offsets)), key=lambda i: abs(offsets[i]))
            delta = abs(offsets[peak])
            kind = "整体偏移" if min(offsets) == max(offsets) else "偏差随时间变化"
            note = f"{name}时间戳最大偏差 {delta/1000:.3f} ms，原片 {old[peak]:.3f} 秒处，{kind}"
            # Audio and packet counts have already matched. A retry can only produce a review copy.
            if name == "视频" and not repair:
                raise RetryTiming(note)
            if name == "音频" or delta > 100_000:
                raise RuntimeError(note + "，已保留原片")
            return note
    return "逐包音视频时间戳一致"


def verify_metadata(info, result):
    video, audio = info["streams"]
    v, a = result["streams"]
    differences = []

    def compare(label, expected, actual, tolerance=None):
        if tolerance is None:
            mismatch = expected != actual
        else:
            mismatch = abs(float(expected) - float(actual)) > tolerance
        if mismatch:
            differences.append(f"{label} {expected} → {actual}")

    compare("视频编码", "hevc", v["codec_name"])
    compare("视频标签", "hvc1", v.get("codec_tag_string"))
    compare("像素宽高比", video.get("sample_aspect_ratio", "1:1"), v.get("sample_aspect_ratio", "1:1"))
    for key, label in (("width", "宽度"), ("height", "高度"), ("nb_frames", "视频帧数"), ("pix_fmt", "像素格式")):
        compare(label, video.get(key), v.get(key))
    for key, label in (("codec_name", "音频编码"), ("sample_rate", "采样率"), ("channels", "声道数"), ("nb_frames", "音频帧数")):
        compare(label, audio.get(key), a.get(key))
    compare("章节数", len(info["chapters"]), len(result["chapters"]))
    compare("总时长", info["format"]["duration"], result["format"]["duration"], .1)
    for name, before, after in (("视频", video, v), ("音频", audio, a)):
        compare(name + "起始时间", before["start_time"], after["start_time"], .05)
        compare(name + "时长", before["duration"], after["duration"], .05)
    if differences:
        raise RuntimeError("副本校验不符（预期 → 实际，时间单位为秒） · " + "，".join(differences))


def transcode(source, partial, sample, progress, check, repair=False, precheck=False, recovery=""):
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

    def strict_decode(path, label):
        progress("校验" + label, 0)
        try:
            return ffmpeg(path, None, duration, lambda n: progress("校验" + label, n), check,
                          repair=repair and path == source)
        except RuntimeError as error:
            raise RuntimeError(f"{label}{error}") from error

    packet_filter = None
    note = ""
    original = None
    tolerant = recovery in ("h264", "pilot")
    if tolerant:
        progress("整片排查坏帧", 0)
        scan = DamageScan(int(video["nb_frames"]), pilot=recovery == "pilot")
        original = ffmpeg(source, None, duration, lambda n: progress("整片排查坏帧", n), check,
                          damage=scan, repair=True)
    elif recovery:
        progress("核对可见帧和接缝", 0)
        frames, last = visible_timeline(source, video, check, tail=recovery == "tail",
                                        update=lambda n: progress("核对可见帧和接缝", n))
        packet_filter = timeline_filter(video, frames, last, recovery)
        original = strict_decode(source, "原片")
        note = {"tail": "已核实片尾 1 个不显示的视频包。", "edit": "已重建起始关键帧并检查编辑列表。",
                "end": "已按视频轨终点核对末帧时长。", "join": "已检查画面接缝。"}[recovery]
    elif precheck:
        original = strict_decode(source, "原片")
    compat = video if repair or precheck else None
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
            # A clean full decode but a failed seek can indicate missing reference frames at the cut.
            h264 = "h264 @" in str(error)
            sequential = precheck and start is not None and h264
            if not sequential and (compat or not (h264 or "Hardware frames are smaller" in str(error))):
                raise
            compat = video
            progress("从头解码试压" if sequential else "兼容重试", 0)
            check()
            dest.unlink(missing_ok=True)
            return ffmpeg(source, dest, length, update, check, start, compat=compat, repair=repair,
                          sequential=sequential)

    if sample:
        sample_savings(source, partial.parent, duration, progress, check, encode)

    def update(n):
        stage = "修复时间戳" if repair else "兼容压缩" if compat else "压缩"
        progress("容错压缩" if tolerant else stage, n)

    update(0)
    if recovery:
        encoded = DamageScan(scan.expected, scan.pilot) if tolerant else None
        hashes = ffmpeg(source, partial, duration, update, check, compat=video, repair=True,
                        damage=encoded, packet_filter=packet_filter)
        if tolerant:
            note = scan.combined_note(encoded)
    else:
        hashes = encode(partial, duration, update)
    progress("校验", 0)
    result = metadata(partial, check)
    if recovery == "tail":
        info = dict(info, streams=[dict(video, nb_frames=str(len(frames))), audio])
    verify_metadata(info, result)
    # NVDEC can accept damaged frames that the strict software decoder rejects.
    if original is None:
        original = strict_decode(source, "原片")
    if original != hashes:
        raise RuntimeError("原片音频数据校验失败")
    verified = strict_decode(partial, "成品")
    if len(hashes) != 1 or hashes != verified:
        raise RuntimeError("副本音频数据与原片不一致")
    if packet_filter:
        progress("核对副本可见帧", 0)
        output = result["streams"][0]
        shown, final = visible_timeline(partial, output, check, update=lambda n: progress("核对副本可见帧", n))
        if output["time_base"] != video["time_base"] or len(shown) != len(frames):
            raise RuntimeError("副本可见帧数或时间单位不符")
        scale = int(video["time_base"].split("/")[1])
        if (any(abs(x-y) > scale/10 for x, y in zip(frames, shown))
                or abs((frames[-1]+last) - (shown[-1]+final)) > scale/10):
            raise RuntimeError("可见画面或末帧终点偏差超过 100 毫秒")
    progress("核对时间戳", 0)
    return note + verify_timing(source, partial, check, repair, tail=recovery == "tail")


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
            if "recovery" not in {r["name"] for r in db.execute("PRAGMA table_info(compression_queue)")}:
                db.execute("ALTER TABLE compression_queue ADD COLUMN recovery TEXT NOT NULL DEFAULT ''")

    def pilot_files(self):
        # The local diagnostic selection is tied to one file version and one failed attempt.
        try:
            data = json.loads((self.folder.parent / "h264-pilot.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def group(row, pilot):
        reason = row["reason"] or ""
        group = recovery_group(reason)
        prior_limit = (reason.startswith("专项处理失败 · 视频异常过多或范围过大")
                       and "h264 @" in reason and "aac @" not in reason)
        if (group == "h264" or prior_limit) and pilot.get(str(row["id"])) == [
                row["size"], row["modified"], row["finished"]]:
            return "pilot"
        return group

    def status(self):
        running = bool(self.worker and self.worker.is_alive())
        with self.catalog.connect() as db:
            pending, night, replace, recovery = db.execute(
                "SELECT count(*),max(night),max(replace_original),max(recovery) FROM compression_queue").fetchone()
            total = db.execute("SELECT value FROM preferences WHERE name='compression_total'").fetchone()
            new_counts = dict(db.execute("""SELECT f.root_id, count(*) FROM files f
                JOIN media m ON m.file=f.id LEFT JOIN compression_reports c ON c.file=f.id
                WHERE c.file IS NULL GROUP BY f.root_id"""))
            items = [dict(r) for r in db.execute("""SELECT f.id,f.name,f.root_id,c.*,m.modified,m.size AS indexed_size
                FROM compression_reports c JOIN files f ON f.id=c.file LEFT JOIN media m ON m.file=f.id
                ORDER BY c.finished DESC,c.file DESC""")]
        pilot = self.pilot_files()
        for item in items:
            if item["state"] == "failed":
                item["group"] = self.group(item, pilot) if item["size"] == item["indexed_size"] else "manual"
            del item["modified"], item["indexed_size"]
        saved = sum(r["size"] - r["output"] for r in items if r["state"] == "ok")
        with self.activity:
            active = [dict(job) for job in self.active.values()]
        return dict(running=running, pending=pending, night=bool(night), replace=bool(replace), message=self.message,
                    pause_after=running and self.pause_after.is_set(), recovery=bool(recovery),
                    total=max(pending, total[0] if total and pending else 0),
                    active=active, current=active[0]["name"] if active else "",
                    progress=active[0]["progress"] if active else 0, folder=str(self.folder),
                    items=items, new_counts=new_counts, saved=saved, review_folder=str(self.folder / "review"))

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
        recovery = data.get("recovery", "")
        new_only = data.get("new_only", sample and not recovery)
        if type(new_only) is not bool or (new_only and (not sample or recovery)):
            raise ValueError("请选择有效的压缩处理范围。")
        if recovery != "" and (not sample or replace or recovery not in ("container", "join", "h264", "top10", "pilot")):
            raise ValueError("专项处理仅支持按目录另存待复核副本。")
        with self.catalog.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM compression_queue").fetchone():
                raise ValueError("请先继续或取消已有队列。")
            if sample:
                clause, args = "f.root_id=?", [int(data["root"])]
                if new_only:
                    clause += " AND c.file IS NULL"
                elif recovery:
                    clause += " AND c.state='failed'"
            else:
                args = data["files"]
                if not isinstance(args, list) or not args or any(type(i) is not int for i in args):
                    raise ValueError("请选择已收录的视频。")
                clause = "f.id IN (" + ",".join("?" for _ in args) + ")"
            rows = db.execute(f"""SELECT f.id,r.path,m.size,m.modified,c.reason,c.finished,c.size AS failed_size FROM files f
                    JOIN roots r ON r.id=f.root_id JOIN media m ON m.file=f.id
                    LEFT JOIN compression_reports c ON c.file=f.id WHERE {clause}""", args).fetchall()
            if new_only and not rows:
                raise ValueError("该目录没有新增视频。添加文件后请先重新扫描。")
            groups = {}
            if recovery:
                allowed = {"container": ("tail", "edit", "end"), "join": ("join",),
                           "h264": ("h264",), "top10": ("h264",), "pilot": ("pilot",)}[recovery]
                pilot = self.pilot_files()
                groups = {r["id"]: self.group(r, pilot) for r in rows if r["failed_size"] == r["size"]}
                rows = [r for r in rows if groups.get(r["id"]) in allowed]
                if not rows:
                    raise ValueError("该目录没有符合条件的失败记录。")
                if recovery == "top10":
                    rows = sorted(rows, key=lambda r: (-r["size"], r["id"]))[:10]
            if not rows or (not sample and len(rows) != len(args)):
                raise ValueError("没有找到所选视频，请先重新扫描。")
            devices = {p: volume(Path(p)) for p in {r["path"] for r in rows}}
            if None in devices.values():
                raise ValueError("请先连接原磁盘。")
            db.execute("INSERT OR REPLACE INTO preferences VALUES('compression_total',?)", (len(rows),))
            db.executemany("INSERT INTO compression_queue VALUES(?,?,?,?,?,?,?,?)",
                           ((r["id"], str(devices[r["path"]]), r["size"], r["modified"],
                             bool(data.get("night")), sample, replace, groups.get(r["id"], "")) for r in rows))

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
        recovery = task["recovery"]
        repair = repair or bool(recovery)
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
                precheck = task["previous"] == "failed" and bool(decode_issue(task["reason"] or ""))
                if recovery:
                    note = transcode(source, partial, False, progress, check, repair=True, recovery=recovery)
                else:
                    note = transcode(source, partial, task["sample"], progress, check, repair=repair, precheck=precheck)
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
                if recovery:
                    return "review", "专项处理仅另存副本，原片未替换。" + note, size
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
                        c.output AS verified,c.replaced,c.state AS previous,c.reason
                        FROM compression_queue q JOIN files f ON q.file=f.id JOIN roots r ON r.id=f.root_id
                        LEFT JOIN health_reports h ON h.file=q.file
                        LEFT JOIN compression_reports c ON c.file=q.file
                        ORDER BY CASE WHEN q.recovery='h264' THEN q.size END DESC,q.file LIMIT ?""", (SLOTS,)).fetchall()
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
                        if task["recovery"]:
                            raise
                        state, reason, size = self.process(task, repair=True)
                except Pause:
                    raise
                except Skip as error:
                    state, reason, size = "skipped", str(error), 0
                except Exception as error:
                    reason = f"专项处理失败 · {error}。上次记录 · {task['reason']}" if task["recovery"] else str(error)
                    state, reason, size = "failed", reason[:400], 0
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
