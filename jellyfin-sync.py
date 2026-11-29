#!/usr/bin/env python3
"""
jellyfin-sync.py
One-way sync: Jellyfin playback state -> movie and series notes.

WHY ONE-WAY, AND WHY MONOTONIC
------------------------------
Jellyfin knows what played on this server. It does NOT know about the cinema,
a friend's Netflix, or a plane. So a plain mirror would take a note you marked
`watched: true` by hand and set it back to false on the next run.

So this script only ever ADVANCES state:

    watched   false -> true     yes, when Jellyfin has played it
              true  -> false    NEVER
    consuming false -> true     yes, when Jellyfin has partial progress
              true  -> false    only when the thing becomes fully watched
    anything            no Jellyfin activity at all -> note is not touched

There is no baseline file and no conflict detection, because there is no
direction in which the vault can lose. The worst case is a note that says
watched when Jellyfin merely got close enough (>90% = Played, Jellyfin's own
threshold), and that is a judgement you already accept by using Jellyfin.

FIELDS THIS SCRIPT OWNS (names can be changed in [jellyfin.keys])
-----------------------------------------------------------------
    watched          bool
    consuming        bool
    lastWatched      YYYY-MM-DD
    episodesWatched  int          (series only, high-water mark)
    episodesTotal    int          (series only)
    status           to-watch / watching / watched -- ONLY on notes that already
                     carry the key. The Media DB templates emit it, so every
                     generated note has one and would otherwise sit at
                     "to-watch" forever; older notes without it never grow it.
                     The matching **Status:** line in the body is written once,
                     at creation, and then left alone like the rest of the body.

Everything else -- personalRating, rating, plot, image, tags, the body, the
Notes section -- is off limits. The added keys are only written to notes that
actually have Jellyfin activity, so every other note stays untouched.

MATCHING
--------
Notes are found by WALKING THE VAULT for `type: movie` / `type: series` in the
frontmatter, not by looking in one folder -- notes get refiled.

    OMDbAPI notes   id: tt1234567   <- Jellyfin ProviderIds.Imdb
    MALAPI notes    id: 31646       <- Jellyfin ProviderIds.MyAnimeList
    Jellyfin notes  id: <item id>   <- the Jellyfin item's own id (for things
                                       with no IMDb or MAL entry; make the note
                                       by hand once and it is kept up to date)
    fallback        normalised title + year, then unique title alone

Anime needs the MAL path because Jellyfin merges seasons into one series while
MAL splits them: one Jellyfin series can carry the season-level MAL ids of
"Show" and "Show 2nd Season", which are two notes. Episodes are therefore
aggregated PER SEASON for MAL-matched notes and per series otherwise.

CREATING NOTES
--------------
Watched something with no note? The note is built from Media DB-style templates
(the vault's own, if the Media DB plugin is set up, else templates/ here) using
the same sources the plugin uses -- OMDb for live action, Jikan/MAL for anime
-- so a generated note is shaped like a plugin-generated one. Jikan goes down
often (504s from MAL); a failed lookup is skipped and retried next run, never
written half-empty.

Usage:
    jellyfin-sync.py [--config PATH] [--dry-run] [--no-create] [--max-writes N]
                     [--max-creates N] [--user NAME] [--explain TITLE]
                     [--quiet] [--no-notify] [--verbose]
"""

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vault_notes import Note as VaultNote  # noqa: E402
from vault_notes import (  # noqa: E402
    add_config_arg, first_year, index_vault, load_config, load_state, make_logger, na,
    norm_title, note_filename, notify, rel, render_template, save_state, split_note,
    stamp_created_tag, write_fm, mark_stuck_alerted, update_stuck, DEFER_ALERT_AFTER,
)
from media_meta import mal_metadata, titles_agree  # noqa: E402

log = make_logger("jellyfin-sync")

SECTION = "jellyfin"
STATE_NAME = "jellyfin-sync"
DEFAULT_URL = "http://localhost:8096"

# The frontmatter keys this script owns. Logical name -> name in the note;
# [jellyfin.keys] in the config renames them.
DEFAULT_KEYS = {k: k for k in
                ("watched", "consuming", "status", "lastWatched", "episodesWatched", "episodesTotal")}
K = dict(DEFAULT_KEYS)

