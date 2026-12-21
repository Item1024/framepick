import json
import os
import re
import sqlite3
import stat
import threading
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from media_info import index_media


MEDIA = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".flv",
         ".webm", ".mpg", ".mpeg", ".ts", ".m2ts", ".mts", ".vob", ".iso"}
CODE = re.compile(r"(?<![A-Z0-9])([A-Z]{2,8})([-_ ]?)(\d{2,8})(?![A-Z0-9])")
FC2 = re.compile(r"(?<![A-Z0-9])FC2[-_ ]?(?:PPV[-_ ]?)?(\d{4,9})(?![A-Z0-9])")
IGNORED_PREFIXES = {"HEVC", "AVC", "DIVX", "XVID", "AAC", "DTS", "AC", "CD", "DISC",
                    "DISK", "PART", "HDDVD", "HDR", "DV", "TMDB", "IMDB", "TV", "MOVIE", "CH"}
TMDB = re.compile(r"(?<![a-z0-9])tmdb[-_: ](movie|tv)[-_: ](\d+)(?!\d)", re.I)


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def key(text):
    return "".join(c for c in normalized(text) if c.isalnum())


def catalog_code(text):
    text = normalized(text).upper().replace("‐", "-").replace("–", "-")
    special = FC2.search(text)
    if special:
        return "FC2-PPV-" + special[1]
    for prefix, separator, digits in CODE.findall(text):
        looks_like_year = separator in ("", " ") and len(digits) == 4 and 1900 <= int(digits) <= 2099
        if prefix not in IGNORED_PREFIXES and not looks_like_year:
            return f"{prefix}-{digits}"
    return ""


def file_info(row):
    return {k: row[k] for k in ("id", "name", "path", "online", "size", "duration",
                               "width", "height", "cover", "favorite", "played", "code", "art")}


def remote_metadata(work):
    fields = ("id", "title", "original_title", "date", "kind", "source", "code", "url")
    if not isinstance(work, dict) or not all(isinstance(work.get(k), str) and work[k]
                                              for k in ("id", "title")):
        raise ValueError("作品缺少有效的标识或片名。")
    if work["id"].startswith("local:"):
        raise ValueError("请选择在线作品进行关联。")
    result = {k: work.get(k) or "" for k in fields}
    # Keep additional provider fields (e.g. poster) when storing a matched work.
    result.update({k: v for k, v in work.items() if k not in fields and k not in {"files", "candidates"}})
    result["people"] = [name for name in work.get("people") or [] if isinstance(name, str)]
    return result


def inside(child, parent):
    return child == parent or parent in child.parents


