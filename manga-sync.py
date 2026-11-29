#!/usr/bin/env python3
"""
manga-sync.py
One-way sync: what was read of a manga library -> manga notes.

It reads the library folders (one folder per series) and Komga's read state,
which is where Komga's own reader, OPDS readers that sync back and
Komga-aware e-reader plugins keep it, with the date.

Same contract as jellyfin-sync.py: one-way, monotonic, owns a named handful of
keys. `read` is never set back to false, `chaptersRead` never goes backwards
and `lastRead` never moves to an earlier day -- nothing here can see a paper
volume.

NEVER TRUST AN APP'S CHAPTER NUMBERS
------------------------------------
An app that reads the chapter number out of a FILENAME will happily take the
year: `Some Series v01 (2003).cbz` becomes chapter 2003. So this script
computes progress from the filenames itself (manga_files.py): a chapter file
states its own number, and a volume file is translated to the last chapter of
that volume through a volume map. A map that looks wrong is not used at all
(under-reporting is safe here, because progress is never lowered).

VOLUME MAPS AND IDS
-------------------
Vault notes carry MAL **manga** ids (`dataSource: MALAPI Manga`, `id: 1224`).
MangaDex knows the MAL id of a series (`links.mal`) and, usually, which
chapters each volume holds. So for each series with something read, this looks
the series up on MangaDex once and caches the answer in its state file: the
MangaDex id, the MAL id and the volume map. A lookup whose title does not agree
with the folder name is thrown away rather than trusted, because a wrong id
would match (and advance) some other series' note.

You can also hand it a series map (`series_map` in the config), a JSON file
keyed by library folder name, which wins over anything looked up:

    "Some Series (2003)": {
      "mangadexId": "....",            <- skip the search, use this one
      "malId": "1234",                 <- or name the MAL id outright
      "searchTitle": "Some Series",    <- search for this instead of the folder
      "volumes": {"1": 8, "2": 16},    <- volume -> its LAST chapter
      "trustVolumes": true             <- use the map even if it looks thin
    }

FINISHED vs IN PROGRESS
-----------------------
A manga is only marked `read` when the note's own `chapters:` count is known and
progress has reached it. Many notes say `chapters: "null"` (MAL does not know
either, because the series is still running), and having read every file on the
shelf of an ongoing series is not having finished it -- so those get
`consuming: true` and nothing more.

FIELDS THIS SCRIPT OWNS (names can be changed in [manga.keys])
    read          bool
    consuming     bool
    chaptersRead  number (never lowered)
    lastRead      YYYY-MM-DD (never moved back)

Usage:
    manga-sync.py [--config PATH] [--dry-run] [--no-create] [--max-creates N]
                  [--explain TEXT] [--quiet] [--no-notify]
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manga_files as mf  # noqa: E402
from vault_notes import (  # noqa: E402
    Note, add_config_arg, index_vault, load_config, load_state, make_logger, na, norm_title,
    note_filename, notify, rel, render_template, save_state, split_note, stamp_created_tag,
    write_fm, mark_stuck_alerted, update_stuck, DEFER_ALERT_AFTER,
)
from media_meta import mal_metadata, titles_agree  # noqa: E402

log = make_logger("manga-sync")
SECTION = "manga"
STATE_NAME = "manga-sync"

DEFAULT_KEYS = {k: k for k in ("read", "consuming", "chaptersRead", "lastRead")}
K = dict(DEFAULT_KEYS)


def as_date(value):
    """Komga's readDate (ISO, UTC) as a local YYYY-MM-DD."""
    s = str(value or "")
    if not s:
        return ""
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return s[:10] if re.match(r"\d{4}-\d{2}-\d{2}", s) else ""


def note_chapter_total(note):
    m = re.search(r"\d+(?:\.\d+)?", str(note.fm.get("chapters") or ""))
    return float(m.group()) if m else None


def as_number(value):
    return int(value) if float(value) == int(value) else round(float(value), 1)


def build_lookups(notes):
    by_mal, by_title = {}, {}
    for n in notes:
        if n.ident:
            by_mal.setdefault(str(n.ident), n)
        for t in (n.title, n.fm.get("englishTitle")):
            key = norm_title(t)
            if key:
                by_title.setdefault(key, n)
    return by_mal, by_title


