#!/usr/bin/env python3
"""Verify approved public sources. Publish metadata and links only."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from pathlib import Path
import io
import json
import re
import sys
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlencode
from urllib.request import build_opener, HTTPRedirectHandler, Request

ROOT = Path(__file__).resolve().parents[1]
FILES = ("sources.json", "manga.json", "alternatives.json", "blocked.json")
HOSTS = {
    "api.mangadex.org", "api.cdnlibs.org", "api.remanga.org", "readmanga.live",
    "desu.uno", "mangolite.org", "acomics.ru", "mangatl.app", "manga-shi.org",
    "mangahub.cc", "inkstory.net", "www.kindlemanga.ru",
}
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
DEX = "https://api.mangadex.org"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def date(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "Timestamp needs a timezone")
    return parsed


def text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit


def parse(raw):
    def pairs(fields):
        result = {}
        for key, value in fields:
            require(key not in result, "Duplicate JSON key")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda value: require(False, value))


def load(name):
    return parse((ROOT / name).read_bytes())


def write(name, data):
    path = ROOT / name
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def keymap(rows, key, pattern):
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows), "Expected record array")
    result = {}
    for row in rows:
        value = row.get(key)
        require(isinstance(value, str) and pattern.fullmatch(value) and value not in result, f"Invalid or duplicate {key}")
        result[value] = row
    return result


def validated():
    tags=keymap(load("tags.json"), "id", ID)
    require(len(tags)<=600 and all(text(t.get("name"),80) and t.get("category") in ("genre","theme","audience","format","warning") and isinstance(t.get("aliases"),list) and len(t["aliases"])<=24 and all(text(a,80) for a in t["aliases"]) for t in tags.values()),"Invalid taxonomy")
    documents = [load(name) for name in FILES]
    for name, entries, limit in zip(FILES, documents, (32, 1500, 1500, 32)):
        require((ROOT / name).stat().st_size <= 350000 and isinstance(entries, list) and len(entries) <= limit, name)
    sources, manga, alternatives, blocked = documents
    sources = keymap(sources, "id", ID)
    manga = keymap(manga, "id", ID)
    for row in sources.values():
        require(text(row.get("name"), 60) and row.get("kind") in ("api", "web", "volumes"), "Invalid source")
        check_url(row["probe"])
    for row in manga.values():
        require(text(row.get("title"), 250) and re.search("[А-Яа-яЁё]", row["title"]), "Russian title required")
        require(isinstance(row.get("names"), list) and len(row["names"]) <= 24
                and all(text(name, 250) for name in row["names"]), "Invalid aliases")
        for field in ("tags","authors"):
            values = row.get(field, [])
            require(isinstance(values, list) and len(values) <= 100 and all(text(v, 200) for v in values), "Invalid metadata")
        for field in ("related","similar"):
            edges = row.get(field, [])
            require(isinstance(edges, list) and len(edges) <= 100, "Invalid relation list")
            for edge in edges:
                require(isinstance(edge, dict) and edge.get("work") in manga and edge["work"] != row["id"]
                        and text(edge.get("kind"), 40), "Invalid work relation")
        if "year" in row:
            require(type(row["year"]) is int and 1800 <= row["year"] <= 2200, "Invalid release year")
        if "format" in row:
            require(row["format"] in ("манга", "манхва", "маньхуа", "комикс"), "Invalid format")
    require(all(isinstance(row, dict) for row in alternatives), "Invalid alternatives")
    seen = set()
    for row in alternatives:
        item, source, remote = row.get("manga"), row.get("source"), row.get("remoteId")
        require(item in manga and source == "mangadex" and source in sources and UUID.fullmatch(remote or ""), "Invalid link")
        require(row.get("url") == "https://mangadex.org/title/" + remote and row.get("language") == "ru"
                and UUID.fullmatch(row.get("sampleChapter", ""))
                and type(row.get("chapterCount")) is int and row["chapterCount"] > 0, "Missing Russian chapter evidence")
        require((item, source, remote) not in seen, "Duplicate link")
        require(date(row["checkedAt"]) <= datetime.now(timezone.utc)+timedelta(minutes=10), "Future verification date")
        seen.add((item, source, remote))
    for source, row in keymap(blocked, "source", ID).items():
        require(source in sources and text(row.get("reason"), 200), "Invalid source health")
        date(row["checkedAt"])
    candidates = load("candidates.json")
    require(isinstance(candidates, list) and len(candidates) <= 150, "Too many candidates")
    require(all(row.get("manga") in manga and row.get("source") == "mangadex"
                and UUID.fullmatch(row.get("remoteId", "")) for row in candidates), "Invalid candidates")
    require(len({(row["manga"], row["remoteId"]) for row in candidates}) == len(candidates), "Duplicate candidates")
    return sources, manga, alternatives, blocked, candidates


def hashes():
    return {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in (*FILES,"tags.json")}


def verify_version():
    verified = validated()
    manifest = load("version.json")
    require(manifest.get("schema") == 1 and type(manifest.get("version")) is int
            and 0 < manifest["version"] < 2**53 and manifest.get("files") == hashes(), "Invalid version or file hashes")
    date(manifest["publishedAt"])
    return verified


def publish():
    validated()
    path = ROOT / "version.json"
    old = load(path.name) if path.exists() else {}
    files = hashes()
    if old.get("files") == files:
        return
    write(path.name, {"schema": 1, "version": old.get("version", 0) + 1,
                      "publishedAt": timestamp(), "files": files})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_url(address, image=False):
    parsed = urlsplit(address)
    host = parsed.hostname or ""
    if image:
        trusted = host == "uploads.mangadex.org" or host.endswith(".mangadex.network")
    else:
        trusted = host in HOSTS
    require(parsed.scheme == "https" and trusted and parsed.netloc == host and not parsed.fragment, "Unapproved host")


def fetch(address, limit=3*1024*1024, image=False):
    check_url(address, image)
    headers = {"User-Agent": "MangaPolkaCatalog/1.0", "Accept": "image/*" if image else "*/*"}
    if urlsplit(address).hostname == "api.cdnlibs.org":
        headers["Site-Id"] = "1"
    with build_opener(NoRedirect).open(Request(address, headers=headers), timeout=10) as response:
        raw = response.read(limit+1)
        require(0 < len(raw) <= limit, "Empty or oversized response")
        return raw, response.headers.get_content_type()


def api(path):
    time.sleep(.28)
    return parse(fetch(DEX+path)[0])


def normalized(value):
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return "".join(char for char in value if char.isalnum())


def image_ok(url):
    from PIL import Image
    raw, content_type = fetch(url, image=True)
    require(content_type.startswith("image/"), "File is not an image")
    with Image.open(io.BytesIO(raw)) as image:
        require(image.width > 30 and image.height > 30 and image.width*image.height < 30_000_000, "Invalid image size")
        image.load()


def probe_chapter(chapter_id):
    require(UUID.fullmatch(chapter_id), "Invalid chapter ID")
    delivery = api("/at-home/server/"+chapter_id)
    chapter = delivery["chapter"]
    page = chapter["dataSaver"][0]
    fingerprint = chapter["hash"]
    require(re.fullmatch(r"[a-f0-9]{16,128}", fingerprint)
            and re.fullmatch(r"[\w.-]{5,180}\.(?:png|jpe?g|webp)", page, re.ASCII | re.I), "Invalid page locator")
    image_ok(delivery["baseUrl"].rstrip("/") + "/data-saver/" + fingerprint + "/" + page)


def matches_edition(attributes, manga):
    if attributes.get("contentRating") not in ("safe", "suggestive"):
        return False
    aliases = [attributes["title"], *attributes.get("altTitles", [])]
    actual = {normalized(title) for entry in aliases for title in entry.values() if title}
    expected = {normalized(name) for name in [manga["title"], *manga["names"]]}
    year = attributes.get("year")
    return bool(actual & expected) and (not manga.get("year") or not year or abs(manga["year"]-year) <= 1)


def discover(manga, known):
    found = {}
    pending = [item for key, item in manga.items() if not any(row[0] == key for row in known)]
    for item in pending[:12]:
        for name in [item["title"], *item["names"][:2]]:
            try:
                query = urlencode({"title": name, "limit": 10, "contentRating[]": ["safe", "suggestive"]}, doseq=True)
                entries = api("/manga?" + query)["data"]
                for row in entries:
                    if UUID.fullmatch(row["id"]) and matches_edition(row["attributes"], item):
                        key = (item["id"], row["id"])
                        found[key] = {"manga": item["id"], "source": "mangadex", "remoteId": row["id"]}
                if any(key[0] == item["id"] for key in found):
                    break
            except (OSError, ValueError, KeyError):
                continue
    return list(found.values())[:12]


def verify_link(candidate, manga, deep):
    remote = candidate["remoteId"]
    attributes = api("/manga/"+remote)["data"]["attributes"]
    require(matches_edition(attributes, manga), "Publication title or year mismatch")
    # Match the provider's recorded language, not the language of the series title.
    options = urlencode({"translatedLanguage[]": "ru", "limit": 16 if deep else 8, "order[chapter]": "asc"})
    feed = api("/manga/"+remote+"/feed?"+options)
    rows = [row for row in feed["data"]
            if row["attributes"].get("translatedLanguage") == "ru" and not row["attributes"].get("externalUrl")
            and row["attributes"].get("pages", 0)>0]
    for row in rows[:(5 if deep else 2)]:
        try:
            probe_chapter(row["id"])
            return {**candidate, "url": "https://mangadex.org/title/"+remote, "language": "ru",
                    "chapterCount": feed["total"], "sampleChapter": row["id"], "checkedAt": timestamp()}
        except (OSError, ValueError, KeyError, IndexError):
            continue
    raise ValueError("No verifiable image in a Russian chapter")


def health(source):
    def query():
        try:
            fetch(source["probe"], 2*1024*1024)
        except HTTPError as error:
            if error.code in (401, 403, 404, 410, 429, 451) or 500 <= error.code < 600:
                return "Проверка из CI: HTTP "+str(error.code)
        except (OSError, URLError):
            return "Проверка из CI: сервер недоступен"
        except ValueError:
            pass
        return None

    first = query()
    if not first:
        return None
    time.sleep(1)
    if query() == first:
        return {"source": source["id"], "checkedAt": timestamp(), "reason": first}
    return None


def audit(deep, links_only):
    sources, manga, alternatives, blocked, candidates = verify_version()
    proof = {(row["manga"], row["remoteId"]): row for row in alternatives}
    requested = {(row["manga"], row["remoteId"]): row for row in candidates}
    for key in proof:
        requested.setdefault(key, {"manga": key[0], "source": "mangadex", "remoteId": key[1]})
    if deep:
        for row in discover(manga, requested):
            requested[(row["manga"], row["remoteId"])] = row
    for candidate in requested.values():
        key = (candidate["manga"], candidate["remoteId"])
        try:
            proof[key] = verify_link(candidate, manga[key[0]], deep)
            print("Russian chapter confirmed:", key[0])
        except (OSError, ValueError, KeyError, IndexError) as error:
            print("No new link published:", key[0], type(error).__name__)
    cutoff = datetime.now(timezone.utc)-timedelta(days=14)
    approved = requested.keys()
    updated = [proof[key] for key in sorted(approved & proof.keys()) if date(proof[key]["checkedAt"]) >= cutoff]
    if updated != alternatives:
        write("alternatives.json", updated)
    if not links_only:
        with ThreadPoolExecutor(max_workers=4) as executor:
            issues = [row for row in executor.map(health, sources.values()) if row]
        if issues != blocked:
            write("blocked.json", issues)
    publish()
    verify_version()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["validate", "publish", "audit"])
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--links-only", action="store_true")
    args = parser.parse_args()
    if args.command == "audit":
        audit(args.deep, args.links_only)
    elif args.command == "publish":
        publish()
    verify_version()
    print("Validated catalog version", load("version.json")["version"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as exc:
        sys.exit(f"Catalog validation failed: {exc}")