# Path prefixes as Jellyfin sees them. Empty = every movie / every series.
MOVIE_PATHS, SERIES_PATHS, ANIME_PATHS = (), (), ()


def under(path, prefixes):
    return not prefixes or (path or "").startswith(prefixes)


def is_anime(path):
    return bool(ANIME_PATHS) and (path or "").startswith(ANIME_PATHS)


# ── Small helpers ─────────────────────────────────────────────────────────────
def ticks_to_date(ticks_iso):
    """Jellyfin hands back ISO-8601 UTC; the vault wants a local YYYY-MM-DD."""
    if not ticks_iso:
        return ""
    s = str(ticks_iso).replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # trim >6 fractional digits
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return str(ticks_iso)[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        local = dt.astimezone()
    except (OverflowError, OSError, ValueError):
        return ""
    # Jellyfin hands back 0001-01-01 for "never" and the odd 9999 sentinel.
    if not 1900 <= local.year <= datetime.now().year + 1:
        return ""
    return local.strftime("%Y-%m-%d")


# ── Jellyfin ──────────────────────────────────────────────────────────────────
class Jellyfin:
    def __init__(self, base, key):
        self.base = base.rstrip("/")
        self.key = key

    def get(self, path, **params):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url, headers={"Authorization": f"MediaBrowser Token={self.key}"}
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)

    def user_id(self, name):
        for u in self.get("/Users"):
            if u.get("Name", "").lower() == name.lower():
                return u["Id"]
        raise SystemExit(f"jellyfin-sync: no such Jellyfin user {name!r}")

    def items(self, uid, types, fields, limit=50000):
        return self.get(
            f"/Users/{uid}/Items",
            Recursive="true",
            IncludeItemTypes=types,
            Fields=fields,
            Limit=limit,
        ).get("Items", [])


# ── Matching Jellyfin items to vault notes ────────────────────────────────────
def build_lookups(notes):
    by_imdb, by_mal, by_ty, by_t, by_jf = {}, {}, {}, {}, {}
    for n in notes:
        if n.ident.startswith("tt"):
            by_imdb.setdefault(n.ident, n)
        elif n.ident.isdigit() and n.source.upper() == "MALAPI":
            by_mal.setdefault(n.ident, n)
        elif n.ident and n.source.lower() == "jellyfin":
            by_jf.setdefault(n.ident, n)
        nt = norm_title(n.title)
        if nt:
            by_ty.setdefault((n.kind, nt, n.year), n)
            by_t.setdefault((n.kind, nt), []).append(n)
        en = norm_title(n.fm.get("englishTitle"))
        if en and en != nt:
            by_ty.setdefault((n.kind, en, n.year), n)
            by_t.setdefault((n.kind, en), []).append(n)
    return by_imdb, by_mal, by_ty, by_t, by_jf


def match_note(kind, title, year, ids, lk):
    """-> (Note|None, how). ids is Jellyfin's ProviderIds dict plus "Jellyfin",
    the item's own id."""
    by_imdb, by_mal, by_ty, by_t, by_jf = lk
    jf = str(ids.get("Jellyfin") or "")
    if jf and jf in by_jf:
        return by_jf[jf], "jellyfin"
    mal = str(ids.get("MyAnimeList") or "")
    if mal and mal in by_mal:
        return by_mal[mal], "mal"
    imdb = str(ids.get("Imdb") or "")
    if imdb and imdb in by_imdb:
        n = by_imdb[imdb]
        if n.kind == kind:
            return n, "imdb"
    nt = norm_title(title)
    if nt:
        hit = by_ty.get((kind, nt, first_year(year)))
        if hit:
            return hit, "title+year"
        cands = by_t.get((kind, nt), [])
        if len(cands) == 1:
            return cands[0], "title"
    return None, ""


# ── Frontmatter writing ───────────────────────────────────────────────────────
# Anchor order decides where a newly added key lands, so the block stays
# readable instead of growing a random tail.
def key_order():
    return [K[k] for k in ("watched", "consuming", "status", "lastWatched",
                           "episodesWatched", "episodesTotal")]


def status_for(watched, consuming):
    return "watched" if watched else ("watching" if consuming else "to-watch")