def match_note(folder, mal_id, lk):
    by_mal, by_title = lk
    if mal_id and str(mal_id) in by_mal:
        return by_mal[str(mal_id)], "mal"
    series = mf.parse(folder).series or folder
    for key in (norm_title(folder), norm_title(series)):
        if key and key in by_title:
            return by_title[key], "title"
    return None, ""


def apply_updates(note, progress, read_count, last, dry_run):
    fm, changes = note.fm, {}
    READ, CONSUMING, CHAPTERS, LAST = K["read"], K["consuming"], K["chaptersRead"], K["lastRead"]
    total = note_chapter_total(note)
    finished = bool(total and progress >= total)

    if finished and not fm.get(READ):
        changes[READ] = True
    already_read = bool(fm.get(READ)) or changes.get(READ)
    if read_count and not finished and not already_read and not fm.get(CONSUMING):
        changes[CONSUMING] = True
    elif finished and fm.get(CONSUMING):
        changes[CONSUMING] = False

    # never walk progress backwards: a re-read starts at chapter 1
    if progress > 0:
        try:
            have = float(fm.get(CHAPTERS) or 0)
        except (TypeError, ValueError):
            have = 0.0
        if progress > have:
            changes[CHAPTERS] = as_number(progress)
    if last and last > str(fm.get(LAST) or ""):
        changes[LAST] = last

    if not changes or dry_run:
        return changes
    if not write_fm(note, changes, [READ, CONSUMING, CHAPTERS, LAST]):
        log(f"skipped (no frontmatter): {note.path}")
        return {}
    return changes


# ── series ids and volume maps ────────────────────────────────────────────────
def looked_up(folder, entry, cache, allowed):
    """MangaDex's answer for one series, once, cached. -> dict (maybe empty).

    A search hit is only kept when its title agrees with the folder's: the hit
    supplies the MAL id the note is matched on, and a wrong one would advance
    some other series' note."""
    if folder in cache:
        return cache[folder]
    if not allowed:
        return {}
    want = entry.get("searchTitle") or mf.parse(folder).series or folder
    try:
        found = mf.resolve_mangadex(want)
    except Exception as exc:
        log(f"mangadex search {folder}: {exc}")
        return {}  # not cached: try again next run
    time.sleep(mf.MDEX_PAUSE)
    if found and not titles_agree(want, {"title": found["title"],
                                         "titles": [{"title": t} for t in found["titles"]]}):
        log(f"mangadex: {folder!r} found {found['title']!r}, which is not it; ignored")
        found = None
    cache[folder] = found or {}
    return cache[folder]


# ── note creation ─────────────────────────────────────────────────────────────
def fields_from_jikan(d):
    published = d.get("published") or {}
    frm, to = str(published.get("from") or "")[:10], str(published.get("to") or "")[:10]
    mal_id = str(d.get("mal_id") or "")
    return {
        "title": na(d.get("title")),
        "englishTitle": na(d.get("title_english")) or na(d.get("title")),
        "year": re.search(r"\d{4}", frm).group() if re.search(r"\d{4}", frm) else "",
        "dataSource": "MALAPI Manga",
        "url": na(d.get("url")) or f"https://myanimelist.net/manga/{mal_id}",
        "id": mal_id,
        "status": na(d.get("status")),
        "chapters": str(d.get("chapters") or "null"),
        "volumes": str(d.get("volumes") or "null"),
        "publishedFrom": frm,
        "publishedTo": to or "",
        "image": ((d.get("images") or {}).get("jpg") or {}).get("large_image_url") or "",
        "onlineRating": str(d.get("score") or ""),
        "plot": na(d.get("synopsis")),
        "genres": [g.get("name") for g in (d.get("genres") or []) if g.get("name")],
        "authors": [a.get("name") for a in (d.get("authors") or []) if a.get("name")],
        "alternateTitles": [t.get("title") for t in (d.get("titles") or []) if t.get("title")],
    }


def create_note(fields, folder, template_path, name_template, dry_run):
    target = folder / note_filename(name_template, fields)
    if target.exists():
        return None
    text = stamp_created_tag(render_template(template_path.read_text(errors="replace"), fields))
    # The Media DB manga template has no `consuming` key; give the note one.
    if not re.search(rf"^{re.escape(K['consuming'])}:", text, flags=re.M):
        text = re.sub(rf"^{re.escape(K['read'])}: false$",
                      f"{K['read']}: false\n{K['consuming']}: false", text, count=1, flags=re.M)
    if dry_run:
        return target
    folder.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


