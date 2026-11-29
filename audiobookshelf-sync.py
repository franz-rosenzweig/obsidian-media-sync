#!/usr/bin/env python3
"""
audiobookshelf-sync.py
One-way sync: Audiobookshelf listening progress -> book notes.

STAYS OUT OF HARDCOVER'S WAY
----------------------------
Book notes already have a writer. hardcover-sync.py owns `rating`, `status`,
`read`, `consuming`, `progress` and the review blocks, two-way, with a baseline
file and conflict detection (and `progress` may also belong to an e-reader
tool). A second writer touching any of those would reopen precisely the data
loss the baseline exists to prevent -- and it would do it silently, because
Hardcover's conflict detector compares the vault against ITS baseline and would
read this script's writes as your own edits and push them to Hardcover.

So this script writes four keys of its own, and never anything else:

    listening        bool          currently mid-audiobook
    listened         bool          finished it (ABS `isFinished`)
    listenProgress   int, 0-100    high-water mark, never lowered
    lastListened     YYYY-MM-DD

The names can be changed in [audiobookshelf.keys], and the script refuses to
run if they would overlap with [hardcover.keys].

`read` stays Hardcover's word on whether the BOOK is read. This script only
ever says what the audio edition did. If you want finishing an audiobook to
mark the book read, do it in Hardcover and let its sync bring it back.

NEVER CREATES NOTES
-------------------
Book notes arrive in the vault through Hardcover (or a book plugin), and
Hardcover's are matched on `hardcoverBookId`. A note invented here would not
carry one, would not match, and would sit as a duplicate of whatever Hardcover
later creates. Unmatched audiobooks are reported instead.

Podcasts are skipped: there is no id scheme to match them on.

NO CREDENTIALS
--------------
Reads Audiobookshelf's SQLite directly, read-only and immutable.

Usage:
    audiobookshelf-sync.py [--config PATH] [--dry-run] [--user NAME] [--quiet] [--no-notify]
"""

import argparse
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vault_notes import (  # noqa: E402
    AUDIOBOOKSHELF_KEYS, add_config_arg, check_book_writers, index_vault, load_config,
    load_state, make_logger, norm_title, notify, save_state, write_fm,
)

log = make_logger("audiobookshelf-sync")
SECTION = "audiobookshelf"
STATE_NAME = "audiobookshelf-sync"

K = dict(AUDIOBOOKSHELF_KEYS)

# Below this, a "play" is someone opening the file to see what it is.
MIN_PROGRESS = 1


def db_rows(db_path, user_name):
    if not db_path.exists():
        raise SystemExit(f"audiobookshelf-sync: no database at {db_path}")
    con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    uid = con.execute("select id from users where username = ?", (user_name,)).fetchone()
    if uid is None:
        raise SystemExit(f"audiobookshelf-sync: no such Audiobookshelf user {user_name!r}")
    return list(con.execute("""
        select b.title, b.subtitle, b.isbn, b.asin, b.publishedYear,
               li.authorNamesFirstLast as author,
               mp.duration, mp.currentTime, mp.isFinished, mp.finishedAt, mp.updatedAt
          from mediaProgresses mp
          join books b on b.id = mp.mediaItemId
          left join libraryItems li on li.mediaId = mp.mediaItemId
         where mp.userId = ? and mp.mediaItemType = 'book'
    """, (uid[0],)))


def pct(row):
    duration = row["duration"] or 0
    if not duration:
        return 100 if row["isFinished"] else 0
    return max(0, min(100, round(100 * (row["currentTime"] or 0) / duration)))


def as_date(value):
    """ABS stores epoch milliseconds in some columns and ISO text in others."""
    s = str(value or "")
    if not s or s == "None":
        return ""
    if re.fullmatch(r"\d{10,13}", s):
        try:
            ts = int(s) / (1000 if len(s) > 10 else 1)
            return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y-%m-%d")
        except (ValueError, OverflowError, OSError):
            return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else ""


def clean_isbn(value):
    return re.sub(r"[^0-9Xx]", "", str(value or "")).upper()


def build_lookups(notes):
    by_isbn, by_pair, by_title = {}, {}, {}
    for n in notes:
        for key in ("isbn13", "isbn10"):
            v = clean_isbn(n.fm.get(key))
            if v:
                by_isbn.setdefault(v, n)
        title = norm_title(n.title)
        author = norm_title(n.fm.get("author") or n.fm.get("authors_str"))
        if title:
            by_title.setdefault(title, []).append(n)
            if author:
                by_pair.setdefault((title, author), n)
    return by_isbn, by_pair, by_title


