#!/usr/bin/env python3
"""
media_meta.py -- MAL id -> anime/manga metadata, with a fallback.

Used by jellyfin-sync.py (anime) and manga-sync.py (manga) when they have to
BUILD a note. Notes are keyed on MyAnimeList ids, and Jikan (a MAL scraper) is
the source the Media DB plugin itself uses, so it goes first. But Jikan is one
person's server in front of a site that is itself often down: it answers 504
("Jikan failed to connect to MyAnimeList") when MAL is down, and it has gone
unreachable for weeks at a time. Without a fallback, every title that needs it
sits in "deferred" for as long as that lasts. So when Jikan fails this asks
AniList, which carries the MAL id on every record (`Media(idMal: ...)`).

The AniList answer is reshaped into Jikan's JSON, so the callers'
`fields_from_jikan` works unchanged and there is one code path to trust rather
than two.

WHAT THE FALLBACK DELIBERATELY DOES NOT FILL IN
-----------------------------------------------
`score`. MAL's rating and AniList's are different populations, and a note whose
`dataSource` says MALAPI should not quietly carry AniList's number. The field is
left blank, which is what the OMDb path already does when it has no rating. The
note's `id` and `url` are still the MAL ones, because that is what every sync
matches on.

A WRONG ID IS WORSE THAN NO NOTE
--------------------------------
Jellyfin's anime plugins misidentify things: a season can carry the MAL and
AniList ids of a different show whose name merely looks similar. Fetching
metadata for a wrong id succeeds cheerfully and produces a perfectly formed
note for the wrong show. `titles_agree` is the guard: callers check the record
against the name they asked for and refuse on a mismatch.
"""

import html
import json
import re
import urllib.error
import urllib.request
from difflib import SequenceMatcher

from vault_notes import norm_title

UA = "obsidian-media-sync/1.0 (self-hosted; https://github.com/franz-rosenzweig/obsidian-media-sync)"
JIKAN = "https://api.jikan.moe/v4"
ANILIST = "https://graphql.anilist.co"

# Once Jikan has failed in this process, stop asking it. A dead host costs a
# full timeout per attempt, and a run with several titles to build would
# otherwise spend minutes waiting on a service it already knows is down.
_jikan_down = False

QUERY = """
query ($id: Int, $type: MediaType) {
  Media(idMal: $id, type: $type) {
    idMal format status description(asHtml: false)
    title { romaji english native } synonyms
    startDate { year month day } endDate { year month day }
    seasonYear episodes duration chapters volumes genres
    coverImage { extraLarge large }
    studios(isMain: true) { nodes { name } }
    staff(perPage: 6, sort: RELEVANCE) { edges { role node { name { full } } } }
  }
}
"""

# AniList statuses -> the wording MAL (and so Jikan) uses, because the note
# templates and `airing` flags are keyed on MAL's strings.
STATUS = {
    "anime": {"FINISHED": "Finished Airing", "RELEASING": "Currently Airing",
              "NOT_YET_RELEASED": "Not yet aired", "CANCELLED": "Finished Airing",
              "HIATUS": "On Hiatus"},
    "manga": {"FINISHED": "Finished", "RELEASING": "Publishing",
              "NOT_YET_RELEASED": "Not yet published", "CANCELLED": "Discontinued",
              "HIATUS": "On Hiatus"},
}