# ── main ──────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Sync what was read of a manga library into the vault")
    add_config_arg(ap)
    ap.add_argument("--dry-run", action="store_true", help="report, change nothing")
    ap.add_argument("--no-create", action="store_true", help="never create notes")
    ap.add_argument("--max-creates", type=int, default=None, help="cap note creations per run (default 10)")
    ap.add_argument("--explain", metavar="TEXT", help="show how one series resolves, change nothing")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    K.update(cfg.keys(SECTION, DEFAULT_KEYS))
    lib_root = cfg.get(SECTION, "library")
    if not lib_root:
        sys.exit("manga-sync: set `library` in [manga] (the folder with one folder per series)")
    max_creates = args.max_creates if args.max_creates is not None else int(cfg.get(SECTION, "max_creates", 10))
    lookup = bool(cfg.get(SECTION, "mangadex_lookup", True))
    # One API key per Komga account you read as. KOMGA_API_KEYS (comma-separated)
    # wins over the config, so the keys never have to live in the file.
    raw_keys = os.environ.get("KOMGA_API_KEYS") or cfg.section(SECTION).get("komga_api_keys") or []
    if isinstance(raw_keys, str):
        raw_keys = raw_keys.split(",")
    api_keys = [str(k).strip() for k in raw_keys if str(k).strip()]
    folder_new, template, name_template = cfg.new_notes(
        SECTION, "manga", "Reference/manga", "Manga.md", "{{ title }} ({{ year }})")

    series_map = {}
    if cfg.get(SECTION, "series_map"):
        path = cfg.path_of(cfg.get(SECTION, "series_map"))
        try:
            series_map = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            sys.exit(f"manga-sync: cannot read series_map {path}: {exc}")

    komga, komga_note = mf.komga_read_paths(cfg.get(SECTION, "komga_url"),
                                            cfg.get(SECTION, "komga_root"), api_keys)
    if komga_note:
        log(f"Komga: {komga_note}")
        if not args.quiet:
            print(f"  Komga: {komga_note}")
    library = mf.library(cfg.path_of(lib_root))
    notes = index_vault(("manga",), verbose=not args.quiet)
    lk = build_lookups(notes)

    state = load_state(STATE_NAME, {"mal_ids": {}, "mangadex": {}, "created": [], "last_run": None})
    mal_ids = state.setdefault("mal_ids", {})
    mdex_cache = state.setdefault("mangadex", {})

    updated, created, unmatched, deferred = [], [], [], []
    mismatched, via = [], {}

    for folder, filenames in library.items():
        if args.explain and args.explain.lower() not in folder.lower():
            continue
        entry = dict(series_map.get(folder) or {})

        files, last = [], ""
        for name in filenames:
            path = f"{folder}/{name}"
            files.append((mf.parse(name), path in komga))
            last = max(last, as_date(komga.get(path)))
        read_count = sum(1 for _, r in files if r)

        # The hand-written map wins; MangaDex fills in what it leaves out.
        if not entry.get("mangadexId") and not entry.get("malId"):
            entry = {**looked_up(folder, entry, mdex_cache, lookup and bool(read_count)), **entry}

        volumes, _ = mf.sanitize_volumes(entry.get("volumes"))
        got = mf.compute(files, volumes)
        reliable, _why = mf.volume_map_is_reliable(volumes, got["vol_files"], got["max_vol"])
        if entry.get("trustVolumes") is True:
            reliable = True
        # an unusable volume map contributes nothing; under-reporting is safe
        # because progress here is never lowered either
        progress = max(got["chapter"], got["volume"] if reliable else 0.0)

        # MAL id: named in the map, found by the search, or resolved once per
        # series through MangaDex and cached
        mal_id = str(entry.get("malId") or "") or mal_ids.get(folder)
        if mal_id is None and entry.get("mangadexId") and read_count:
            try:
                mal_id = mf.mdex_mal_id(entry["mangadexId"])
                mal_ids[folder] = mal_id or ""
            except Exception as exc:
                log(f"mangadex {folder}: {exc}")
                mal_id = None
            time.sleep(mf.MDEX_PAUSE)

        note, how = match_note(folder, mal_id, lk)

        if args.explain:
            print(f"\n{folder}")
            print(f"  library  : {read_count}/{len(files)} files read, "
                  f"computed chapter {progress or 0} (volume map {'usable' if reliable else 'unusable'})")
            print(f"  ids      : mangadex={entry.get('mangadexId') or '—'} mal={mal_id or '—'}")
            if note:
                print(f"  note     : {rel(note.path)}  (matched by {how})")
                print(f"  now      : {K['read']}={note.fm.get(K['read'])} "
                      f"{K['consuming']}={note.fm.get(K['consuming'])} chapters={note.fm.get('chapters')}")
                print(f"  would set: {apply_updates(note, progress, read_count, last, True) or 'nothing'}")
            else:
                print("  note     : NONE" + (" — would be created" if read_count else " (nothing read yet)"))
            continue

        if note is not None:
            changes = apply_updates(note, progress, read_count, last, args.dry_run)
            if changes:
                updated.append((note, changes, how))
            continue
        if not read_count:
            continue  # nothing read: not worth a note yet
        if args.no_create or len(created) >= max_creates:
            unmatched.append(folder)
            continue
        if not mal_id:
            unmatched.append(folder)
            continue
        d, source = mal_metadata("manga", mal_id, log)
        time.sleep(1.1)  # Jikan: 3 req/s; AniList: 90/min
        if not d:
            deferred.append(folder)
            continue
        # The MAL id came from MangaDex rather than the file names, and a wrong
        # id still builds a perfectly formed note for the wrong series.
        if not titles_agree(mf.parse(folder).series or folder, d):
            mismatched.append((folder, d.get("title") or "?"))
            log(f"id mismatch: {folder!r} has MAL {mal_id} = {d.get('title')!r}; not creating")
            continue
        path = create_note(fields_from_jikan(d), folder_new, template, name_template, args.dry_run)
        if path is None:
            continue
        created.append(path)
        via[path] = source
        log(f"created {path.name} from {source}")
        if not args.dry_run:
            _, fm, _ = split_note(path.read_text(errors="replace"))
            apply_updates(Note(path, fm), progress, read_count, last, False)

    if args.explain:
        return

    if not args.quiet:
        for note, changes, how in updated:
            print(f"  ~ {note.path.name}  ({how})  {changes}")
        for path in created:
            print(f"  + {path.name}  (via {via.get(path)})")
        for folder in deferred:
            print(f"  ? {folder} — MAL metadata lookup failed, will retry")
        for folder, got in mismatched:
            print(f"  ! {folder} — MAL id resolves to {got!r}, not this -- wrong id")
        for folder in unmatched:
            print(f"  ! {folder} — no note, no MAL id to build one from")

    verb = "would update" if args.dry_run else "updated"
    summary = (f"{verb} {len(updated)}, {'would create' if args.dry_run else 'created'} "
               f"{len(created)}, unmatched {len(unmatched)}, deferred {len(deferred)}")
    print(f"manga-sync: {summary}")
    log(summary)
    if args.dry_run:
        return

    # Same contract as jellyfin-sync: "will retry" is fine for a few runs and
    # a problem after DEFER_ALERT_AFTER, and nothing is banked as told unless
    # the message was delivered.
    newly_stuck = update_stuck(state, sorted(deferred))
    reported = set(state.get("reported_mismatch", []))
    fresh_wrong = [(f, got) for f, got in mismatched if f not in reported]

    if not args.no_notify:
        if created:
            notify("Manga", f"created {len(created)}: " + ", ".join(p.stem for p in created[:5]), log)
        if fresh_wrong and notify("Manga", "; ".join(
                f"{f}: MAL id resolves to {got!r}, not this" for f, got in fresh_wrong[:5]), log):
            reported.update(f for f, _ in fresh_wrong)
        if newly_stuck and notify(
                "Manga", f"metadata lookup has failed {DEFER_ALERT_AFTER}+ runs in a row "
                            f"(Jikan and AniList): " + ", ".join(newly_stuck[:5]), log):
            mark_stuck_alerted(state, newly_stuck)
    state["reported_mismatch"] = sorted(reported)
    state["created"] = (state.get("created", []) + [rel(p) for p in created])[-500:]
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(STATE_NAME, state)


if __name__ == "__main__":
    main()
