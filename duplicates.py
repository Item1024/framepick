"""Read-only video comparison using a local Video Duplicate Finder cache."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "video-dedup" / "tools"
PROGRESS = re.compile(r"^\[\s*(\d{1,3})%\]\s*(\d+)/(\d+)")
STAGES = {
    "probing metadata": "读取视频信息",
    "sampling frames": "建立画面指纹",
    "computing AI embeddings": "计算画面特征",
    "comparing duplicates": "比对视频",
    "comparing partial clips": "比对音频片段",
    "AI partial: sampling keyframes": "提取片段关键帧",
    "AI partial: matching clips": "比对画面片段",
}


def progress_label(line, default):
    match = PROGRESS.match(line)
    if not match:
        return default
    detail = line.rsplit("  (", 1)[-1]
    stage = next((label for source, label in STAGES.items() if detail.startswith(source)), default)
    return f"{stage} · {match[2]}/{match[3]}"


def other_scan_stage(folder):
    if os.name != "nt":
        return ""
    import msvcrt

    try:
        with (folder / "scan.lock").open("r+b") as lockfile:
            try:
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
                return ""
            except OSError:
                pass
    except FileNotFoundError:
        return ""

    default = "正在后台深扫"
    try:
        with (folder / "scan.log").open("rb") as log:
            end = log.seek(0, os.SEEK_END)
            log.seek(max(0, end - 8192))
            for line in reversed(log.read().decode("utf-8", errors="replace").splitlines()):
                if PROGRESS.match(line):
                    return progress_label(line, default)
    except OSError:
        pass
    return default


def run_engine(folder, roots, progress):
    bundled = TOOLS / "vdf" / "vdf-cli.exe"
    executable = str(bundled) if bundled.is_file() else shutil.which("vdf-cli")
    if not executable:
        raise ValueError("找不到 Video Duplicate Finder，请按 README 配置 vdf-cli。")
    ffmpeg = TOOLS / "ffmpeg-9.1-essentials_build" / "bin"
    cache = folder / "cache"
    scratch = folder / "temp"
    cache.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(exist_ok=True)
    settings = folder / "settings.json"
    settings.write_text(json.dumps({"ThumbnailCount": 9, "IncludeImages": False, "IgnoreReparsePoints": True,
                                    "AlwaysRetryFailedSampling": True}), encoding="utf-8")
    output = folder / "vdf-results.json"
    output.unlink(missing_ok=True)
    command = [executable, "scan-and-compare", "--db", str(cache), "--settings", str(settings),
               "--percent", "94", "--parallelism", "4", "--matching-parallelism", "4",
               "--combined-matching", "--partial-clip-detection", "--ai-matching", "--ai-partial",
               "--format", "json", "--output", str(output)]
    for root in roots:
        command.extend(("--include", root["path"]))
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch))
    if (ffmpeg / "ffmpeg.exe").is_file():
        env["PATH"] = str(ffmpeg) + os.pathsep + env.get("PATH", "")
    if not all(shutil.which(tool, path=env.get("PATH")) or
               (Path(executable).parent / (tool + ".exe")).is_file()
               for tool in ("ffmpeg", "ffprobe")):
        raise ValueError("找不到 FFmpeg 或 FFprobe，请按 README 配置。")

    native_logs = [Path(executable).parent / "log.txt"]
    if os.environ.get("LOCALAPPDATA"):
        native_logs.append(Path(os.environ["LOCALAPPDATA"]) / "VDF" / "log.txt")
    log_ends = {}
    for native_log in native_logs:
        try:
            log_ends[native_log] = native_log.stat().st_size
        except OSError:
            log_ends[native_log] = 0

    stage = "读取目录并建立视频指纹"
    warnings = []
    with (folder / "scan.log").open("w", encoding="utf-8", buffering=1) as log:
        with subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="oem" if os.name == "nt" else "utf-8",
                              errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            for line in process.stdout:
                log.write(line)
                line = line.strip()
                if "Downloading AI" in line:
                    progress("下载本地比对模型")
                elif "File enumeration complete" in line:
                    progress(stage)
                elif "Hashing complete" in line:
                    stage = "比对画面和音频指纹"
                    progress(stage)
                elif PROGRESS.match(line):
                    progress(progress_label(line, stage))
                if "Warning:" in line:
                    warnings.append(line)
            if process.wait() != 0:
                raise RuntimeError("深扫工具运行失败，请查看 data/duplicates/scan.log 后重试。")
        for native_log, start in log_ends.items():
            try:
                with native_log.open("rb") as source:
                    source.seek(start)
                    for line in source:
                        if b"=> [WARNING]" in line or b"=> [ERROR]" in line:
                            message = line.decode("utf-8", errors="replace").strip()
                            warnings.append(message)
                            log.write(message + "\n")
            except OSError:
                continue
    return json.loads(output.read_text(encoding="utf-8-sig")), warnings


def result_groups(groups, files):
    result = []
    for group in groups:
        items = []
        for match in group["Items"]:
            if match.get("IsImage") or Path(match["Path"]) not in files:
                continue
            file = files[Path(match["Path"])]
            items.append(dict(file, duration=match.get("Duration"), size=match.get("SizeLong"),
                              frame=match.get("FrameSize"), audio=match.get("AudioFormat"),
                              similarity=match.get("Similarity"), flags=match.get("Flags", ""),
                              offset=match.get("PartialClipOffset")))
        if len(items) >= 2:
            result.append(items)
    return result


class DuplicateScan:
    def __init__(self, catalog, folder):
        self.catalog = catalog
        self.folder = folder.resolve()
        self.report_path = self.folder / "report.json"
        self.lock = threading.Lock()
        self.running = False
        self.stage = ""
        self.error = None

    def status(self):
        with self.lock:
            other = "" if self.running else other_scan_stage(self.folder)
            try:
                report = json.loads(self.report_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                report = None
            return {"running": self.running or bool(other), "stage": other or self.stage,
                    "error": None if other else self.error, "report": report}

    def start(self):
        with self.lock:
            if not self.running and not other_scan_stage(self.folder):
                roots = self.catalog.roots()
                online = [root for root in roots if root["online"]]
                if not online:
                    raise ValueError("请先添加作品目录并连接硬盘。")
                self.running, self.error, self.stage = True, None, "正在更新作品目录"
                threading.Thread(target=self.scan, args=(online, len(roots) - len(online)),
                                 daemon=True).start()
        return self.status()

    def progress(self, stage):
        with self.lock:
            self.stage = stage

    def scan(self, roots, offline):
        error = None
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            # Other app instances sharing this data directory must not write the same VDF cache.
            with (self.folder / "scan.lock").open("a+b") as lockfile:
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        raise RuntimeError("另一个映目实例正在扫描这个作品库。") from exc
                self.scan_locked(roots, offline)
        except (ValueError, RuntimeError) as exc:
            error = str(exc)
        except (OSError, sqlite3.Error, KeyError, TypeError):
            error = "深扫未能保存结果，请检查磁盘连接和扫描日志。"
        finally:
            with self.lock:
                self.running, self.error, self.stage = False, error, ""

    def scan_locked(self, roots, offline):
        root_ids = {root["id"] for root in roots}
        for root in roots:
            self.catalog.rescan(root["id"])
        files = self.catalog.duplicate_files(root_ids)
        unsupported = sum(path.suffix.lower() == ".iso" for path in files)
        groups, warnings = run_engine(self.folder, roots, self.progress) if len(files) > unsupported else ([], [])
        connected = {root["id"] for root in self.catalog.roots() if root["online"]}
        if not root_ids <= connected:
            raise RuntimeError("扫描期间有磁盘断开或目录被移出，已保留上一次结果。")
        current_files = self.catalog.duplicate_files(root_ids)
        report = {"finished": datetime.now().astimezone().isoformat(timespec="seconds"),
                  "count": len(files), "offline": offline, "warnings": warnings, "unsupported": unsupported,
                  "groups": result_groups(groups, current_files)}
        pending = self.report_path.with_suffix(".next")
        pending.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        with self.lock:
            pending.replace(self.report_path)