def strip_edition(title):
    """'Some Book (Unabridged)' and 'Some Book' are the same book."""
    return re.sub(r"\s*\((?:un)?abridged[^)]*\)\s*$", "", str(title or ""), flags=re.I)


def match_note(row, lk):
    by_isbn, by_pair, by_title = lk
    isbn = clean_isbn(row["isbn"])
    if isbn and isbn in by_isbn:
        return by_isbn[isbn], "isbn"
    title = norm_title(strip_edition(row["title"]))
    author = norm_title(row["author"])
    if title and author and (title, author) in by_pair:
        return by_pair[(title, author)], "title+author"
    if title:
        # a surname is enough when the title is unique in the vault anyway
        cands = by_title.get(title, [])
        if len(cands) == 1:
            return cands[0], "title"
    return None, ""


def apply_updates(note, row, dry_run):
    fm, changes = note.fm, {}
    LISTENING, LISTENED, PROGRESS, LAST = (K["listening"], K["listened"],
                                           K["listenProgress"], K["lastListened"])
    progress = pct(row)
    finished = bool(row["isFinished"])

    if finished and not fm.get(LISTENED):
        changes[LISTENED] = True
    already = bool(fm.get(LISTENED)) or changes.get(LISTENED)
    if not finished and progress >= MIN_PROGRESS and not already and not fm.get(LISTENING):
        changes[LISTENING] = True
    elif finished and fm.get(LISTENING):
        changes[LISTENING] = False

    # High-water mark, not the playhead. ABS reports the CURRENT position, which
    # drops every time you skip back a chapter; recording that would make the
    # note look like it was un-listened.
    if progress >= MIN_PROGRESS:
        try:
            have = int(fm.get(PROGRESS) or 0)
        except (TypeError, ValueError):
            have = 0
        if progress > have:
            changes[PROGRESS] = progress

    last = as_date(row["finishedAt"]) or as_date(row["updatedAt"])
    if last and str(fm.get(LAST, "")) != last:
        changes[LAST] = last

    if not changes or dry_run:
        return changes
    if not write_fm(note, changes, [LISTENING, LISTENED, PROGRESS, LAST]):
        log(f"skipped (no frontmatter): {note.path}")
        return {}
    return changes


def main():
    ap = argparse.ArgumentParser(description="Sync Audiobookshelf progress into the vault")
    add_config_arg(ap)
    ap.add_argument("--dry-run", action="store_true", help="report, change nothing")
    ap.add_argument("--user", default=None, help="Audiobookshelf username")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    check_book_writers(cfg)
    K.update(cfg.keys(SECTION, AUDIOBOOKSHELF_KEYS))
    db = cfg.get(SECTION, "database")
    if not db:
        sys.exit("audiobookshelf-sync: set `database` in [audiobookshelf] (its absdatabase.sqlite)")
    user = args.user or cfg.get(SECTION, "user")
    if not user:
        sys.exit("audiobookshelf-sync: set `user` in [audiobookshelf] (or pass --user)")

    rows = db_rows(cfg.path_of(db), user)
    notes = index_vault(("book",), verbose=not args.quiet)
    lk = build_lookups(notes)

    updated, unmatched = [], []
    for row in rows:
        if pct(row) < MIN_PROGRESS and not row["isFinished"]:
            continue
        note, how = match_note(row, lk)
        if note is None:
            unmatched.append(row)
            continue
        changes = apply_updates(note, row, args.dry_run)
        if changes:
            updated.append((note, changes, how))

    if not args.quiet:
        for note, changes, how in updated:
            print(f"  ~ {note.path.name}  ({how})  {changes}")
        for row in unmatched:
            print(f"  ! {row['title']} — {row['author']} ({pct(row)}%) — no book note")

    verb = "would update" if args.dry_run else "updated"
    summary = f"{verb} {len(updated)}, unmatched {len(unmatched)}"
    print(f"audiobookshelf-sync: {summary}")
    log(summary)
    if args.dry_run:
        return

    # Report an unplaceable audiobook once, and only bank that if the message landed.
    state = load_state(STATE_NAME, {"reported": [], "last_run": None})
    reported = set(state.get("reported", []))
    fresh = [r for r in unmatched if str(r["title"]) not in reported]
    if fresh and not args.no_notify:
        if notify("Audiobookshelf", "no book note for: " +
                  ", ".join(str(r["title"]) for r in fresh[:5]), log):
            reported.update(str(r["title"]) for r in fresh)
    state["reported"] = sorted(reported)
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(STATE_NAME, state)


if __name__ == "__main__":
    main()
