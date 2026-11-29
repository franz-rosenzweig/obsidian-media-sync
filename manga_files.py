#!/usr/bin/env python3
"""
manga_files.py -- what manga-sync.py needs to know about a manga library.

Three things, all read-only:

  * parse()      a file or folder name -> series / volume / chapter
  * compute()    which files were read + a volume map -> how far that is, in
                 chapters (with sanitize_volumes / volume_map_is_reliable to
                 refuse a map that cannot be right)
  * komga_read_paths()  which files Komga says were read, and when
  * resolve_mangadex()  a series' MangaDex id, MAL id and volume -> chapter map

NEVER TRUST AN APP'S CHAPTER NUMBERS
------------------------------------
Readers and servers that guess a chapter number from a file name will happily
take the year: `Some Series v01 (2003).cbz` becomes chapter 2003, and once a
number like that reaches a tracker that never lowers progress, it sticks. So
progress is computed here, from the file names, by one parser.

THE LIBRARY LAYOUT IT EXPECTS
-----------------------------
One folder per series, files named with a volume and/or chapter number:

    Some Series/Some Series v01.cbz          volume 1
    Some Series/Some Series v02-03.cbz       an omnibus: volumes 2 to 3
    Other Series/Other Series c045.cbz       chapter 45
    Other Series/Other Series 046.cbz        a bare trailing number is a chapter

Release tags in ( ) [ ] { } are ignored, so "(2003) (Digital) (group)" is fine.
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FILE_EXT = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".pdf", ".epub"}
MANGADEX = "https://api.mangadex.org"
MDEX_PAUSE = 0.35          # MangaDex asks for under 5 requests a second
UA = "obsidian-media-sync/1.0 (self-hosted; https://github.com/franz-rosenzweig/obsidian-media-sync)"


# ── file names ────────────────────────────────────────────────────────────────
TAGS_RE = re.compile(r"\s*(?:\([^)]*\)|\[[^\]]*\]|\{[^}]*\})")
# the range part repeats, so a three-volume omnibus "v08-09-10" keeps its last
# volume instead of being read as v08-09 and quietly losing v10
VOL_RE = re.compile(
    r"(?:^|(?<=[\s\-,.]))(?:volume|vol\.?|v|tome)\s*(\d+(?:\.\d+)?)"
    r"((?:\s*-\s*v?\d+)+)?(?=$|[\s\-,.:;)])",
    re.I)
CH_RE = re.compile(
    r"(?:^|(?<=[\s\-,.]))(?:chapter|chap\.?|ch\.?|c|#)\s*(\d+(?:\.\d+)?)(?=$|[\s\-,.:;)])",
    re.I)
TRAIL_NUM_RE = re.compile(r"(?:^|\s)(\d+(?:\.\d+)?)$")
EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,5}$")


class Parsed:
    __slots__ = ("series", "vol", "vol_num", "ch", "ch_num")

    def __init__(self):
        self.series = ""
        self.vol = self.vol_num = self.ch = self.ch_num = None

    @property
    def number(self):
        """what makes two files 'the same volume/chapter'"""
        return (self.vol_num, self.ch_num)


def pad(digits, width):
    whole, _, frac = digits.partition(".")
    return whole.zfill(width) + ("." + frac if frac else "")


def clean_series(text):
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" -–—,:;._")


def parse(name):
    """Split a file or folder name into series / volume / chapter."""
    stem, ext = os.path.splitext(name)
    if not (stem and EXT_RE.match(ext)):
        stem = name
    base = TAGS_RE.sub(" ", stem).replace("_", " ")
    if base.count(".") > base.count(" "):
        # "Some.Series.v01" style: dots stand in for spaces. Only between
        # letters, or a digit and a letter, so a decimal chapter like c155.5
        # and an extension-looking fragment are left alone.
        base = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z0-9])|(?<=[0-9])\.(?=[A-Za-z])", " ", base)
    base = re.sub(r"\s+", " ", base).strip().rstrip(" -–—,:;._")

    p = Parsed()
    cut = None
    mv = VOL_RE.search(base)
    mc = CH_RE.search(base)
    if mv:
        digits = mv.group(1)
        width = max(2, len(digits.partition(".")[0]))
        p.vol = "v" + pad(digits, width)
        p.vol_num = float(digits)
        # "v12.5- 10 Days Later" is a bonus volume with a title, not a range to
        # volume 10, so a trailing number is only a range end when a word does
        # not follow it, and when the start volume is a whole number
        tail = base[mv.end():]
        looks_like_range = (mv.group(2) and "." not in digits
                            and not re.match(r"\s*[A-Za-z]", tail))
        if looks_like_range:
            last = re.findall(r"\d+", mv.group(2))[-1]
            p.vol += "-" + last.zfill(width)
            p.vol_num = (float(digits), float(last))

        cut = mv.start()
    if mc:
        digits = mc.group(1)
        width = max(3, len(digits.partition(".")[0]))
        p.ch = "c" + pad(digits, width)
        p.ch_num = float(digits)
        cut = mc.start() if cut is None else min(cut, mc.start())
    if not mv and not mc:
        mt = TRAIL_NUM_RE.search(base)
        if mt:
            digits = mt.group(1)
            p.ch = "c" + pad(digits, max(3, len(digits.partition(".")[0])))
            p.ch_num = float(digits)
            cut = mt.start()
    p.series = clean_series(base[:cut] if cut is not None else base)
    if not p.series and (mv or mc):
        # "v01_Some Title - ..." puts the number first and the title after it
        p.series = clean_series(base[max(m.end() for m in (mv, mc) if m):])
    if p.series and not (mv or mc) and re.fullmatch(r"\d+(?:\.\d+)?", p.series):
        # "341.(2019).(Digital).cbz" is chapter 341 of whatever folder holds
        # it; the folder supplies the series
        p.ch = "c" + pad(p.series, max(3, len(p.series.partition(".")[0])))
        p.ch_num = float(p.series)
        p.series = ""
    return p


def library(root):
    """{series folder: [file names]} for a library laid out one folder per series."""
    root = Path(root)
    out = {}
    for d in sorted(root.iterdir() if root.is_dir() else []):
        if not d.is_dir() or d.name.startswith("."):
            continue
        files = sorted(f.name for f in d.iterdir() if f.is_file() and f.suffix.lower() in FILE_EXT)
        if files:
            out[d.name] = files
    return out


# ── volumes -> chapters ───────────────────────────────────────────────────────
def sanitize_volumes(volumes):
    """Drop volume entries whose chapter number cannot be right.

    Volume N cannot end before chapter N, since each volume holds at least one
    chapter. MangaDex sometimes numbers a series' first volumes on another scale
    (0.03 to 0.14, say, the numbering of a prototype run), and mapping through
    those would report volume 4 as chapter 0.14. Dropping the entry leaves the
    volume unmapped instead of silently wrong.
    """
    clean, dropped = {}, []
    for key, chapter in (volumes or {}).items():
        try:
            v, c = int(key), float(chapter)
        except (TypeError, ValueError):
            continue
        if c < v:
            dropped.append(key)
        else:
            clean[str(v)] = c
    return clean, sorted(dropped, key=int)


def end_volume(parsed):
    """the volume a file finishes; an omnibus v01-03 finishes volume 3"""
    v = parsed.vol_num
    if v is None:
        return None
    return float(v[1]) if isinstance(v, tuple) else float(v)


def compute(files, volumes):
    """files: [(Parsed, isRead)] -> dict of what the library says was read

    Chapter-named and volume-named files are kept apart, because they are
    trustworthy to very different degrees: a chapter file states its own
    number, a volume file only states a number we have to translate.
    """
    out = {"chapter": 0.0, "volume": 0.0, "missing": set(),
           "modes": set(), "vol_files": 0, "max_vol": 0.0}
    for parsed, is_read in files:
        vol = end_volume(parsed)
        if vol is not None:
            out["vol_files"] += 1
            out["max_vol"] = max(out["max_vol"], vol)
        if not is_read:
            continue
        if parsed.ch_num is not None:
            out["chapter"] = max(out["chapter"], float(parsed.ch_num))
            out["modes"].add("chapter")
            continue
        if vol is None:
            continue
        out["modes"].add("volume")
        key = str(int(vol))
        if key in volumes:
            out["volume"] = max(out["volume"], float(volumes[key]))
        else:
            out["missing"].add(key)
    out["missing"] = sorted(out["missing"], key=lambda k: int(k))
    return out


def volume_map_is_reliable(volumes, vol_files, max_vol):
    """Does MangaDex's volume list actually describe this release?

    Three ways it does not:

    - MangaDex strips official chapters for many licensed series and leaves a
      single stub volume. Mapping "volume 2 read" through that stub yields
      chapter 1, which would then stick in the note forever, since progress
      is never lowered. Long-running licensed series often look like this.
    - Only a handful of scattered volumes are present, so most of the shelf
      has no mapping at all (v8 to v10 and nothing else, say).
    - The chapter numbers are on a different scale entirely (0.01, 0.02 and so
      on), so volume 4 "ends" at chapter 0.14. A volume cannot end before
      chapter N, so that is the check.
    """
    if not volumes:
        return False, "MangaDex lists no volumes"
    mapped = sorted(int(k) for k in volumes)
    if vol_files and len(mapped) < max(1, vol_files) * 0.6:
        return False, (f"MangaDex has {len(mapped)} volume(s), the library has "
                       f"{vol_files}")
    if vol_files and mapped[-1] < max(1, int(max_vol)) * 0.6:
        return False, (f"MangaDex stops at volume {mapped[-1]}, the library goes "
                       f"to v{int(max_vol)}")
    odd = [v for v in mapped if float(volumes[str(v)]) < v]
    if len(odd) > max(1, len(mapped) * 0.2):
        return False, (f"chapter numbers look like a different scale "
                       f"(volume {odd[0]} would end at chapter "
                       f"{float(volumes[str(odd[0])]):g})")
    previous, out_of_order = -1.0, 0
    for v in mapped:
        c = float(volumes[str(v)])
        out_of_order += c < previous
        previous = c
    if out_of_order:
        return False, f"volume-to-chapter numbers are not increasing ({out_of_order} step-backs)"
    return True, ""


# ── Komga ─────────────────────────────────────────────────────────────────────
def komga_read_paths(url, root, api_keys):
    """{library-relative path: when it was finished} for what Komga says is
    finished, across every account given (an ISO time, the latest any account
    has). -> (paths, problems), where problems is "" when all went well.

    Komga scopes read progress PER USER, so reading on an e-reader that syncs
    as its own limited account and reading in the web UI (signed in as the
    admin) land in different places. Each API key is asked separately and the
    results unioned, so it does not matter which account you happen to be
    reading as. One account failing does not discard what the others returned.
    Missing or unreachable Komga contributes nothing.
    """
    if not url or not api_keys:
        return {}, "not configured"
    all_paths, notes = {}, []
    for i, key in enumerate(api_keys, 1):
        paths, note = _komga_paths_for(url, root, key)
        for p, when in paths.items():
            all_paths[p] = max(all_paths.get(p, ""), when)
        if note:
            notes.append(f"account {i}: {note}")
    return all_paths, "; ".join(notes)


def _komga_paths_for(url, root, api_key):
    base = url.rstrip("/")
    root = (root or "/data/manga").rstrip("/") + "/"

    def get(path):
        req = urllib.request.Request(base + path,
                                     headers={"X-API-Key": api_key, "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    # Komga hands an ADMIN the full path in `url` but a plain user only the bare
    # filename, and the account that does the reading is often not an admin.
    # So the series folder is recovered from seriesId instead of parsed out of
    # the path, which also rules out two series sharing a filename.
    try:
        series = {}
        page = 0
        while True:
            data = get(f"/api/v1/series?size=500&page={page}")
            for s in data.get("content", []):
                series[s["id"]] = s["name"]
            if data.get("last", True):
                break
            page += 1

        paths, page = {}, 0
        while True:
            data = get(f"/api/v1/books?read_status=READ&size=500&page={page}")
            for book in data.get("content", []):
                raw = (book.get("url") or "").strip()
                if not raw:
                    continue
                when = str((book.get("readProgress") or {}).get("readDate") or "")
                if raw.startswith(root):          # admin key: full path
                    paths[raw[len(root):]] = when
                else:                             # plain user: filename only
                    folder = series.get(book.get("seriesId"))
                    if folder:
                        paths[f"{folder}/{raw.split('/')[-1]}"] = when
            if data.get("last", True):
                break
            page += 1
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError) as exc:
        return {}, f"unreachable ({exc})"
    return paths, ""


# ── MangaDex ──────────────────────────────────────────────────────────────────
def mdex(path, **params):
    url = f"{MANGADEX}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(2)
                continue
            raise
    return {}


def num(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None



def _link_id(links, key):
    m = re.search(r"\d+", str((links or {}).get(key) or ""))
    return m.group() if m else None


def mdex_mal_id(mangadex_id):
    """MangaDex's manga record carries every other site's id for the series."""
    data = mdex(f"/manga/{mangadex_id}")
    return _link_id(data.get("data", {}).get("attributes", {}).get("links"), "mal")


def resolve_mangadex(title):
    """Search MangaDex for a series by title.

    -> {"mangadexId", "malId", "title", "titles", "volumes"} or None, where
    `volumes` is {volume: its last chapter}. Only an entry that links to a
    catalogue (AniList or MAL) is taken, which skips fan works and stubs.
    Whether it is really the series asked for is the caller's job to check.
    """
    data = mdex("/manga", title=title, limit=5, **{"order[relevance]": "desc"})
    for entry in data.get("data", []):
        attrs = entry.get("attributes", {})
        links = attrs.get("links") or {}
        if num(links.get("al")) is None and not _link_id(links, "mal"):
            continue
        names = attrs.get("title", {})
        canonical = names.get("en") or next(iter(names.values()), title)
        alt = [v for d in attrs.get("altTitles") or [] for v in d.values()]
        time.sleep(MDEX_PAUSE)
        try:
            agg = mdex(f"/manga/{entry['id']}/aggregate",
                       **{"translatedLanguage[]": "en"}).get("volumes", {})
        except Exception:
            agg = {}
        # English uploads are stripped for many licensed series; the unfiltered
        # aggregate sometimes still carries the volume structure
        if len([v for v in agg if v != "none"]) < 2:
            time.sleep(MDEX_PAUSE)
            try:
                other = mdex(f"/manga/{entry['id']}/aggregate").get("volumes", {})
            except Exception:
                other = {}
            if len([v for v in other if v != "none"]) > len([v for v in agg if v != "none"]):
                agg = other
        volumes = {}
        for vol, block in (agg or {}).items():
            v = num(vol)
            if v is None:
                continue
            chapters = [c for c in (num(k) for k in block.get("chapters", {})) if c is not None]
            if chapters:
                volumes[str(int(v))] = max(chapters)
        return {"mangadexId": entry["id"], "malId": _link_id(links, "mal"),
                "title": canonical, "titles": [canonical] + list(names.values()) + alt,
                "volumes": volumes}
    return None
