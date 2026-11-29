#!/usr/bin/env python3
"""
navidrome-sync.py
One-way sync: Navidrome listening state -> album notes.

Same contract as jellyfin-sync.py: one-way, monotonic, owns a named handful of
frontmatter keys and nothing else. `listened` is never set back to false --
Navidrome cannot see a record player, a car stereo, or a friend's house.

WHAT COUNTS AS "WORTH A NOTE"
-----------------------------
A music folder in a vault is usually a curated shelf, not a play log, and the
library can be far bigger than the shelf. So a note is CREATED for an album
that is either

    * starred in Navidrome -- an explicit act, never a side effect of shuffle, or
    * played at least `min_plays` times (off by default; 2 is a good number if
      you never star anything).

Existing notes are updated from plays regardless of either.

DELETING A NOTE STICKS
----------------------
Once a note has been created for an album, that album is remembered in the
state file (`created_keys`) and never created again. Without that, a play
threshold would resurrect every note you deleted on the next run -- with a
notification each time -- because the album still has its plays. To get a
deleted one back, remove its key from that file.

MATCHING
--------
Notes carry `id:` = a MusicBrainz **release-group** id, and Navidrome stores
exactly that in `album.mbz_release_group_id` when the files are tagged with
MusicBrainz ids (beets and Picard both do it). Falls back to normalised album
title + album artist.

NO CREDENTIALS
--------------
Reads Navidrome's SQLite directly, read-only and immutable, so there is no
Subsonic token to store or rotate and no chance of writing to it. Navidrome
owns that file; this only ever looks.

FIELDS THIS SCRIPT OWNS (names can be changed in [navidrome.keys])
    listened      bool
    status        to-listen / listened   (only on notes that already have it)
    lastListened  YYYY-MM-DD
    playCount     int

Usage:
    navidrome-sync.py [--config PATH] [--dry-run] [--no-create] [--min-plays N]
                      [--max-creates N] [--user NAME] [--quiet] [--no-notify]
"""

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vault_notes import (  # noqa: E402
    Note, add_config_arg, index_vault, load_config, load_state, make_logger, norm_title,
    note_filename, notify, rel, render_template, save_state, split_note, stamp_created_tag,
    write_fm,
)

log = make_logger("navidrome-sync")
SECTION = "navidrome"
STATE_NAME = "navidrome-sync"

DEFAULT_KEYS = {k: k for k in ("listened", "status", "lastListened", "playCount")}
K = dict(DEFAULT_KEYS)
COVER_URL = "https://coverartarchive.org/release-group/{}/front"


def db_rows(db_path, user_name):
    """Albums this user has actually touched. Read-only; Navidrome owns the file."""
    if not db_path.exists():
        raise SystemExit(f"navidrome-sync: no database at {db_path}")
    con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    uid = con.execute("select id from user where user_name = ?", (user_name,)).fetchone()
    if uid is None:
        raise SystemExit(f"navidrome-sync: no such Navidrome user {user_name!r}")
    return list(con.execute("""
        select a.name, a.album_artist, a.max_year, a.min_year, a.tags,
               a.mbz_release_group_id as rgid, a.large_image_url,
               an.play_count, an.play_date, an.starred, an.starred_at
          from annotation an join album a on a.id = an.item_id
         where an.item_type = 'album' and an.user_id = ?
           and (an.play_count > 0 or an.starred = 1)
    """, (uid[0],)))