def _get_json(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def jikan(kind, mal_id, log):
    """-> Jikan's `data` dict, or None. Never raises."""
    global _jikan_down
    if _jikan_down:
        return None
    req = urllib.request.Request(f"{JIKAN}/{kind}/{mal_id}", headers={"User-Agent": UA})
    try:
        return _get_json(req, 15).get("data")
    except urllib.error.HTTPError as exc:
        log(f"jikan {kind} {mal_id}: HTTP {exc.code}")
        if exc.code != 404:  # 404 is "no such id", not "Jikan is down"
            _jikan_down = True
    except Exception as exc:
        log(f"jikan {kind} {mal_id}: {exc}")
        _jikan_down = True
    return None


def anilist(kind, mal_id, log):
    """-> the raw AniList Media dict for a MAL id, or None. Never raises."""
    body = json.dumps({"query": QUERY, "variables": {"id": int(mal_id), "type": kind.upper()}}).encode()
    req = urllib.request.Request(ANILIST, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": UA})
    try:
        payload = _get_json(req, 20)
    except urllib.error.HTTPError as exc:
        log(f"anilist {kind} {mal_id}: HTTP {exc.code}")  # 404 = AniList lacks that id
        return None
    except Exception as exc:
        log(f"anilist {kind} {mal_id}: {exc}")
        return None
    return (payload.get("data") or {}).get("Media")


# ── reshaping AniList into Jikan's JSON ───────────────────────────────────────
def _date(d):
    y, m, day = (d or {}).get("year"), (d or {}).get("month"), (d or {}).get("day")
    if not y:
        return None
    return f"{y:04d}-{m:02d}-{day:02d}" if (m and day) else f"{y:04d}"


def _plain(text):
    """AniList descriptions carry stray HTML and ~!spoiler!~ blocks."""
    text = re.sub(r"~!.*?!~", "", text or "", flags=re.S)  # drop spoilers, not just the markers
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(text)).strip()


def _duration(minutes, media_format):
    if not minutes:
        return None
    if media_format == "MOVIE":
        h, m = divmod(int(minutes), 60)
        return f"{h} hr {m} min" if h else f"{m} min"
    return f"{int(minutes)} min per ep"


def as_jikan(media, kind):
    titles = media.get("title") or {}
    romaji, english, native = titles.get("romaji"), titles.get("english"), titles.get("native")
    seen, alt = set(), []
    for t in [romaji, english, native] + list(media.get("synonyms") or []):
        if t and t not in seen:
            seen.add(t)
            alt.append({"title": t})
    span = {"from": _date(media.get("startDate")), "to": _date(media.get("endDate"))}
    cover = media.get("coverImage") or {}
    # AniList's staff list is everyone who touched the book: assistants,
    # editors, and a translator per language. Only the people who made it.
    authors, got = [], set()
    for edge in (media.get("staff") or {}).get("edges") or []:
        name = ((edge.get("node") or {}).get("name") or {}).get("full")
        if name and name not in got and re.search(r"story|art|original", edge.get("role") or "", re.I):
            got.add(name)
            authors.append({"name": name})
    mal_id = media.get("idMal")
    return {
        "mal_id": mal_id,
        "url": f"https://myanimelist.net/{kind}/{mal_id}",
        "title": romaji or english or native,
        "title_english": english,
        "titles": alt,
        "year": media.get("seasonYear") or (media.get("startDate") or {}).get("year"),
        "episodes": media.get("episodes"),
        "chapters": media.get("chapters"),
        "volumes": media.get("volumes"),
        "duration": _duration(media.get("duration"), media.get("format")),
        "status": STATUS[kind].get(media.get("status"), ""),
        "aired": span,
        "published": span,
        "synopsis": _plain(media.get("description")),
        "images": {"jpg": {"large_image_url": cover.get("extraLarge") or cover.get("large") or ""}},
        "score": None,
        "genres": [{"name": g} for g in media.get("genres") or []],
        "studios": [{"name": n["name"]} for n in (media.get("studios") or {}).get("nodes") or [] if n.get("name")],
        "authors": authors,
    }


# ── public ────────────────────────────────────────────────────────────────────
def mal_metadata(kind, mal_id, log=lambda msg: None):
    """kind is "anime" or "manga". -> (Jikan-shaped dict, "jikan"|"anilist"),
    or (None, None) when neither knows the id right now."""
    data = jikan(kind, mal_id, log)
    if data:
        return data, "jikan"
    media = anilist(kind, mal_id, log)
    if media:
        return as_jikan(media, kind), "anilist"
    return None, None


def titles_agree(wanted, record, threshold=0.6):
    """Is `record` (Jikan-shaped) plausibly the thing called `wanted`?

    Deliberately lenient: it only has to catch one show arriving under another
    show's id, not adjudicate sequels. A false refusal costs one
    note the user is told about by name; a false accept writes the wrong show.
    """
    w = norm_title(wanted)
    if not w:
        return True  # nothing to compare against: do not block on it
    candidates = [record.get("title"), record.get("title_english")]
    candidates += [t.get("title") for t in record.get("titles") or []]
    for c in candidates:
        n = norm_title(c)
        if not n:
            continue
        if n == w or (len(w) >= 4 and len(n) >= 4 and (w in n or n in w)):
            return True
        if SequenceMatcher(None, w, n).ratio() >= threshold:
            return True
    return False
