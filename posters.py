"""Artwork is kept in the local catalog, separate from the original files."""

import base64
import json
import re
from urllib.parse import urlsplit
from urllib.request import Request

import providers
from media_info import read_cover

MAX_SIZE = 8 * 1024**2
HOSTS = {"cdn.theporndb.net", "thumb.theporndb.net", "images.theporndb.net", "image.tmdb.org"}


def image_url(image):
    if not image or len(image) > MAX_SIZE:
        raise ValueError("封面不能为空或超过 8 MB。")
    if image.startswith(b"\xff\xd8\xff"):
        mime = "jpeg"
    elif image.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "png"
    elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        mime = "webp"
    else:
        raise ValueError("只支持 JPEG、PNG 或 WebP 图片。")
    return "data:image/" + mime + ";base64," + base64.b64encode(image).decode("ascii")


def download(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in HOSTS or not parsed.path.startswith("/"):
        raise ValueError("该图片不在支持的资料源域名内，可手动选择本地图片。")
    try:
        # No credentials, arbitrary destinations or redirects on image requests.
        request = Request(url, headers={"Accept": "image/jpeg,image/png,image/webp"})
        with providers.OPENER.open(request, timeout=10) as response:
            return response.read(MAX_SIZE + 1)
    except OSError:
        raise RuntimeError("资料源封面暂时无法读取。") from None


def plan(catalog):
    with catalog.connect() as db:
        rows = db.execute("""SELECT f.id, f.name, f.code, m.cover, a.kind,
            count(*) OVER (PARTITION BY f.code) AS copies
            FROM files f LEFT JOIN media m ON m.file=f.id LEFT JOIN artwork a ON a.file=f.id
            ORDER BY f.id""").fetchall()
    eligible, repeated = [], []
    for row in rows:
        if row["kind"] or row["cover"] or not row["code"]:
            continue
        group = eligible if row["copies"] == 1 else repeated
        group.append({k: row[k] for k in ("id", "name", "code")})
    return dict(eligible=eligible, repeated=repeated, duplicates=len(repeated), total=len(rows),
                covered=sum(bool(r["cover"] or r["kind"]) for r in rows))


def dispatch(lib, route, data):
    catalog = lib.catalog
    if route == "posters/privacy":
        hidden = bool(data["hidden"])
        with catalog.connect() as db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES('hidden',?)", (hidden,))
        lib.hidden = hidden
        return {"hidden": hidden}
    if route == "posters/plan":
        return plan(catalog)
    if lib.hidden:
        raise ValueError("请先关闭封面隐私模式。")
    if route == "posters/preview":
        return {"url": image_url(download(data["url"]))}

    fid = int(data["id"])
    with catalog.connect() as db:
        row = db.execute("""SELECT f.code, m.cover, a.kind,
            coalesce(f.work_id, nullif(f.hint,''), c.work_id) AS linked
            FROM files f LEFT JOIN media m ON m.file=f.id LEFT JOIN artwork a ON a.file=f.id
            LEFT JOIN code_matches c ON c.code=f.code WHERE f.id=?""",
                         (fid,)).fetchone()
        if not row:
            raise ValueError("文件已移出片库。")
        if route == "posters/auto":
            code = row["code"]
            if (not code or row["cover"] or row["kind"] or row["linked"] == "" or
                    db.execute("SELECT 1 FROM files WHERE code=? AND id<>?", (code, fid)).fetchone()):
                return {"saved": False}
        if route == "cover":
            if row["kind"]:
                image = db.execute("SELECT image FROM artwork WHERE file=?", (fid,)).fetchone()[0]
                return {"url": image_url(image)}
            return {"url": read_cover(catalog.file_path(fid), row["cover"])}
        if route == "posters/reset":
            db.execute("DELETE FROM artwork WHERE file=?", (fid,))
            return {"saved": True}

    kind, info = "manual", None
    auto = route == "posters/auto"
    if route == "posters/upload":
        header, _, content = data["image"].partition(",")
        if header not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
            raise ValueError("请选择 JPG、PNG 或 WebP 图片。")
        image = base64.b64decode(content, validate=True)
    else:
        if auto:
            matches = providers.query("tpdb", code, lib.token("tpdb"))
            if len(matches["works"]) != 1 or matches["next_page"]:
                return {"saved": False}
            work = matches["works"][0]
            if (not work.get("poster") or row["linked"] not in (None, work["id"]) or
                    re.sub(r"[-_ ]", "", work.get("code", "").upper()) != code.replace("-", "")):
                return {"saved": False}
        else:
            work = data["work"]
        kind = work["source"]
        if kind not in providers.ENDPOINTS:
            raise ValueError("未知海报来源。")
        for key in ("people", "tags"):
            values = work.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError("海报资料格式无效。")
        image = download(work["poster"])
        info = json.dumps({k: work[k] for k in ("title","code","studio","date","people","tags") if k in work},
                          ensure_ascii=False)

    image_url(image)
    with catalog.connect() as db:
        if auto:
            cursor = db.execute("""INSERT OR IGNORE INTO artwork(file,kind,image,info)
                SELECT f.id,?,?,? FROM files f JOIN media m ON m.file=f.id
                LEFT JOIN code_matches c ON c.code=f.code
                WHERE f.id=? AND m.cover IS NULL AND f.code=?
                AND coalesce(f.work_id, nullif(f.hint,''), c.work_id, ?)=?
                AND (SELECT count(*) FROM files WHERE code=?)=1""",
                (kind, image, info, fid, code, work["id"], work["id"], code))
        else:
            cursor = db.execute("INSERT OR REPLACE INTO artwork VALUES(?,?,?,?)", (fid, kind, image, info))
        return {"saved": bool(cursor.rowcount)}