def genre_of(tags_json):
    try:
        tags = json.loads(tags_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return ""
    return ", ".join(t.get("value", "") for t in tags.get("genre", []) if t.get("value"))


def as_date(value):
    s = str(value or "")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def build_lookups(notes):
    by_mbid, by_pair = {}, {}
    for n in notes:
        if n.ident:
            by_mbid.setdefault(n.ident, n)
        artist = re.sub(r"[\[\]]", "", str(n.fm.get("artists") or ""))
        by_pair.setdefault((norm_title(n.title), norm_title(artist)), n)
    return by_mbid, by_pair


def album_key(row):
    """Stable identity for 'we already made (or were told to drop) this one'."""
    rgid = str(row["rgid"] or "")
    return rgid or f"{norm_title(row['name'])}|{norm_title(row['album_artist'])}"


def match_note(row, lk):
    by_mbid, by_pair = lk
    rgid = str(row["rgid"] or "")
    if rgid and rgid in by_mbid:
        return by_mbid[rgid], "mbid"
    hit = by_pair.get((norm_title(row["name"]), norm_title(row["album_artist"])))
    return (hit, "title+artist") if hit else (None, "")


def apply_updates(note, row, dry_run):
    fm, changes = note.fm, {}
    L, S = K["listened"], K["status"]
    plays = row["play_count"] or 0

    if plays and not fm.get(L):
        changes[L] = True
    if S in fm:
        want = "listened" if (fm.get(L) or changes.get(L)) else "to-listen"
        if str(fm.get(S) or "").strip() != want:
            changes[S] = want

    last = as_date(row["play_date"])
    if last and str(fm.get(K["lastListened"], "")) != last:
        changes[K["lastListened"]] = last
    if plays and str(fm.get(K["playCount"], "")) != str(plays):
        changes[K["playCount"]] = plays

    if not changes or dry_run:
        return changes
    if not write_fm(note, changes, [K[k] for k in ("listened", "status", "lastListened", "playCount")]):
        log(f"skipped (no frontmatter): {note.path}")
        return {}
    return changes


def create_note(row, folder, template_path, name_template, dry_run):
    """Built entirely from Navidrome's own tags -- the ids came from MusicBrainz
    through the tagger, so no network call is needed to produce a plugin-shaped
    note."""
    rgid = str(row["rgid"] or "")
    year = str(row["max_year"] or row["min_year"] or "")
    fields = {
        "title": row["name"] or "",
        "englishTitle": row["name"] or "",
        "year": year,
        "dataSource": "MusicBrainz API" if rgid else "Navidrome",
        "url": f"https://musicbrainz.org/release-group/{rgid}" if rgid else "",
        "id": rgid,
        "image": row["large_image_url"] or (COVER_URL.format(rgid) if rgid else ""),
        "genres": genre_of(row["tags"]),
        "artists": row["album_artist"] or "",
        "rating": "",
    }
    if not fields["title"]:
        return None
    target = folder / note_filename(name_template, fields)
    if target.exists():
        return None
    text = stamp_created_tag(render_template(template_path.read_text(errors="replace"), fields))
    if row["play_count"]:
        text = re.sub(rf"^{re.escape(K['listened'])}:.*$", f"{K['listened']}: true", text,
                      count=1, flags=re.M)
        text = re.sub(rf"^{re.escape(K['status'])}:.*$", f"{K['status']}: listened", text,
                      count=1, flags=re.M)
    if dry_run:
        return target
    folder.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


def main():
    ap = argparse.ArgumentParser(description="Sync Navidrome listening state into the vault")
    add_config_arg(ap)
    ap.add_argument("--dry-run", action="store_true", help="report, change nothing")
    ap.add_argument("--no-create", action="store_true", help="never create notes")
    ap.add_argument("--min-plays", type=int, default=None,
                    help="also create notes for albums with at least N plays (default: starred only)")
    ap.add_argument("--max-creates", type=int, default=None, help="cap note creations per run (default 20)")
    ap.add_argument("--user", default=None, help="Navidrome username")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    K.update(cfg.keys(SECTION, DEFAULT_KEYS))
    db = cfg.get(SECTION, "database")
    if not db:
        sys.exit("navidrome-sync: set `database` in [navidrome] (Navidrome's navidrome.db)")
    user = args.user or cfg.get(SECTION, "user")
    if not user:
        sys.exit("navidrome-sync: set `user` in [navidrome] (or pass --user)")
    min_plays = args.min_plays if args.min_plays is not None else int(cfg.get(SECTION, "min_plays", 0))
    max_creates = args.max_creates if args.max_creates is not None else int(cfg.get(SECTION, "max_creates", 20))
    folder, template, name_template = cfg.new_notes(
        SECTION, "musicRelease", "Reference/music", "Album.md",
        "{{ title }} (by {{ ENUM:artists }} - {{ year }})")

    rows = db_rows(cfg.path_of(db), user)
    notes = index_vault(("musicRelease",), verbose=not args.quiet)
    lk = build_lookups(notes)
    state = load_state(STATE_NAME, {"created": [], "created_keys": [], "last_run": None})
    made = set(state.get("created_keys", []))

    updated, created, skipped, declined = [], [], [], set()
    for row in rows:
        note, how = match_note(row, lk)
        if note is not None:
            changes = apply_updates(note, row, args.dry_run)
            if changes:
                updated.append((note, changes, how))
            continue
        worth_it = bool(row["starred"]) or (min_plays > 0 and (row["play_count"] or 0) >= min_plays)
        if args.no_create or not worth_it:
            skipped.append(row)
            continue
        if album_key(row) in made:
            skipped.append(row)  # created before and since deleted: leave it deleted
            declined.add(album_key(row))
            continue
        if len(created) >= max_creates:
            continue
        path = create_note(row, folder, template, name_template, args.dry_run)
        if path is None:
            continue
        created.append((path, row))
        made.add(album_key(row))
        if not args.dry_run:
            _, fm, _ = split_note(path.read_text(errors="replace"))
            apply_updates(Note(path, fm), row, False)

    if not args.quiet:
        for note, changes, how in updated:
            print(f"  ~ {note.path.name}  ({how})  {changes}")
        for path, row in created:
            print(f"  + {path.name}")
        for row in skipped:
            if album_key(row) in declined:
                why = "note was deleted, staying deleted"
            elif min_plays <= 0:
                why = "not starred"
            else:
                why = f"not starred, under {min_plays} plays"
            print(f"  . {row['name']} — {row['album_artist']} ({row['play_count']} plays, {why})")

    verb = "would update" if args.dry_run else "updated"
    summary = (f"{verb} {len(updated)}, {'would create' if args.dry_run else 'created'} "
               f"{len(created)}, no note {len(skipped)}")
    print(f"navidrome-sync: {summary}")
    log(summary)
    if args.dry_run:
        return

    if created and not args.no_notify:
        notify("Navidrome", f"created {len(created)}: " +
               ", ".join(p.stem for p, _ in created[:5]), log)
    state["created"] = (state.get("created", []) + [rel(p) for p, _ in created])[-500:]
    state["created_keys"] = sorted(made)
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(STATE_NAME, state)


if __name__ == "__main__":
    main()