def apply_updates(note, desired, dry_run):
    """Monotonic merge. `desired` uses the logical key names.
    -> dict of keys actually changed, by their names in the note."""
    fm = note.fm
    changes = {}
    W, C, S = K["watched"], K["consuming"], K["status"]

    if desired.get("watched") and not fm.get(W):
        changes[W] = True
    # consuming may only be cleared by completion, never by absence of data
    want_consuming = desired.get("consuming")
    # `watched` is terminal. A library holding 10 of a season's 25 episodes must
    # not reopen a show as in-progress just because Jellyfin can only see ten.
    already_watched = bool(fm.get(W)) or changes.get(W)
    if want_consuming is True and not fm.get(C) and not already_watched:
        changes[C] = True
    elif want_consuming is False and fm.get(C):
        changes[C] = False

    # Only ever maintained, never introduced.
    if S in fm:
        want = status_for(bool(fm.get(W)) or changes.get(W),
                          changes.get(C, fm.get(C)))
        if str(fm.get(S) or "").strip() != want:
            changes[S] = want

    logical = ("lastWatched",) if note.kind == "movie" else ("lastWatched", "episodesWatched", "episodesTotal")
    for name in logical:
        key = K[name]
        val = desired.get(name)
        if val in (None, ""):
            continue

        # episodesWatched is a high-water mark, not a reading off Jellyfin.
        # Jellyfin under-counts in two ordinary ways -- the library holds only
        # part of a season, or episodes were watched somewhere else entirely --
        # and letting it write the lower number turns "I am 30 in" back into
        # "I am 24 in". episodesTotal is deliberately NOT protected: it is a
        # fact about what is on the server, and that can legitimately shrink.
        if name == "episodesWatched":
            try:
                have = float(fm.get(key) or 0)
            except (TypeError, ValueError):
                have = 0.0
            if float(val) <= have:
                continue

        if str(fm.get(key, "")) != str(val):
            changes[key] = val

    if not changes or dry_run:
        return changes

    if not write_fm(note, changes, key_order()):
        log(f"skipped (no frontmatter): {note.path}")
        return {}
    return changes


# ── Metadata for new notes ────────────────────────────────────────────────────
def http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "obsidian-media-sync/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def omdb_fetch(imdb_id, api_key):
    if not (imdb_id and api_key):
        return None
    url = f"https://www.omdbapi.com/?apikey={api_key}&i={imdb_id}&plot=short"
    try:
        data = http_json(url)
    except Exception as exc:
        log(f"omdb {imdb_id}: {type(exc).__name__}: {str(exc).replace(api_key, '***')}")
        return None
    return data if data.get("Response") == "True" else None


def omdb_date(released):
    try:
        return datetime.strptime(str(released), "%d %b %Y").strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


def fields_from_omdb(d, kind):
    year = na(d.get("Year"))
    f = {
        "subType": "",
        "title": na(d.get("Title")),
        "englishTitle": na(d.get("Title")),
        "year": year,
        "dataSource": "OMDbAPI",
        "url": f"https://www.imdb.com/title/{na(d.get('imdbID'))}/",
        "id": na(d.get("imdbID")),
        "duration": na(d.get("Runtime")),
        "premiere": omdb_date(d.get("Released")),
        "image": na(d.get("Poster")),
        "studio": na(d.get("Production")) or "N/A",
        "onlineRating": na(d.get("imdbRating")),
        "plot": na(d.get("Plot")),
        "director": [s.strip() for s in na(d.get("Director")).split(",") if s.strip()],
        "writer": [s.strip() for s in na(d.get("Writer")).split(",") if s.strip()],
        "actors": [s.strip() for s in na(d.get("Actors")).split(",") if s.strip()],
        "genres": [s.strip() for s in na(d.get("Genre")).split(",") if s.strip()],
        "streamingServices": [],
        "anime": "false",
    }
    if kind == "series":
        f["airedFrom"] = f["premiere"] or ""
        f["airing"] = "true" if year.endswith(("-", "–")) else "false"
        f["airedTo"] = "unknown" if f["airing"] == "true" else first_year(year.split("–")[-1])
        f["episodes"] = ""
        f["studio"] = [f["studio"]] if f["studio"] else []
    return f


