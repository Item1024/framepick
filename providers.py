"""Read-only metadata queries for the two online sources."""

import json
import re
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from catalog import catalog_code

ENDPOINTS = {
    "tmdb": ("TMDB", "https://api.themoviedb.org/3"),
    "tpdb": ("ThePornDB", "https://api.theporndb.net"),
}
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class NoRedirect(HTTPRedirectHandler):
    # Never forward bearer credentials to another URL chosen by a server.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def get_json(source, path, token, params):
    name, base = ENDPOINTS[source]
    url = base + path + ("?" + urlencode(params) if params else "")
    request = Request(url, headers={
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "User-Agent": "FilmShelf/0.1",
    })
    try:
        with OPENER.open(request, timeout=8) as response:
            payload = json.load(response)
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise RuntimeError(f"{name} 拒绝了访问令牌，请检查资料源设置。") from None
        if error.code == 429:
            raise RuntimeError(f"{name} 收到太多请求，请稍后重试。") from None
        raise RuntimeError(f"{name} 请求失败（HTTP {error.code}）。") from None
    except (OSError, ValueError):
        raise RuntimeError(f"无法读取 {name} 的在线资料，请检查网络或稍后重试。") from None
    if not isinstance(payload, dict):
        raise RuntimeError(f"{name} 返回了无法识别的数据。")
    return payload


def rows(payload, field, source):
    records = payload.get(field)
    if not isinstance(records, list):
        raise RuntimeError(f"{ENDPOINTS[source][0]} 返回的数据缺少结果列表。")
    return (record for record in records if isinstance(record, dict))


def item_id(value):
    value = str(value or "")
    return value if IDENTIFIER.fullmatch(value) else ""


def unique(values, field):
    return list({value[field]: value for value in values}.values())


def tmdb(term, token, page, person_id):
    params = {"language": "zh-CN"}
    if person_id:
        payload = get_json("tmdb", f"/person/{person_id}/combined_credits", token, params)
        records = rows(payload, "cast", "tmdb")
    else:
        params.update(query=term, include_adult="false", page=page)
        payload = get_json("tmdb", "/search/multi", token, params)
        records = rows(payload, "results", "tmdb")
    works, people = [], []
    for record in records:
        identifier = item_id(record.get("id"))
        if not identifier or record.get("adult"):
            continue
        media = record.get("media_type")
        if media == "person":
            if record.get("name") and record.get("known_for_department") in (None, "Acting"):
                people.append({"id": identifier, "name": record["name"], "source": "tmdb"})
            continue
        if media not in ("movie", "tv"):
            continue
        movie = media == "movie"
        original = record.get("original_title" if movie else "original_name") or ""
        title = record.get("title" if movie else "name") or original
        if title:
            path = record.get("poster_path") or ""
            works.append(dict(id=f"tmdb:{media}:{identifier}", title=title, original_title=original,
                poster="https://image.tmdb.org/t/p/w500" + path if path.startswith("/") else "",
                date=record.get("release_date" if movie else "first_air_date") or "",
                kind="电影" if movie else "剧集", source="tmdb", code="",
                url=f"https://www.themoviedb.org/{media}/{identifier}", people=[term] if person_id else []))
    next_page = page + 1 if not person_id and page < (payload.get("total_pages") or 0) else None
    return {"works": unique(works, "id"), "people": unique(people, "id"), "next_page": next_page}


def tpdb(term, token, page, person_id):
    params = {"page": page, "per_page": 24}
    people = []
    people_last = 0
    if person_id:
        payload = get_json("tpdb", f"/performers/{person_id}/jav", token, params)
    else:
        code = catalog_code(term)
        compact = re.sub(r"[-_ ]", "", unicodedata.normalize("NFKC", term).upper())
        is_code = bool(code) and compact == code.replace("-", "")
        payload = get_json("tpdb", "/jav", token, {**params, **({"sku": code} if is_code else {"q": term})})
        if is_code and page == 1 and payload.get("data") == []:
            payload = get_json("tpdb", "/jav", token, {**params, "parse": code})
        if not is_code:
            cast = get_json("tpdb", "/performers", token, {**params, "q": term})
            for actor in rows(cast, "data", "tpdb"):
                identifier = item_id(actor.get("id") or actor.get("slug"))
                name = actor.get("full_name") or actor.get("name")
                if identifier and name:
                    people.append({"id": identifier, "name": name, "source": "tpdb"})
            people_last = (cast.get("meta") or {}).get("last") or 0
    works = []
    for record in rows(payload, "data", "tpdb"):
        identifier = item_id(record.get("id") or record.get("slug"))
        original = record.get("original_title") or ""
        title = record.get("title") or original
        if not identifier or not title:
            continue
        cast = [p["name"] for p in record.get("performers") or []
                if isinstance(p, dict) and p.get("name")]
        if person_id and term and term not in cast:
            cast.append(term)
        posters = record.get("posters") or {}
        site = record.get("site") or {}
        tags = [t["name"] for t in record.get("tags") or [] if isinstance(t, dict) and t.get("name")]
        urls = [posters.get(k) for k in ("medium", "large", "full", "small")] if isinstance(posters, dict) else []
        urls.extend(record.get(k) for k in ("poster", "poster_image", "image"))
        poster = next((url for url in urls if isinstance(url, str) and url.startswith("https://")), "")
        works.append(dict(id=f"tpdb:jav:{identifier}", title=title, original_title=original,
            poster=poster, studio=site.get("name") if isinstance(site, dict) else str(site), tags=tags,
            date=(record.get("date") or "")[:10], kind="成人作品", source="tpdb",
            code=record.get("sku") or "", url=f"https://theporndb.net/jav/{identifier}",
            people=list(dict.fromkeys(cast))))
    work_last = (payload.get("meta") or {}).get("last") or 0
    return {"works": unique(works, "id"), "people": unique(people, "id"),
            "next_page": page + 1 if page < max(work_last, people_last) else None}


def query(source, term, token, page=1, person_id=None):
    if source not in ENDPOINTS or not 1 <= page <= 500:
        raise ValueError("资料源或页码无效。")
    if not token:
        raise ValueError("请先配置资料源令牌。")
    if "\r" in token or "\n" in token:
        raise ValueError("令牌应为一行文字。")
    term = term.strip()
    if not term or len(term) > 200:
        raise ValueError("请输入 1 到 200 字的搜索词。")
    if person_id is not None:
        person_id = item_id(person_id)
        if not person_id or (source == "tmdb" and not person_id.isdecimal()):
            raise ValueError("演员标识无效。")
    return (tmdb if source == "tmdb" else tpdb)(term, token, page, person_id)
