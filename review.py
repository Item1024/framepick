"""Open an existing, report-backed pair in a single local mpv timeline."""

import json
from pathlib import Path
import shutil
import subprocess


PROJECT = Path(__file__).resolve().parent
FOLDER = PROJECT.parent / "video-processing" / "整片压缩"


def mpv_executable():
    player = shutil.which("mpv.exe") or next(Path("D:/").glob("TransubPlayer-*/mpv/mpv.exe"), None)
    if not player:
        raise ValueError("找不到 mpv，请检查播放器路径。")
    return str(player)


def play_external(path):
    subprocess.Popen([mpv_executable(), "--no-config", "--load-scripts=no", "--no-ytdl",
                      "--hwdec=auto", "--sub-auto=exact", "--", path],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def pairs(catalog):
    selection = FOLDER.parent / "1080p 对照" / "选片.json"
    if not selection.is_file():
        return
    source = Path(json.loads(selection.read_text("utf-8-sig"))["source"])
    with catalog.connect() as db:
        row = db.execute("SELECT id FROM files WHERE path=?", (str(source),)).fetchone()
    if not row:
        return
    for report in FOLDER.glob("* 检验.json"):
        data = json.loads(report.read_text("utf-8-sig"))
        output = (FOLDER / data["file"]).resolve()
        if (not data.get("full_decode_success") or output.parent != FOLDER.resolve()
                or output.suffix.lower() != ".mp4" or not output.is_file()
                or (FOLDER / data["source_record"]).resolve() != selection.resolve()):
            continue
        info = {key: data.get(key) for key in ("source_bytes", "output_bytes", "savings_pct",
                                               "video_gap_seconds", "silence_seconds")}
        yield dict(info, id=report.stem, name=output.name), row[0], output


def review(catalog, route, data):
    if route == "review/list":
        return {"pairs": [info for info, _, _ in pairs(catalog)]}
    for info, file_id, output in pairs(catalog):
        if data["id"] != info["id"]:
            continue
        source = Path(catalog.file_path(file_id))
        if source.stat().st_size != info["source_bytes"] or output.stat().st_size != info["output_bytes"]:
            raise ValueError("文件大小与检验记录不符，请核对原片和副本。")
        start = float(data.get("start", 0))
        if not 0 <= start < 86400:
            raise ValueError("播放时间无效。")
        args = [mpv_executable(), "--no-config", "--load-scripts=no", "--resume-playback=no",
                "--no-ytdl", "--sub-auto=no", "--audio-file-auto=no", "--hwdec=no",
                "--title=帧选   |   左侧原片    ·    右侧压缩副本", "--aid=2",
                "--input-conf=" + str(PROJECT / "review.conf"), "--external-file=" + str(output),
                "--lavfi-complex=[vid1][vid2]hstack[vo]", f"--start={start}", "--", str(source)]
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"ok": True}
    raise ValueError("未找到可对比的检验记录。")