def fields_from_jikan(d, kind):
    aired = d.get("aired") or {}
    prop = (aired.get("prop") or {}).get("from") or {}
    frm = str(aired.get("from") or "")[:10]
    to = str(aired.get("to") or "")[:10]
    year = str(d.get("year") or prop.get("year") or first_year(frm) or "")
    mal_id = str(d.get("mal_id") or "")
    f = {
        "subType": "movie" if kind == "movie" else "series",
        "title": na(d.get("title")),
        "englishTitle": na(d.get("title_english")) or na(d.get("title")),
        "year": year,
        "dataSource": "MALAPI",
        "url": na(d.get("url")) or f"https://myanimelist.net/anime/{mal_id}",
        "id": mal_id,
        "duration": na(d.get("duration")),
        "premiere": frm,
        "image": ((d.get("images") or {}).get("jpg") or {}).get("large_image_url") or "",
        "onlineRating": str(d.get("score") or ""),
        "plot": na(d.get("synopsis")),
        "director": [],
        "writer": [],
        "actors": [],
        "genres": [g.get("name") for g in (d.get("genres") or []) if g.get("name")],
        "streamingServices": [],
        "studio": [s.get("name") for s in (d.get("studios") or []) if s.get("name")],
        "anime": "true",
    }
    if kind == "movie":
        f["studio"] = ", ".join(f["studio"]) or "N/A"
    else:
        f["airedFrom"] = frm
        f["airedTo"] = to or "unknown"
        f["airing"] = "true" if str(d.get("status", "")).lower().startswith("currently") else "false"
        f["episodes"] = str(d.get("episodes") or "")
    return f


def create_note(fields, folder, template_path, name_template, dry_run, status="to-watch"):
    """Build a note in the Media DB shape. -> Path or None."""
    target = folder / note_filename(name_template, fields)
    if target.exists():
        return None
    text = render_template(template_path.read_text(errors="replace"), fields)

    # The templates hard-code "to-watch" in both places. A note created because
    # Jellyfin says it was watched must not be born contradicting itself.
    if status != "to-watch":
        text = re.sub(rf"^{re.escape(K['status'])}:.*$", f"{K['status']}: {status}", text,
                      count=1, flags=re.M)
        text = re.sub(r"^(\*\*Status:\*\*)\s*to-watch\s*$", rf"\1 {status}", text, count=1, flags=re.M)

    # anime: true / categories are template constants; correct them for MAL notes
    if fields.get("anime") == "true":
        text = re.sub(r"^anime:.*$", "anime: true", text, count=1, flags=re.M)

    text = stamp_created_tag(text)

    if dry_run:
        return target
    folder.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


# ── Watch-state assembly ──────────────────────────────────────────────────────
def with_jf(it):
    """ProviderIds plus the item's own Jellyfin id, the only id some items have."""
    ids = dict(it.get("ProviderIds") or {})
    ids["Jellyfin"] = it.get("Id")
    return ids


