"""Read only MP4 movie and track headers. Never decode or copy media payloads."""

from base64 import b64encode
from pathlib import Path
import struct

IMAGES = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}


def boxes(source, pos, end):
    while pos + 8 <= end:
        source.seek(pos)
        size, tag = struct.unpack(">I4s", source.read(8))
        if size == 1:
            size, = struct.unpack(">Q", source.read(8))
        elif not size:
            size = end - pos
        if pos + size > end or pos + size < source.tell():
            return
        yield tag, source.tell(), pos + size
        pos += size


def movie_header(path, size):
    duration = width = height = None
    if path.suffix.lower() in {".mp4", ".m4v", ".mov"}:
        try:
            with path.open("rb", buffering=0) as source:
                for tag, start, end in boxes(source, 0, size):
                    if tag != b"moov":
                        continue
                    for part, first, last in boxes(source, start, end):
                        if part == b"mvhd" and last - first >= 20:
                            v1 = source.read(1) == b"\x01"
                            source.seek(first + (20 if v1 else 12))
                            scale, ticks = struct.unpack(">IQ" if v1 else ">II", source.read(12 if v1 else 8))
                            if scale and 0 < ticks < (2**64-1 if v1 else 2**32-1):
                                duration = ticks / scale
                        if part == b"trak":
                            for kind, a, b in boxes(source, first, last):
                                if kind != b"tkhd":
                                    continue
                                offset = 88 if source.read(1) == b"\x01" else 76
                                if b - a >= offset + 8:
                                    source.seek(a + offset)
                                    w, h = struct.unpack(">II", source.read(8))
                                    if w and h and h >> 16 > (height or 0):
                                        width, height = w >> 16, h >> 16
                                break
                    break
        except (OSError, struct.error):
            pass
    return duration, width, height


def index_media(db, rows):
    for file_id, path in rows:
        try:
            stat = path.stat()
        except OSError:
            continue
        cached = db.execute("SELECT size,modified FROM media WHERE file=?", (file_id,)).fetchone()
        if not cached or tuple(cached) != (stat.st_size, stat.st_mtime_ns):
            values = movie_header(path, stat.st_size)
            db.execute("""INSERT INTO media(file,size,modified,duration,width,height) VALUES(?,?,?,?,?,?)
                          ON CONFLICT(file) DO UPDATE SET size=excluded.size,modified=excluded.modified,
                          duration=excluded.duration,width=excluded.width,height=excluded.height""",
                       (file_id, stat.st_size, stat.st_mtime_ns, *values))
        cover = next((ext for ext in IMAGES if path.with_suffix(ext).is_file()), None)
        db.execute("UPDATE media SET cover=? WHERE file=? AND cover IS NOT ?", (cover, file_id, cover))


def read_cover(video, extension):
    if extension not in IMAGES:
        raise ValueError("未找到本地封面。")
    path = Path(video).with_suffix(extension)
    if not path.is_file() or path.resolve() != path or path.stat().st_size > 8 * 1024**2:
        raise ValueError("封面不可用或超过 8 MB。")
    data = path.read_bytes()
    if not (data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")) or
            data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        raise ValueError("图片格式无效。")
    return f"data:image/{IMAGES[extension]};base64," + b64encode(data).decode()