def scan_files(root):
    found = []
    unreadable = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        if entry.is_symlink() or (os.name == "nt" and
                                entry.stat(follow_symlinks=False).st_file_attributes
                                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif path.suffix.lower() in MEDIA and entry.is_file(follow_symlinks=False):
                            found.append(path)
                    except OSError:
                        unreadable.append(path)
        except OSError:
            unreadable.append(directory)
    return found, unreadable


class Catalog:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS roots(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS works(
                    id TEXT PRIMARY KEY, metadata TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS code_matches(
                    code TEXT PRIMARY KEY, work_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS files(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    root_id INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
                    path TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    code TEXT NOT NULL, hint TEXT NOT NULL, work_id TEXT REFERENCES works(id));
                CREATE INDEX IF NOT EXISTS files_root ON files(root_id);
                CREATE TABLE IF NOT EXISTS media(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    size INTEGER, modified INTEGER, duration REAL, width INTEGER, height INTEGER,
                    cover TEXT, favorite INTEGER DEFAULT 0, played INTEGER);
                CREATE TABLE IF NOT EXISTS artwork(
                    file INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL, image BLOB NOT NULL, info TEXT);
                CREATE TABLE IF NOT EXISTS preferences(name TEXT PRIMARY KEY,value INTEGER NOT NULL);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def roots(self):
        with self.connect() as db:
            rows = db.execute("""SELECT r.id,r.path,count(f.id) AS count FROM roots r
                              LEFT JOIN files f ON r.id=f.root_id GROUP BY r.id ORDER BY r.id""")
            return [dict(row, online=Path(row["path"]).is_dir()) for row in rows]

    def add_root(self, path):
        if not str(path).strip() or not Path(path).is_absolute():
            raise ValueError("请输入文件夹的完整路径。")
        root = Path(path).resolve()
        if not root.is_dir():
            raise ValueError("找不到这个文件夹，请检查磁盘是否已连接。")
        with self.lock, self.connect() as db:
            for row in db.execute("SELECT id,path FROM roots"):
                existing = Path(row["path"])
                if root == existing:
                    return row["id"]
                if inside(root, existing) or inside(existing, root):
                    raise ValueError("所选目录与已有目录重叠。")
            rid = db.execute("INSERT INTO roots(path) VALUES (?)", (str(root),)).lastrowid
            self._scan(db, rid, root)
            return rid

    def rescan(self, root_id):
        with self.lock, self.connect() as db:
            item = db.execute("SELECT path FROM roots WHERE id=?", (root_id,)).fetchone()
            if not item:
                raise ValueError("目录已移除。")
            root = Path(item["path"])
            if not root.is_dir():
                return
            self._scan(db, root_id, root)

    def duplicate_files(self, root_ids):
        with self.connect() as db:
            return {Path(row["path"]): {key: row[key] for key in ("id", "name", "path")}
                    for row in db.execute("SELECT id, root_id, name, path FROM files")
                    if row["root_id"] in root_ids}

    @staticmethod
    def _scan(db, root_id, root):
        paths, unreadable = scan_files(root)
        if root in unreadable:
            raise ValueError("目录无法读取，已保留上次的索引。")
        existing = {Path(row["path"]): row["id"] for row in db.execute(
            "SELECT id,path FROM files WHERE root_id=?", (root_id,))}
        for path in paths:
            if existing.pop(path, None) is not None:
                continue
            hint = TMDB.search(path.stem)
            work_id = f"tmdb:{hint[1].lower()}:{hint[2]}" if hint else ""
            db.execute("INSERT INTO files(root_id,path,name,code,hint) VALUES (?,?,?,?,?)",
                       (root_id, str(path), path.name, catalog_code(path.stem), work_id))
        if not root.is_dir():
            raise ValueError("磁盘已断开，已保留上次的索引。")
        db.executemany("DELETE FROM files WHERE id=?", ((fid,) for path, fid in existing.items()
                       if not any(inside(path, directory) for directory in unreadable)))
        index_media(db, ((r["id"], Path(r["path"])) for r in db.execute(
            "SELECT id,path FROM files WHERE root_id=?", (root_id,))))

    def remove_root(self, root_id):
        with self.lock, self.connect() as db:
            db.execute("DELETE FROM roots WHERE id=?", (root_id,))

    def _rows(self, db, root_id=None):
        sql = """SELECT f.*,c.work_id AS automatic,m.size,m.duration,m.width,m.height,
                 m.cover,m.favorite,m.played,art.kind AS art,art.info AS poster_info
                 FROM files f LEFT JOIN media m ON m.file=f.id
                 LEFT JOIN artwork art ON art.file=f.id
                 LEFT JOIN code_matches c ON f.code=c.code"""
        params = ()
        if root_id is not None:
            sql += " WHERE root_id=?"
            params = (root_id,)
        online = {r["id"]: Path(r["path"]).is_dir() for r in db.execute("SELECT id,path FROM roots")}
        return [dict(row, online=online[row["root_id"]]) for row in db.execute(sql, params)]

    @staticmethod
    def _saved(db):
        return {row["id"]: json.loads(row["metadata"]) for row in db.execute(
            "SELECT id,metadata FROM works")}

    @staticmethod
    def _local_works(rows, saved, q):
        result = {}
        term = key(q)
        for row in rows:
            wid = row["work_id"] or row["hint"] or row["automatic"] or f"local:{row['id']}"
            if wid not in result:
                record = saved.get(wid) or dict(id=wid, title=Path(row["name"]).stem,
                    original_title="", date="", kind="local", source="local", code=row["code"],
                    url="", people=[])
                result[wid] = dict(record, files=[], candidates=[])
            if row["poster_info"]:
                info = json.loads(row["poster_info"])
                item = result[wid]
                item["people"] = list(dict.fromkeys(item["people"] + info.get("people", [])))
                for field in ("date", "studio", "tags"):
                    if not item.get(field):
                        item[field] = info.get(field)
            result[wid]["files"].append(file_info(row))
        matches = []
        for record in result.values():
            fields = [record["title"], record.get("original_title"), record.get("code"),
                      *record["people"], *(f["name"] for f in record["files"])]
            if not term or any(term in key(value) for value in fields if value):
                matches.append(record)
        return sorted(matches, key=lambda record: record["title"].casefold())

    def local(self, q="", root_id=None):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._local_works(self._rows(db, root_id), self._saved(db), q)

    @staticmethod
    def _store(db, record):
        db.execute("""INSERT INTO works VALUES (?,?) ON CONFLICT(id) DO UPDATE
                      SET metadata=excluded.metadata""", (record["id"], json.dumps(record)))

    def link(self, file_id, work):
        record = remote_metadata(work)
        with self.lock, self.connect() as db:
            self._store(db, record)
            if db.execute("UPDATE files SET work_id=? WHERE id=?", (record["id"], file_id)).rowcount == 0:
                raise ValueError("找不到该文件，请重新扫描。")

    def merge(self, works, q="", include_local=True):
        with self.lock, self.connect() as db:
            rows = self._rows(db)
            saved = self._saved(db)
            records = {r["id"]: r for r in map(remote_metadata, works)}
            claims = defaultdict(set)
            for record in records.values():
                code = catalog_code(record["code"])
                if code:
                    claims[code].add(record["id"])

            # Remember conflicting IDs even if another page later returns only one of them.
            previous = {row["code"]: row["automatic"] for row in rows if row["code"]}
            for code in previous.keys() & claims.keys():
                known = previous[code]
                if known is not None:
                    claims[code].add(known)
                winner = next(iter(claims[code])) if len(claims[code]) == 1 else ""
                if winner != known:
                    db.execute("INSERT OR REPLACE INTO code_matches VALUES (?,?)", (code, winner))
                    previous[code] = winner
            by_id = defaultdict(list)
            unassigned = []
            for row in rows:
                row["automatic"] = previous.get(row["code"])
                wid = row["work_id"] or row["hint"] or row["automatic"]
                if wid:
                    by_id[wid].append(row)
                else:
                    unassigned.append((key(Path(row["name"]).stem), row))
            remote = {}
            for wid, record in records.items():
                if wid in saved:
                    record = {**saved[wid], **{k: v for k, v in record.items() if v}}
                    record["people"] = list(dict.fromkeys(saved[wid]["people"] + record["people"]))
                files = by_id[wid]
                if files:
                    self._store(db, record)
                    saved[wid] = record
                titles = {key(t) for t in (record["title"], record.get("original_title")) if t}
                code = catalog_code(record["code"])
                candidates = [file_info(row) for stem, row in unassigned
                              if (code and code == row["code"]) or
                              any(stem == t or (len(t) >= 2 and t in stem) for t in titles)]
                remote[wid] = dict(record, files=[file_info(row) for row in files], candidates=candidates)
            local = self._local_works(rows, saved, q) if include_local else []
            result = [r for r in local if r["id"] not in remote] + list(remote.values())
            result.sort(key=lambda r: r.get("date") or "", reverse=True)
            result.sort(key=lambda r: not r["files"])
            return result

    def file_path(self, file_id):
        with self.connect() as db:
            row = db.execute("""SELECT f.path,r.path AS root FROM files f JOIN roots r
                              ON r.id=f.root_id WHERE f.id=?""", (file_id,)).fetchone()
        if row:
            path = Path(row["path"]).resolve()
            if inside(path, Path(row["root"])) and path.suffix.lower() in MEDIA and path.is_file():
                return str(path)
        raise ValueError("文件不可用，请连接磁盘或重新扫描。")