def collect_targets(jf, uid, verbose=False):
    """-> list of dicts describing everything Jellyfin has watch data for."""
    movies = jf.items(uid, "Movie", "ProviderIds,UserData,ProductionYear,Path,Overview")
    series = jf.items(uid, "Series", "ProviderIds,UserData,ProductionYear,Path,Overview")
    seasons = jf.items(uid, "Season", "ProviderIds,UserData,IndexNumber")
    episodes = jf.items(uid, "Episode", "UserData,SeriesId,SeasonId")
    if verbose:
        print(f"  jellyfin: {len(movies)} movies, {len(series)} series, "
              f"{len(seasons)} seasons, {len(episodes)} episodes")

    by_series, by_season = {}, {}
    for ep in episodes:
        ud = ep.get("UserData") or {}
        played = bool(ud.get("Played"))
        last = ud.get("LastPlayedDate")
        for bucket, key in ((by_series, ep.get("SeriesId")), (by_season, ep.get("SeasonId"))):
            if not key:
                continue
            agg = bucket.setdefault(key, {"total": 0, "watched": 0, "last": None})
            agg["total"] += 1
            if played:
                agg["watched"] += 1
            if last and (agg["last"] is None or last > agg["last"]):
                agg["last"] = last

    targets = []

    for it in movies:
        path = it.get("Path") or ""
        if not under(path, MOVIE_PATHS):
            continue
        ud = it.get("UserData") or {}
        played = bool(ud.get("Played"))
        pos = ud.get("PlaybackPositionTicks") or 0
        if not played and not pos:
            continue
        targets.append({
            "kind": "movie",
            "level": "movie",
            "name": it.get("Name"),
            "year": it.get("ProductionYear"),
            "ids": with_jf(it),
            "anime": is_anime(path),
            "watched": played,
            "consuming": bool(pos) and not played,
            "last": ud.get("LastPlayedDate"),
        })

    seasons_by_series = {}
    for s in seasons:
        seasons_by_series.setdefault(s.get("SeriesId"), []).append(s)

    for it in series:
        path = it.get("Path") or ""
        if not under(path, SERIES_PATHS):
            continue
        sid = it.get("Id")
        anime = is_anime(path)
        mal_seasons = [s for s in seasons_by_series.get(sid, [])
                       if (s.get("ProviderIds") or {}).get("MyAnimeList")]

        # Anime: one target per MAL-identified season, because the vault splits
        # what Jellyfin merges.
        for s in mal_seasons:
            agg = by_season.get(s.get("Id"))
            if not agg or not agg["watched"]:
                continue
            targets.append({
                "kind": "series",
                "level": "season",
                "name": f"{it.get('Name')} / {s.get('Name')}",
                "year": it.get("ProductionYear"),
                "ids": s.get("ProviderIds") or {},
                "anime": anime,
                "watched": agg["watched"] == agg["total"],
                "consuming": 0 < agg["watched"] < agg["total"],
                "last": agg["last"],
                "eps_watched": agg["watched"],
                "eps_total": agg["total"],
            })

        agg = by_series.get(sid)
        # A show counts once an episode is played through.
        if not agg or not agg["watched"]:
            continue
        targets.append({
            "kind": "series",
            "level": "series",
            # A series whose seasons already carry MAL ids is fully represented
            # by those season targets. Keeping it as a creation candidate would
            # make a second note for the same show (a one-season show and its
            # one season are one thing, not two).
            "redundant": bool(mal_seasons),
            "name": it.get("Name"),
            "year": it.get("ProductionYear"),
            "ids": with_jf(it),
            "anime": anime,
            "watched": agg["watched"] == agg["total"],
            "consuming": 0 < agg["watched"] < agg["total"],
            "last": agg["last"],
            "eps_watched": agg["watched"],
            "eps_total": agg["total"],
        })

    return targets


def desired_for(t):
    d = {"watched": t["watched"], "consuming": t["consuming"],
         "lastWatched": ticks_to_date(t.get("last"))}
    if t["kind"] == "series":
        d["episodesWatched"] = t.get("eps_watched")
        d["episodesTotal"] = t.get("eps_total")
    return d


# ── Choosing between targets that land on the same note ───────────────────────
# Jellyfin's anime metadata is noisy in two ways that both produce collisions:
#
#   * a series AND its seasons can carry the same MyAnimeList id, so a MAL note
#     matches both the season (correct: MAL entries are per season) and the
#     whole-series rollup (wrong: that sums every season);
#   * one MAL id gets stamped on several season folders: a 12-episode first
#     season's id can sit on three Jellyfin seasons of 12, 4 and 2 episodes, or
#     a 13-episode season's id on both a 26-episode and a 13-episode season.
#
# So: season beats series, then how confidently we matched, then -- the tie
# breaker that actually settles the two cases above -- whether the season's
# episode count agrees with the `episodes:` MAL itself put in the note.
HOW_RANK = {"jellyfin": 3, "mal": 3, "imdb": 2, "title+year": 1, "title": 0}
LEVEL_RANK = {"season": 2, "movie": 1, "series": 0}


def note_episode_count(note):
    m = re.search(r"\d+", str(note.fm.get("episodes") or ""))
    return int(m.group()) if m else None


def pick_best(targets_for_note, note):
    want = note_episode_count(note)

    def score(t):
        # Closeness to the count MAL/OMDb put in the note comes first: it is the
        # only signal that knows a 26-episode folder is not the 13-episode
        # season, and a 12-episode folder is season 1 rather than its 4-episode
        # OVA sibling.
        near = -abs((t.get("eps_total") or 0) - want) if want else 0
        return (near, LEVEL_RANK.get(t.get("level"), 0), HOW_RANK.get(t["how"], 0),
                t.get("eps_watched") or 0)

    return max(targets_for_note, key=score)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    global MOVIE_PATHS, SERIES_PATHS, ANIME_PATHS
    ap = argparse.ArgumentParser(description="Sync Jellyfin watch state into the vault")
    add_config_arg(ap)
    ap.add_argument("--dry-run", action="store_true", help="report, change nothing")
    ap.add_argument("--no-create", action="store_true", help="never create missing notes")
    ap.add_argument("--max-writes", type=int, default=None, help="cap note updates per run (default 400)")
    ap.add_argument("--max-creates", type=int, default=None, help="cap note creations per run (default 25)")
    ap.add_argument("--user", default=None, help="Jellyfin username")
    ap.add_argument("--explain", metavar="TITLE", help="show how one title resolves, change nothing")
    ap.add_argument("--quiet", action="store_true", help="summary only, no per-item stdout")
    ap.add_argument("--no-notify", action="store_true", help="never send a notification")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    K.update(cfg.keys(SECTION, DEFAULT_KEYS))
    key = cfg.secret(SECTION, "api_key", "JELLYFIN_API_KEY")
    if not key:
        sys.exit("jellyfin-sync: no Jellyfin API key (JELLYFIN_API_KEY, or api_key in [jellyfin])")
    base = cfg.secret(SECTION, "url", "JELLYFIN_URL") or DEFAULT_URL
    username = args.user or cfg.secret(SECTION, "user", "JELLYFIN_USER")
    if not username:
        sys.exit("jellyfin-sync: no Jellyfin user (user in [jellyfin], JELLYFIN_USER, or --user)")
    MOVIE_PATHS = tuple(cfg.get(SECTION, "movie_paths") or ())
    SERIES_PATHS = tuple(cfg.get(SECTION, "series_paths") or ())
    ANIME_PATHS = tuple(cfg.get(SECTION, "anime_paths") or ())
    max_writes = args.max_writes if args.max_writes is not None else int(cfg.get(SECTION, "max_writes", 400))
    max_creates = args.max_creates if args.max_creates is not None else int(cfg.get(SECTION, "max_creates", 25))

    # If the Media DB plugin already holds an OMDb key, reuse it rather than
    # asking for a second one.
    omdb_key = cfg.secret(SECTION, "omdb_api_key", "OMDB_API_KEY") or cfg.mediadb().get("OMDbKey", "")
    folders, templates, names = {}, {}, {}
    folders["movie"], templates["movie"], names["movie"] = cfg.new_notes(
        SECTION, "movie", "Reference/movies", "Movie.md", "{{ title }} ({{ year }})", prefix="movie_")
    folders["series"], templates["series"], names["series"] = cfg.new_notes(
        SECTION, "series", "Reference/series", "Show.md", "{{ title }} ({{ year }})", prefix="series_")

    jf = Jellyfin(base, key)
    state = load_state(STATE_NAME, {"reported_unmatched": [], "created": [], "last_run": None})

    try:
        uid = jf.user_id(username)
    except SystemExit:
        raise
    except Exception as exc:
        log(f"jellyfin unreachable: {exc}")
        sys.exit(f"jellyfin-sync: cannot reach Jellyfin at {base}: {exc}")

    targets = collect_targets(jf, uid, args.verbose)
    notes = index_vault(("movie", "series"), args.verbose)
    lk = build_lookups(notes)

    if args.explain:
        want = norm_title(args.explain)
        hits = [t for t in targets if want in norm_title(t["name"])]
        if not hits:
            print(f"no Jellyfin watch activity matching {args.explain!r}")
            return
        for t in hits:
            note, how = match_note(t["kind"], t["name"].split(" / ")[0], t["year"], t["ids"], lk)
            print(f"\n{t['name']}  [{t['kind']}{', anime' if t['anime'] else ''}]")
            print(f"  jellyfin : watched={t['watched']} consuming={t['consuming']} "
                  f"eps={t.get('eps_watched')}/{t.get('eps_total')} last={ticks_to_date(t.get('last'))}")
            print(f"  ids      : {t['ids']}")
            if note:
                print(f"  note     : {rel(note.path)}  (matched by {how})")
                print(f"  now      : {K['watched']}={note.fm.get(K['watched'])} "
                      f"{K['consuming']}={note.fm.get(K['consuming'])}")
                print(f"  would set: {ap_preview(note, desired_for(t))}")
            else:
                print("  note     : NONE — would be created")
        return

    updated, created, unmatched, skipped_meta, capped = [], [], [], [], []
    mismatched, via = [], {}
    writes = 0

    groups = {}
    for t in targets:
        note, how = match_note(t["kind"], t["name"].split(" / ")[0], t["year"], t["ids"], lk)
        if note is None:
            if not t.get("redundant"):
                unmatched.append(t)
            continue
        t["how"] = how
        groups.setdefault(note.path, (note, []))[1].append(t)

    for note, group in groups.values():
        if writes >= max_writes:
            break
        best = pick_best(group, note)
        desired = desired_for(best)

        # A partial library must not read as a finished show. Watching all 10
        # episodes Jellyfin holds of a 25-episode season is not "watched" -- and
        # because this sync never writes `watched: false`, demoting it here just
        # means the claim is withheld, never that an existing true is undone.
        want = note_episode_count(note)
        if (best["kind"] == "series" and desired.get("watched") and want
                and (best.get("eps_total") or 0) < want):
            desired["watched"] = False
            desired["consuming"] = True

        # The denominator is the season's real episode count, not how many
        # files happen to be on the server. A season folder holding 10 of the
        # season's 25 episodes, reported as 10/10, reads as a finished show
        # rather than a part-stocked shelf. MAL/OMDb already put the true count
        # in the note; fall back to the library only when they did not know it
        # either (OMDb reports "0" for most series).
        # ...but only when it can actually BE the denominator. Where the note's
        # count is smaller than what was watched, the two are counting different
        # things (MAL's "part 1" of a season says 12 while Jellyfin's season
        # holds 25 and 17 are watched), and taking 12 there would render 17/17,
        # i.e. "finished", which is worse than the library count it replaced.
        if best["kind"] == "series" and want and want >= (desired.get("episodesWatched") or 0):
            desired["episodesTotal"] = want

        changes = apply_updates(note, desired, args.dry_run)
        if changes:
            writes += 1
            updated.append((note, changes, best["how"]))

    # ── create notes for what has no home yet ────────────────────────────────
    if not args.no_create:
        for t in unmatched[:]:
            if len(created) >= max_creates:
                capped.append(t)
                continue
            ids = t["ids"]
            mal, imdb = str(ids.get("MyAnimeList") or ""), str(ids.get("Imdb") or "")
            status = status_for(t["watched"], t["consuming"])
            fields, source = None, None
            # Only a lookup that was tried and failed is "deferred" (retried,
            # and alerted on once it is stuck). An item with no id to look up,
            # or an IMDb id but no OMDb key, stays plain "unmatched": no amount
            # of retrying will build that note.
            attempted = False
            if t["anime"] and mal:
                attempted = True
                d, source = mal_metadata("anime", mal, log)
                time.sleep(1.1)  # Jikan: 3 req/s, 60/min; AniList: 90/min -- stay well under
                # Right shape, wrong show: Jellyfin's anime plugins misfile
                # things, and fetching metadata for a bad id works perfectly.
                # Skip the title outright (no OMDb fallthrough: the other ids on
                # that item are suspect too).
                if d and not titles_agree(t["name"].split(" / ")[0], d):
                    mismatched.append((t, d.get("title") or "?"))
                    log(f"id mismatch: {t['name']!r} has MAL {mal} = {d.get('title')!r}; not creating")
                    continue
                if d:
                    fields = fields_from_jikan(d, t["kind"])
            if fields is None and imdb and omdb_key:
                attempted = True
                d = omdb_fetch(imdb, omdb_key)
                if d:
                    fields, source = fields_from_omdb(d, t["kind"]), "omdb"
            if fields is None or not fields.get("title"):
                if attempted:
                    skipped_meta.append(t)
                continue
            if t["kind"] == "series" and t.get("eps_total"):
                fields["episodes"] = str(t["eps_total"])
            path = create_note(fields, folders[t["kind"]], templates[t["kind"]], names[t["kind"]],
                               args.dry_run, status)
            if path is None:
                continue
            created.append((path, t))
            via[path] = source
            log(f"created {path.name} from {source}")
            unmatched.remove(t)
            if not args.dry_run:
                _, fm, _ = split_note(path.read_text(errors="replace"))
                apply_updates(VaultNote(path, fm), desired_for(t), False)

    # ── report ───────────────────────────────────────────────────────────────
    if args.verbose or not args.quiet:
        for note, changes, how in updated:
            print(f"  ~ {note.path.name}  ({how})  {changes}")
        for path, t in created:
            print(f"  + {path.name}  <- {t['name']}  (via {via.get(path)})")
        for t in skipped_meta:
            print(f"  ? {t['name']} — metadata lookup failed, will retry")
        why = "creation disabled" if args.no_create else "no usable metadata source"
        wrong = {unmatched_key(t): got for t, got in mismatched}
        for t in unmatched:
            if unmatched_key(t) in wrong:
                tag = f"Jellyfin's MAL id {t['ids'].get('MyAnimeList')} is {wrong[unmatched_key(t)]!r}, not this -- wrong id"
            else:
                tag = "over --max-creates, next run" if t in capped else why
            print(f"  ! {t['name']} ({t['year']}) — no note ({tag})")

    verb = "would update" if args.dry_run else "updated"
    summary = (f"{verb} {len(updated)}, "
               f"{'would create' if args.dry_run else 'created'} {len(created)}, "
               f"unmatched {len(unmatched)}, deferred {len(skipped_meta)}")
    print(f"jellyfin-sync: {summary}")
    log(summary)

    if args.dry_run:
        return

    # Tell a human only the things that want one, and only bank "already told"
    # if the message was actually delivered: a burnt slot means it is never
    # mentioned again.
    #
    #   created      new notes, once each
    #   unmatched    a watched title with no note and no way to build one, once
    #   id mismatch  Jellyfin's MAL id points at a different show, once
    #   stuck        a metadata lookup that has failed DEFER_ALERT_AFTER runs in
    #                a row. NOT folded into "unmatched, once": a title whose
    #                "once" was spent on day one for another reason would
    #                otherwise fail in silence for as long as the API is down.
    #
    # A lookup that has merely failed a few times is not news -- Jikan and
    # AniList having a bad hour heals itself on the next run.
    reported = set(state.get("reported_unmatched", []))
    deferred_keys = {unmatched_key(t) for t in skipped_meta}
    wrong = {unmatched_key(t): got for t, got in mismatched}
    newly_stuck = update_stuck(state, sorted(deferred_keys))

    fresh = [t for t in unmatched
             if t not in capped
             and unmatched_key(t) not in deferred_keys
             and unmatched_key(t) not in wrong
             and unmatched_key(t) not in reported]
    fresh_wrong = [(t, got) for t, got in mismatched if f"mismatch:{unmatched_key(t)}" not in reported]

    if not args.no_notify:
        lines = []
        if created:
            lines.append(f"created {len(created)}: " + ", ".join(p.stem for p, _ in created[:5]))
        if fresh:
            lines.append("no note for: " + ", ".join(t["name"] for t in fresh[:5]))
        for t, got in fresh_wrong[:5]:
            lines.append(f"{t['name']}: Jellyfin has the wrong MAL id ({t['ids'].get('MyAnimeList')} is {got!r}) "
                         f"-- identify it again in Jellyfin")
        if lines and notify("Jellyfin", " | ".join(lines), log):
            reported.update(unmatched_key(t) for t in fresh)
            reported.update(f"mismatch:{unmatched_key(t)}" for t, _ in fresh_wrong)
        if newly_stuck:
            names_by_key = {unmatched_key(t): t["name"] for t in skipped_meta}
            msg = (f"metadata lookup has failed {DEFER_ALERT_AFTER}+ runs in a row (Jikan and AniList): "
                   + ", ".join(names_by_key.get(k, k) for k in newly_stuck[:5]))
            if notify("Jellyfin", msg, log):
                mark_stuck_alerted(state, newly_stuck)
    state["reported_unmatched"] = sorted(reported)
    state["created"] = (state.get("created", []) + [rel(p) for p, _ in created])[-500:]
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(STATE_NAME, state)


def unmatched_key(t):
    ids = t["ids"]
    # Titles in non-Latin scripts fold to "" under norm_title, so id-less items
    # key on Jellyfin's own id rather than all colliding on "series:".
    return str(ids.get("Imdb") or ids.get("MyAnimeList") or ids.get("Jellyfin")
               or f"{t['kind']}:{norm_title(t['name'])}")


def ap_preview(note, desired):
    """What apply_updates would change, without changing it."""
    return apply_updates(note, desired, dry_run=True) or "nothing"


if __name__ == "__main__":
    main()
