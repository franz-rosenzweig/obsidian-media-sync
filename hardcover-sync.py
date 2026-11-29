#!/usr/bin/env python3
"""
hardcover-sync.py
Two-way sync: Hardcover.app library <-> book note frontmatter + review blocks.

Matches notes in the books folder by their `hardcoverBookId` frontmatter key.
Never renames files. Only ever touches the frontmatter keys listed below plus
two delimited blocks in the body -- the rest of the note (summary, notes,
highlights) is off limits.

WHY A BASELINE
--------------
A one-way sync (Hardcover -> vault) lets Hardcover win unconditionally: rate a
book in Obsidian and the next run silently overwrites it. Making it two-way
needs a way to tell WHICH side changed, and a vault can't be relied on to carry
`updated:` timestamps (the Obsidian Linter, for one, strips them). So every
synced value is snapshotted after each successful run into

    <state_dir>/hardcover-baseline.json

and three values are compared per field: vault-now, hardcover-now, and baseline.

    vault == hardcover            -> nothing to do
    vault changed, hc unchanged   -> push to Hardcover
    hc changed, vault unchanged   -> pull into the note
    both changed, and they differ -> CONFLICT: touch neither side, notify

Conflicts are never auto-resolved. That is the entire point -- a silent
resolver is how a sync loses data.

FIELDS (names can be changed in [hardcover.keys])
------
    rating   two-way. vault 10-point (or 5, `rating_scale`) <-> Hardcover 0.5-5
    status   two-way. to-read/reading/read/paused/dnf <-> status_id 1-5
             `read` and `consuming` are derived from status, never merged
    review   two-way. the block between <!-- hardcover-review --> markers
             in the note body <-> Hardcover `review_markdown`
    notes    two-way. the block between <!-- hardcover-notes --> markers
             <-> Hardcover `private_notes`
    progress monotonic push; pull only where no other tool writes it.
             If an e-reader sync also writes `progress:` (set
             `progress_written_by_other_tool`), it reports the device's
             CURRENT position, which moves backwards when you flip back a few
             pages. "Higher wins" pulling into such a note therefore loops:
             Hardcover's high-water mark gets pulled in, the device re-asserts
             its lower position, repeat, with a notification every run. So a
             note whose progress belongs to another tool is never pulled into:
             its progress is the device's, and Hardcover only ever advances
             from it. Never pushed backwards.
    hardcoverPrivacy  read only, vault-authoritative: public/followers/private

FIRST RUN
---------
With no baseline file the script runs pull-only and seeds the baseline from
Hardcover. That stops run one from pushing every note's stale state up to
Hardcover as if it were a fresh edit.

NEVER WRITING TO HARDCOVER
--------------------------
--dry-run and --pull-only cannot send a change to Hardcover: the one function
that talks to its API refuses to send a mutation in those runs, whatever the
code above it decides. The first (seeding) run is the same.

API key: HARDCOVER_API_KEY in the environment, or api_key in [hardcover].

Usage:
    hardcover-sync.py [--config PATH] [--dry-run] [--no-create] [--pull-only]
                      [--reseed-baseline] [--max-writes N]
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vault_notes import (  # noqa: E402
    HARDCOVER_KEYS, add_config_arg, check_book_writers, load_config, make_logger,
    render_template, stamp_created_tag,
)
from vault_notes import notify as _notify  # noqa: E402

SECTION = "hardcover"
log = make_logger("hardcover-sync")

# Set from the config in main().
BOOKS_DIR = None
BASELINE = None
FAILURES = None
K = dict(HARDCOVER_KEYS)
RATING_SCALE = 10
FILENAME = "{{ title }} ({{ author }} - {{ date }})"
OTHER_PROGRESS = False        # progress_written_by_other_tool
OTHER_PROGRESS_MARKER = ""    # progress_marker

FAIL_NOTIFY_AFTER = 6   # 6 x 30 min = 3 h of consecutive fetch failures

API_URL = "https://api.hardcover.app/v1/graphql"

STATUS_MAP = {1: "to-read", 2: "reading", 3: "read", 4: "paused", 5: "dnf"}
STATUS_ID  = {v: k for k, v in STATUS_MAP.items()}

# `hardcoverPrivacy: private` in a book note's frontmatter hides that book on
# Hardcover. Vault-authoritative, not three-way merged: the note says what the
# visibility should be and the sync enforces it. Omit the key to leave Hardcover
# alone. Applied BEFORE any other push for that book, so status and progress can
# never land on a book that is still public.
PRIVACY_MAP = {"public": 1, "followers": 2, "private": 3}

# Notes this script creates get both blocks, empty, so there is always somewhere
# to write; in other notes a block is added when Hardcover has text for it. An
# empty block reads as "nothing to say" and pushes nothing -- it stays inert
# until there is text in it.
#
# REVIEW is PUBLIC on a public book: it maps to Hardcover `review_markdown`, which
# shows on your Hardcover profile. NOTES maps to `private_notes` and does not.
REVIEW_OPEN  = "<!-- hardcover-review -->"
REVIEW_CLOSE = "<!-- /hardcover-review -->"
NOTES_OPEN   = "<!-- hardcover-notes -->"
NOTES_CLOSE  = "<!-- /hardcover-notes -->"

# Hardcover documents 60 req/min. Writes are rare in steady state, but cap them
# so a bug can never machine-gun the whole library up to the API in one run.
MAX_WRITES     = 40
WRITE_DELAY_S  = 1.1

QUERY = """{
  me {
    user_books {
      id
      book_id
      status_id
      rating
      review_markdown
      private_notes
      privacy_setting_id
      edition_id
      edition { isbn_10 isbn_13 pages publisher { name } }
      user_book_reads { id progress_pages finished_at edition_id }
      book {
        title
        subtitle
        slug
        description
        pages
        release_date
        cached_image
        cached_tags
        contributions { author { name } }
      }
    }
  }
}"""


def notify(title: str, message: str):
    _notify(title, message, log)


def _bump_failures() -> int:
    try:
        n = int(FAILURES.read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        n = 0
    n += 1
    FAILURES.parent.mkdir(parents=True, exist_ok=True)
    FAILURES.write_text(str(n))
    return n


def _clear_failures():
    try:
        FAILURES.unlink()
    except FileNotFoundError:
        pass


# ── API ───────────────────────────────────────────────────────────────────────

def get_api_key(cfg) -> str:
    key = cfg.secret(SECTION, "api_key", "HARDCOVER_API_KEY")
    if key:
        return key.removeprefix("Bearer ").strip()
    sys.exit("No API key: set HARDCOVER_API_KEY in the environment or api_key in [hardcover].")


# The one place this script talks to Hardcover. A run that must not write
# (--dry-run, --pull-only, the first run that seeds the baseline) switches
# writing off HERE, not only in the branches that decide whether to push, so no
# code path can send a change in those runs.
WRITES_ALLOWED = False
MUTATION_RE = re.compile(r"^\s*mutation\b", re.I)


def gql(api_key: str, query: str, variables: dict | None = None) -> dict:
    if MUTATION_RE.match(query) and not WRITES_ALLOWED:
        raise RuntimeError("refusing to write to Hardcover: this run is read-only")
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}",
                 "User-Agent": "obsidian-media-sync/1.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def fetch_library(api_key: str) -> list:
    data = gql(api_key, QUERY)
    if data.get("errors"):
        sys.exit(f"API error: {data['errors']}")
    return data["data"]["me"][0]["user_books"]


UPDATE_MUT = ("mutation($id:Int!,$object:UserBookUpdateInput!){"
              "update_user_book(id:$id,object:$object){id error}}")

# datesRead is a LIST — [DatesReadInput]! — even though it upserts one read row
# at a time here. Passing a bare object fails validation.
PROGRESS_MUT = ("mutation($ubid:Int!,$dates:[DatesReadInput]!){"
                "upsert_user_book_reads(user_book_id:$ubid,datesRead:$dates){"
                "user_book_id error}}")

# ...and despite the name, upsert only UPDATES. Given a book with no read row it
# returns success and silently writes nothing, so progress pushes to books with
# no read row simply vanish. Creating a row needs insert_user_book_read.
INSERT_READ_MUT = ("mutation($ubid:Int!,$r:DatesReadInput!){"
                   "insert_user_book_read(user_book_id:$ubid,user_book_read:$r){"
                   "id error}}")


def push_user_book(api_key: str, ub_id: int, obj: dict) -> str | None:
    """Returns None on success, an error string otherwise."""
    try:
        d = gql(api_key, UPDATE_MUT, {"id": ub_id, "object": obj})
    except Exception as e:
        return f"request failed: {e}"
    if d.get("errors"):
        return str(d["errors"])
    # This API also reports failures in-band via a nullable `error` field.
    inner = (d.get("data") or {}).get("update_user_book") or {}
    return inner.get("error")


def push_progress(api_key: str, ub_id: int, dates: dict,
                  existing: bool) -> str | None:
    """Update the existing read row, or create one if the book has none."""
    if existing:
        mut, variables, field = (PROGRESS_MUT,
                                 {"ubid": ub_id, "dates": [dates]},
                                 "upsert_user_book_reads")
    else:
        mut, variables, field = (INSERT_READ_MUT,
                                 {"ubid": ub_id, "r": dates},
                                 "insert_user_book_read")
    try:
        d = gql(api_key, mut, variables)
    except Exception as e:
        return f"request failed: {e}"
    if d.get("errors"):
        return str(d["errors"])
    inner = (d.get("data") or {}).get(field) or {}
    return inner.get("error")


# ── Frontmatter helpers ───────────────────────────────────────────────────────

def _frontmatter(content: str) -> str:
    m = re.match(r'^---\n(.*?)\n---', content, re.DOTALL)
    return m.group(1) if m else ""


def _block_list_len(fm: str, end: int) -> int:
    """Bytes of `  - item` continuation lines directly after the key line."""
    consumed = 0
    for line in fm[end:].split("\n")[1:]:
        if re.match(r'^[ \t]+-\s', line):
            consumed += len(line) + 1
        else:
            break
    return consumed


def set_key(content: str, key: str, value: str, insert_before_close=True) -> str:
    """Replace `key:` in frontmatter, or insert one before closing ---.

    Swallows any `  - item` continuation lines belonging to the key. Without
    that, replacing a block-list value (`status:\\n  - read`) rewrites only the
    `status:` line and strands the `  - read` beneath it; Obsidian then folds
    the pair into `status: read - read` on its next save, and the note is
    corrupted.
    """
    fm_match = re.match(r'^(---\n)(.*?)(\n---)', content, re.DOTALL)
    if not fm_match:
        return content
    fm = fm_match.group(2)
    m = re.search(rf'^{re.escape(key)}:[ \t]*.*$', fm, re.MULTILINE)
    if m:
        end = m.end() + _block_list_len(fm, m.end())
        new_fm = fm[:m.start()] + f'{key}: {value}' + fm[end:]
    elif insert_before_close:
        new_fm = fm + f'\n{key}: {value}'
    else:
        return content
    return content[:fm_match.start(2)] + new_fm + content[fm_match.end(2):]


def get_key(content: str, key: str) -> str | None:
    """Read a frontmatter key. Frontmatter only — a `status:` line in the body
    is prose, not metadata. Handles both `key: v` and `key:\\n  - v`."""
    fm = _frontmatter(content)
    m = re.search(rf'^{re.escape(key)}:[ \t]*(.*)$', fm, re.MULTILINE)
    if not m:
        return None
    inline = m.group(1).strip().strip("\"'")
    if inline:
        return inline
    for line in fm[m.end():].split("\n")[1:]:
        if re.match(r'^[ \t]+-\s', line):
            return re.sub(r'^[ \t]+-\s+', '', line).strip().strip("\"'")
        break
    return None


def book_notes() -> list[Path]:
    """Real book notes only.

    Syncthing leaves `.sync-conflict-<stamp>-<device>.md` copies beside the
    notes, often carrying the same hardcoverBookId as the real one. A plain
    `*.md` glob picks them up, so the id index would resolve to whichever copy
    the filesystem happened to yield last and the sync would read (and write) a
    stale conflict copy as if it were the canonical note. Sorted so the result
    is at least deterministic.
    """
    return sorted(p for p in BOOKS_DIR.glob("*.md")
                  if ".sync-conflict-" not in p.name)


def label(path: Path) -> str:
    """A note's name for messages, without a leading emoji or symbol."""
    return re.sub(r"^[^\w(\[\"']+", "", path.stem).strip() or path.stem


def norm(v) -> str | None:
    """Empty string, whitespace and None all mean 'unset'."""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


# ── Review block ──────────────────────────────────────────────────────────────

def get_block(content: str, open_m: str, close_m: str) -> str | None:
    m = re.search(re.escape(open_m) + r'\n?(.*?)\n?' + re.escape(close_m),
                  content, re.DOTALL)
    return norm(m.group(1)) if m else None


def set_block(content: str, open_m: str, close_m: str,
              heading: str, text: str) -> str:
    """Replace the delimited block, or append a section holding it."""
    block = f"{open_m}\n{text}\n{close_m}"
    if open_m in content and close_m in content:
        return re.sub(re.escape(open_m) + r'.*?' + re.escape(close_m),
                      lambda _: block, content, count=1, flags=re.DOTALL)
    # Never rewrite existing prose: add the section at the end of the note.
    sep = "" if content.endswith("\n") else "\n"
    return f"{content}{sep}\n{heading}\n\n{block}\n"


def get_review(content: str) -> str | None:
    return get_block(content, REVIEW_OPEN, REVIEW_CLOSE)


def set_review(content: str, text: str) -> str:
    return set_block(content, REVIEW_OPEN, REVIEW_CLOSE, "## Review", text)


def get_notes(content: str) -> str | None:
    return get_block(content, NOTES_OPEN, NOTES_CLOSE)


def set_notes(content: str, text: str) -> str:
    return set_block(content, NOTES_OPEN, NOTES_CLOSE,
                     "## Private Notes (Hardcover)", text)


# ── Value conversion ──────────────────────────────────────────────────────────

def hc_rating_to_vault(rating) -> str | None:
    """Hardcover 0.5-5 → the vault's scale (10-point unless rating_scale = 5)."""
    if rating is None:
        return None
    v = float(rating) * (RATING_SCALE / 5)
    return str(int(v)) if v == int(v) else str(v)


def vault_rating_to_hc(rating) -> float | None:
    """The vault's scale → Hardcover 0.5-5, clamped and snapped to 0.5 steps."""
    try:
        r = float(str(rating).strip())
    except (TypeError, ValueError):
        return None
    hc = round(r / (RATING_SCALE / 5) * 2) / 2
    return min(5.0, max(0.5, hc))


def active_read(ub: dict) -> dict | None:
    """The read row that best represents where this book actually is.

    A book can carry several rows -- Hardcover's own app creates one, an
    e-reader plugin another, and older versions of this script added more.
    Taking `unfinished[-1]` is wrong: a book with a FINISHED 384-page read plus
    a stray unfinished 23-page row reads as 6%, which gets written to the note,
    and then the note's 100% is pushed back up -- a loop with a notification
    every run.

    Rules, in order:
      * a finished row means the book is done — report the furthest one
      * otherwise report the furthest-along unfinished row, not the newest
    Progress only ever moves forward within a read, so "furthest wins" is the
    only reading that cannot oscillate.
    """
    reads = [r for r in (ub.get("user_book_reads") or []) if r]
    if not reads:
        return None
    unfinished = [r for r in reads if not r.get("finished_at")]
    # A re-read is an old finished row PLUS a live one. Preferring finished rows
    # unconditionally reported 100% forever and permanently disabled progress
    # sync for that book. An in-progress row that is not merely a stale stub
    # (the 23-page ghost above) means an active read.
    if unfinished:
        furthest_unfinished = max(unfinished, key=lambda r: r.get("progress_pages") or 0)
        finished_max = max((r.get("progress_pages") or 0
                            for r in reads if r.get("finished_at")), default=0)
        if (furthest_unfinished.get("progress_pages") or 0) >= finished_max:
            return furthest_unfinished
    finished = [r for r in reads if r.get("finished_at")]
    pool = finished or unfinished
    if not pool:
        return None
    return max(pool, key=lambda r: r.get("progress_pages") or 0)


def hc_progress_pages(ub: dict) -> int | None:
    r = active_read(ub)
    return (r or {}).get("progress_pages")


def is_finished(ub: dict) -> bool:
    """True when the book is done — i.e. a finished read exists AND no live
    re-read has overtaken it. Must agree with active_read(), or progress is
    gated on one view while being read from another."""
    reads = [r for r in (ub.get("user_book_reads") or []) if r]
    if not any(r.get("finished_at") for r in reads):
        return False
    row = active_read(ub) or {}
    return bool(row.get("finished_at"))


def progress_percent(ub: dict) -> int | None:
    pages = (ub.get("edition") or {}).get("pages")
    pp = hc_progress_pages(ub)
    if not pages or not pp:
        return None
    return min(100, round(pp / pages * 100))


def progress_written_elsewhere(note: str) -> bool:
    """Does another tool own `progress:` in this note?

    Only when the config says one exists (`progress_written_by_other_tool`),
    and then either for every note or, when `progress_marker` is set, only for
    the notes that tool has marked as its own."""
    if not OTHER_PROGRESS:
        return False
    return OTHER_PROGRESS_MARKER in note if OTHER_PROGRESS_MARKER else True


def should_pull_progress(note: str, pct: int | None, finished: bool) -> bool:
    """Should Hardcover's percentage be written into this note's `progress:`?

    No for a finished book, no when Hardcover has nothing, no when the note
    already says so, and NO for a note whose progress another tool writes: that
    tool re-asserts the device's current position on every one of its runs, so
    any pull that disagrees with it is a loop (see FIELDS). For every other
    note: only if Hardcover is at least as far along as the note.
    """
    if finished or pct is None:
        return False
    if progress_written_elsewhere(note):
        return False
    cur = get_key(note, K["progress"])
    if cur == f"{pct}%":
        return False
    v = norm(cur)
    m = re.match(r'(\d+)', v) if v else None
    v_num = int(m.group(1)) if m else None
    return v_num is None or pct >= v_num


# ── Three-way merge ───────────────────────────────────────────────────────────

def merge3(base, vault, hc):
    """Decide who wins for one field. Returns (action, value).

    action is one of: noop, push (vault→hc), pull (hc→vault), conflict.
    """
    if vault == hc:
        return ("noop", vault)
    if base is None:
        # Never seen this field before: accept whichever side actually has data.
        # If both do and they disagree, that is a real conflict, not a guess.
        if vault is None:
            return ("pull", hc)
        if hc is None:
            return ("push", vault)
        return ("conflict", None)
    if vault != base and hc == base:
        return ("push", vault)
    if hc != base and vault == base:
        return ("pull", hc)
    return ("conflict", None)


# ── Note creation (Book Search plugin shape) ──────────────────────────────────

def short_title(title: str) -> str:
    return re.split(r'[:—–]', title)[0].strip()


def safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', '', s).strip()


def hc_genre(ub: dict) -> str:
    """First Hardcover genre, the way a Book Search plugin note carries one.

    `cached_tags` is a dict of tag-type -> list, e.g. Genre / Mood / Tag /
    Content Warning. A note made by the Book Search plugin carries exactly one
    genre word as a tag (Fiction, History...), from Google Books' category, so
    take the first and skip Hardcover's generic buckets, which are never the
    useful label.
    """
    tags = (ub["book"].get("cached_tags") or {})
    if not isinstance(tags, dict):
        return ""
    generic = {"nonfiction", "non-fiction", "fiction/general", "general"}
    for entry in tags.get("Genre", []):
        name = (entry or {}).get("tag", "").strip()
        if name and name.lower() not in generic and len(name) < 30:
            return name
    return ""


def cover_url(ub: dict) -> str:
    img = ub["book"].get("cached_image") or {}
    return img.get("url", "") if isinstance(img, dict) else ""


def yaml_str(v) -> str:
    """Quote only when YAML would otherwise misread the value."""
    v = "" if v is None else str(v).replace("\n", " ").strip()
    if not v:
        return '""'
    if v[0] in "[{&*!|>%@`'\"" or ": " in v or v.endswith(":") or "#" in v:
        return '"' + v.replace('"', "'") + '"'
    return v


def make_note(ub: dict) -> tuple[str, str]:
    """Build a book note matching what the Obsidian Book Search plugin produces.

    A bare stub (no cover, no publisher, no genre, no description) renders as a
    blank card in a Bases cards view built on `coverUrl`. Hardcover carries every
    field the plugin gets from Google Books, so the note is built from that
    rather than from title/author alone.
    """
    book = ub["book"]
    ed = ub.get("edition") or {}
    authors = [c["author"]["name"] for c in book.get("contributions", [])
               if c.get("author")]
    author = authors[0] if authors else "Unknown"
    title = short_title(book["title"])
    date = (book.get("release_date") or "")[:10]
    # Hardcover occasionally carries a nonsense release_date (0023-01-01, say).
    # An absurd year would be baked into the filename forever, so drop it and
    # fall back to the blank-date form.
    if date[:4].isdigit() and not (1000 <= int(date[:4]) <= 2100):
        date = ""
    filename = safe_filename(render_template(
        FILENAME, {"title": title, "author": author, "date": date}) + ".md")

    status = STATUS_MAP.get(ub["status_id"], "to-read")
    rating = hc_rating_to_vault(ub.get("rating")) or ""
    genre = hc_genre(ub)
    cover = cover_url(ub)
    pages = ed.get("pages") or book.get("pages") or ""
    publisher = ((ed.get("publisher") or {}) or {}).get("name") or ""
    subtitle = book.get("subtitle") or ""
    # Some Hardcover records repeat the title in the subtitle field.
    if subtitle.strip().casefold() == book["title"].strip().casefold() \
            or subtitle.strip().casefold() == title.strip().casefold():
        subtitle = ""
    slug = book.get("slug") or ""
    link = f"https://hardcover.app/books/{slug}" if slug else ""
    description = (book.get("description") or "").strip()

    tags = ["books", "references"] + ([genre] if genre else ["hardcover"])
    tag_lines = "\n".join(f"  - {t}" for t in tags)

    fm = [
        "type: book",
        f"title: {yaml_str(title)}",
        f"subtitle: {yaml_str(subtitle)}",
        f"author: {yaml_str(author)}",
        f"authors_str: {yaml_str(', '.join(authors))}",
    ]
    if genre:
        fm += [f"category: {yaml_str(genre)}",
               f"categories_str: {yaml_str(genre)}"]
    fm += [
        f"publisher: {yaml_str(publisher)}",
        f"publishDate: {yaml_str(date)}",
        f'totalPage: "{pages}"',
        f'isbn10: "{ed.get("isbn_10") or ""}"',
        f'isbn13: "{ed.get("isbn_13") or ""}"',
        # The key the sync matches notes on -- without it this note is invisible
        # to every later run.
        f"{K['bookId']}: {ub['book_id']}",
    ]
    if link:
        fm.append(f"link: {link}")
    if cover:
        # A Bases cards view renders from this key -- without it the book
        # shows up as a blank tile.
        fm.append(f"coverUrl: {cover}")
    fm += [
        'description: ""',
        'categories: "[[Books]]"',
        f'{K["consuming"]}: {"true" if ub["status_id"] == 2 else "false"}',
        f'{K["read"]}: {"true" if ub["status_id"] == 3 else "false"}',
        f"{K['status']}: {status}",
        f"{K['rating']}: {rating}",
        "tags:",
        tag_lines,
    ]

    header = [f"# {title}"]
    if subtitle:
        header.append(f"*{subtitle}*")
    header.append(f"**By:** {', '.join(authors) or author}")
    published = f"**Published:** {date}"
    if pages:
        published += f" \u00b7 {pages} pages"
    header.append(published + "  ")
    if publisher:
        header.append(f"**Publisher:** {publisher}")
    header += ["**Status:**   ", "**My rating:**   "]
    if genre:
        header.append(f"**Categories:** {genre}  ")
    if link:
        header.append(f"**Source:** {link}  ")

    body = [f"![cover|200]({cover})", ""] if cover else []
    body += header + ["", "---", "", "## Summary", description, "",
                      "## Highlights", "", "", "## Notes", "-", "",
                      "## Review", "", REVIEW_OPEN, "", REVIEW_CLOSE, "",
                      "## Private Notes (Hardcover)", "", NOTES_OPEN, "",
                      NOTES_CLOSE, ""]

    meta = ["---", "#### Metadata"]
    if ed.get("isbn_10"):
        meta.append(f'- **ISBN-10:** {ed["isbn_10"]}')
    if ed.get("isbn_13"):
        meta.append(f'- **ISBN-13:** {ed["isbn_13"]}')
    if publisher:
        meta.append(f"- **Publisher:** {publisher}")
    if len(meta) > 2:
        body += meta

    content = "---\n" + "\n".join(fm) + "\n---\n\n" + "\n".join(body).rstrip() + "\n"
    return filename, stamp_created_tag(content)


# ── Baseline ──────────────────────────────────────────────────────────────────

def load_baseline() -> tuple[dict, bool]:
    """Returns (books_by_id, is_first_run)."""
    try:
        d = json.loads(BASELINE.read_text())
        return d.get("books", {}), False
    except Exception:
        return {}, True


def save_baseline(books: dict):
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    tmp = BASELINE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({
        "version": 1,
        "synced_at": datetime.now().isoformat(timespec="seconds"),
        "books": books,
    }, indent=1, ensure_ascii=False))
    tmp.replace(BASELINE)


# ── Main ──────────────────────────────────────────────────────────────────────

def configure(cfg):
    global BOOKS_DIR, BASELINE, FAILURES, RATING_SCALE, FILENAME
    global OTHER_PROGRESS, OTHER_PROGRESS_MARKER
    check_book_writers(cfg)
    K.update(cfg.keys(SECTION, HARDCOVER_KEYS))
    BOOKS_DIR = cfg.vault_path(cfg.get(SECTION, "books_folder", "Reference/books"))
    BASELINE = cfg.state_dir / "hardcover-baseline.json"
    FAILURES = cfg.state_dir / "hardcover-sync.failures"
    RATING_SCALE = int(cfg.get(SECTION, "rating_scale", 10))
    if RATING_SCALE not in (5, 10):
        sys.exit("[hardcover] rating_scale must be 5 or 10")
    FILENAME = cfg.get(SECTION, "filename", FILENAME)
    OTHER_PROGRESS = bool(cfg.get(SECTION, "progress_written_by_other_tool", False))
    OTHER_PROGRESS_MARKER = str(cfg.get(SECTION, "progress_marker", "") or "")


def main():
    global WRITES_ALLOWED
    ap = argparse.ArgumentParser(description="Two-way sync between Hardcover and book notes")
    add_config_arg(ap)
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would change on both sides, write nothing anywhere")
    ap.add_argument("--no-create", action="store_true", help="never create notes")
    ap.add_argument("--pull-only", action="store_true",
                    help="never write to Hardcover, only into the notes")
    ap.add_argument("--reseed-baseline", action="store_true",
                    help="discard the baseline and re-seed it from Hardcover")
    ap.add_argument("--max-writes", type=int, default=None,
                    help=f"cap Hardcover writes per run (default {MAX_WRITES})")
    args = ap.parse_args()

    cfg = load_config(args.config)
    configure(cfg)
    if args.max_writes is None:
        args.max_writes = int(cfg.get(SECTION, "max_writes", MAX_WRITES))
    if not BOOKS_DIR.is_dir():
        sys.exit(f"hardcover-sync: books folder {BOOKS_DIR} does not exist")

    api_key = get_api_key(cfg)
    try:
        library = fetch_library(api_key)
    except (OSError, ValueError, RuntimeError, LookupError, TypeError) as e:
        # Hardcover unreachable, 401, or bad JSON. A run that dies with a
        # traceback into a cron log tells nobody. So: one clean log line per
        # run, and a single message after FAIL_NOTIFY_AFTER consecutive
        # failures (a real outage or a revoked key, not a blip), repeated daily
        # at a half-hourly cron.
        n = _bump_failures()
        log(f"Hardcover fetch failed ({n} in a row): {e}")
        if n == FAIL_NOTIFY_AFTER or n % 48 == 0:
            notify("Hardcover sync down",
                   f"{n} consecutive fetch failures, last: {e}")
        sys.exit(1)
    _clear_failures()
    log(f"Fetched {len(library)} books from Hardcover")

    baseline, first_run = load_baseline()
    if args.reseed_baseline:
        baseline, first_run = {}, True
    seeding = first_run
    if seeding:
        log("No baseline found — seeding from Hardcover, pull-only this run.")

    push_allowed = not (args.pull_only or seeding)
    WRITES_ALLOWED = push_allowed and not args.dry_run

    # Index notes by hardcoverBookId
    notes_by_id = {}
    for path in book_notes():
        content = path.read_text(encoding="utf-8")
        bid = get_key(content, K["bookId"])
        if bid and bid.isdigit():
            notes_by_id[int(bid)] = path

    # Start from the existing baseline rather than {}. Every `continue` below
    # (no note, --no-create, skipped create) would otherwise drop that book's
    # entry, and a book with no baseline is treated as first-seen — which
    # silently resolves any later conflict in Hardcover's favour. Also protects
    # against a partial API response wiping history for every absent book.
    new_baseline = dict(baseline)
    updated, created, pushed, conflicts, published = [], [], [], [], []
    writes = 0

    for ub in library:
        bid = ub["book_id"]
        ub_id = ub["id"]
        key = str(bid)
        base = baseline.get(key, {})
        path = notes_by_id.get(bid)

        hc_status  = STATUS_MAP.get(ub["status_id"], "to-read")
        hc_rating  = hc_rating_to_vault(ub.get("rating"))
        hc_review  = norm(ub.get("review_markdown"))
        hc_notes   = norm(ub.get("private_notes"))

        # ── Book with no note yet: create it, mirror Hardcover ─────────────
        if path is None:
            if args.no_create:
                continue
            filename, content = make_note(ub)
            target = BOOKS_DIR / filename
            if target.exists():
                log(f"  Skip create (file exists, no id match): {filename}")
                continue
            if args.dry_run:
                print(f"CREATE {filename}")
            else:
                target.write_text(content, encoding="utf-8")
                created.append(short_title(ub["book"]["title"]))
                log(f"  Created: {filename}")
            new_baseline[key] = {"rating": hc_rating, "status": hc_status,
                                 "review": hc_review, "notes": hc_notes}
            continue

        content = path.read_text(encoding="utf-8")
        new = content
        changes, hc_obj = [], {}
        book_conflict = False

        v_status = norm(get_key(new, K["status"]))
        v_rating = norm(get_key(new, K["rating"]))
        v_review = get_review(new)
        v_notes  = get_notes(new)

        # ── privacy, first and on its own ─────────────────────────────────
        # Sent as a separate mutation ahead of everything else: bundling it with
        # the status push would still leave the progress upsert below racing it,
        # and progress landing on a public book is the exact thing the key is
        # for. Cheap — it only fires when the note and Hardcover disagree.
        v_privacy = norm(get_key(new, K["privacy"]))
        if v_privacy:
            want = PRIVACY_MAP.get(v_privacy.lower())
            if want is None:
                log(f"  Bad {K['privacy']} '{v_privacy}' in {path.name} "
                    f"— expected one of {sorted(PRIVACY_MAP)}")
            elif ub.get("privacy_setting_id") != want:
                if args.dry_run:
                    print(f"PRIVACY {path.name}: → {v_privacy} ({want})")
                elif push_allowed and writes < args.max_writes:
                    err = push_user_book(api_key, ub_id,
                                         {"privacy_setting_id": want})
                    writes += 1
                    time.sleep(WRITE_DELAY_S)
                    if err:
                        # Do not push anything else to a book we failed to hide.
                        log(f"  Privacy push FAILED {path.name}: {err} "
                            f"— skipping all other pushes for this book")
                        new_baseline[key] = base or {}
                        continue
                    log(f"  Privacy {path.name} → {v_privacy}")
                    pushed.append(f"{label(path)} (privacy={v_privacy})")

        # ── status ────────────────────────────────────────────────────────
        act, val = merge3(base.get("status"), v_status, hc_status)
        final_status = hc_status
        if act == "pull":
            new = set_key(new, K["status"], val)
            changes.append(f"status→{val}")
            final_status = val
        elif act == "push" and val in STATUS_ID:
            hc_obj["status_id"] = STATUS_ID[val]
            final_status = val
        elif act == "conflict":
            conflicts.append(f"{label(path)}: status "
                             f"vault={v_status} hardcover={hc_status}")
            book_conflict = True
            final_status = v_status or hc_status
        else:
            final_status = val or hc_status

        # `read` / `consuming` are projections of status, never merged.
        read_val = "true" if final_status == "read" else "false"
        if get_key(new, K["read"]) not in (read_val, None):
            new = set_key(new, K["read"], read_val, insert_before_close=False)
            changes.append(f"read→{read_val}")
        consuming_val = "true" if final_status == "reading" else "false"
        if get_key(new, K["consuming"]) not in (consuming_val, None):
            new = set_key(new, K["consuming"], consuming_val,
                          insert_before_close=False)
            changes.append(f"consuming→{consuming_val}")

        # ── rating ────────────────────────────────────────────────────────
        act, val = merge3(base.get("rating"), v_rating, hc_rating)
        final_rating = hc_rating
        if act == "pull":
            if val is not None:
                new = set_key(new, K["rating"], val)
                changes.append(f"rating→{val}")
            elif base.get("rating") is not None and v_rating is not None:
                # Deleted on Hardcover. Without clearing it here the note keeps
                # the old value while the baseline records None, and the next
                # run reads that as a fresh vault edit and PUSHES the rating
                # back — resurrecting a rating the user deleted. Same shape as
                # the review/notes deletion bug.
                new = set_key(new, K["rating"], "")
                changes.append("rating cleared (deleted on hardcover)")
            final_rating = val
        elif act == "push":
            if val is None:
                # Cleared in the note and nothing pushed, so Hardcover still
                # holds its value — record THAT, not None. Recording None makes
                # the next run read it as an hc-side change and pull the rating
                # back in, destroying the user's edit. (The status branch below
                # already falls through to `val or hc_status` and is correct.)
                final_rating = hc_rating
            else:
                hc_val = vault_rating_to_hc(val)
                if hc_val is not None:
                    hc_obj["rating"] = hc_val
                    final_rating = val
        elif act == "conflict":
            conflicts.append(f"{label(path)}: rating "
                             f"vault={v_rating} hardcover={hc_rating}")
            book_conflict = True
            final_rating = v_rating
        else:
            final_rating = val

        # ── review ────────────────────────────────────────────────────────
        act, val = merge3(base.get("review"), v_review, hc_review)
        final_review = hc_review
        # A `val is None` pull means the value was DELETED on the other side.
        # Blocking that write used to strand the note holding text while the
        # baseline recorded None — so the next run read it as a fresh vault edit
        # and PUSHED it back, republishing a review the user had deleted from
        # their public profile. Deletions now propagate, but only when the
        # baseline confirms there was something there to delete.
        if act == "pull":
            if val is not None:
                new = set_review(new, val)
                changes.append("review←hardcover")
            elif base.get("review") is not None and v_review is not None:
                new = set_review(new, "")
                changes.append("review cleared (deleted on hardcover)")
            final_review = val
        elif act == "push":
            if val is not None:
                hc_obj["review_markdown"] = val
                hc_obj["reviewed_at"] = datetime.now().strftime("%Y-%m-%d")
            elif base.get("review") is not None:
                hc_obj["review_markdown"] = ""
            final_review = val
        elif act == "conflict":
            conflicts.append(f"{label(path)}: review edited on both sides")
            book_conflict = True
            final_review = v_review
        else:
            final_review = val

        # ── private notes ─────────────────────────────────────────────────
        act, val = merge3(base.get("notes"), v_notes, hc_notes)
        final_notes = hc_notes
        if act == "pull":
            if val is not None:
                new = set_notes(new, val)
                changes.append("notes←hardcover")
            elif base.get("notes") is not None and v_notes is not None:
                new = set_notes(new, "")
                changes.append("notes cleared (deleted on hardcover)")
            final_notes = val
        elif act == "push":
            if val is not None:
                hc_obj["private_notes"] = val
            elif base.get("notes") is not None:
                hc_obj["private_notes"] = ""
            final_notes = val
        elif act == "conflict":
            conflicts.append(f"{label(path)}: private notes edited on both sides")
            book_conflict = True
            final_notes = v_notes
        else:
            final_notes = val

        # ── progress (monotonic, not three-way) ───────────────────────────
        pct = progress_percent(ub)
        finished = is_finished(ub) or final_status == "read"
        # Pull only when Hardcover is genuinely further along AND no other
        # tool owns `progress:` in this note (see FIELDS and
        # should_pull_progress). Otherwise leave it and push instead.
        if should_pull_progress(new, pct, finished):
            new = set_key(new, K["progress"], f"{pct}%")
            changes.append(f"progress→{pct}%")

        # A finished book has no meaningful "progress" -- leaving a percentage on
        # it would make the push block below try to advance a completed read,
        # and the pull above keep rewriting the note. Tempting to drop the key
        # once it is done, but DO NOT delete `progress:` here. Another tool may own that key and
        # rewrite it from device data; deleting it makes a delete/re-add loop
        # between the two jobs, with a notification every run. For a finished
        # book we simply leave progress alone: not pulled, not pushed, not
        # removed. Whoever else writes it, wins.

        pages = (ub.get("edition") or {}).get("pages")
        v_pct = norm(get_key(new, K["progress"]))
        # Never push progress to a finished book: Hardcover keeps the completed
        # read row, so any push just creates another unfinished one and the pair
        # disagree forever, with a notification every run.
        if push_allowed and pages and v_pct and not finished:
            m = re.match(r'(\d+)', v_pct)
            if m:
                want_pages = round(int(m.group(1)) / 100 * pages)
                have_pages = hc_progress_pages(ub) or 0
                if want_pages > have_pages:
                    read_row = active_read(ub) or {}
                    dates = {"progress_pages": want_pages,
                             "edition_id": read_row.get("edition_id")
                                           or ub.get("edition_id")}
                    existing = bool(read_row.get("id"))
                    if existing:
                        dates["id"] = read_row["id"]
                    else:
                        # A brand-new read row needs a start date.
                        dates["started_at"] = datetime.now().strftime("%Y-%m-%d")
                    if args.dry_run:
                        print(f"PUSH-PROGRESS {path.name}: "
                              f"{have_pages}→{want_pages}p")
                    elif writes < args.max_writes:
                        err = push_progress(api_key, ub_id, dates, existing)
                        writes += 1
                        time.sleep(WRITE_DELAY_S)
                        if err:
                            log(f"  Progress push FAILED {path.name}: {err}")
                        else:
                            pushed.append(f"{label(path)} "
                                          f"(progress→{want_pages}p)")
                            log(f"  Pushed progress {path.name}: {want_pages}p")

        # ── apply ─────────────────────────────────────────────────────────
        # The baseline must record what BOTH SIDES ACTUALLY HOLD, not what this
        # run intended. `final_*` were set to the vault value at merge time, ~80
        # lines above, but the push below can fail or be deferred by the write
        # cap. Recording the intended value then means the next run sees
        # vault == baseline, hc != baseline -> PULL, and Hardcover's older value
        # silently overwrites the user's edit. For prose (review, private notes)
        # that is data loss with no conflict raised and nothing logged.
        push_failed = False
        if hc_obj and push_allowed:
            if args.dry_run:
                print(f"PUSH {path.name}: {hc_obj}")
            elif writes >= args.max_writes:
                log(f"  Write cap ({args.max_writes}) hit — deferring {path.name}")
                hc_obj = {}
                push_failed = True
            else:
                err = push_user_book(api_key, ub_id, hc_obj)
                writes += 1
                time.sleep(WRITE_DELAY_S)
                if err:
                    log(f"  Push FAILED {path.name}: {err}")
                    hc_obj = {}
                    push_failed = True
                else:
                    skip = ("review_markdown", "private_notes")
                    desc = ", ".join(f"{k}={v}" for k, v in hc_obj.items()
                                     if k not in skip)
                    if "private_notes" in hc_obj:
                        desc = (desc + ", private notes" if desc else "private notes")
                    if "review_markdown" in hc_obj:
                        desc = (desc + ", review" if desc else "review")
                    if hc_obj.get("review_markdown"):   # truthy = real text, not a deletion
                        # A review on a public book is a public post. Call that
                        # out by name rather than burying it in the batched
                        # push notification.
                        published.append(label(path))
                    pushed.append(f"{label(path)} ({desc})")
                    log(f"  Pushed {path.name}: {desc}")
        elif hc_obj:
            log(f"  Would push {path.name} but pushes are disabled this run")
            hc_obj = {}
            push_failed = True

        if changes:
            if args.dry_run:
                print(f"UPDATE {path.name}: {', '.join(changes)}")
            else:
                path.write_text(new, encoding="utf-8")
                updated.append(f"{label(path)} ({', '.join(changes)})")
                log(f"  Updated {path.name}: {', '.join(changes)}")

        # Record what both sides now agree on. On a conflict we deliberately
        # keep the OLD baseline so the disagreement is re-detected next run
        # instead of being silently blessed.
        if book_conflict:
            # Keep whatever the baseline held — including nothing. `and base`
            # here used to let a brand-new book's conflict fall through to the
            # else-branch, which wrote the vault value in and let the next run
            # "resolve" the conflict by pulling Hardcover over it.
            new_baseline[key] = base or {}
        elif push_failed:
            # Keep the pre-merge baseline so the pending change is re-detected
            # and retried next run, instead of being reverted.
            new_baseline[key] = base or {}
            log(f"  Baseline held back for {path.name} — push did not land")
        else:
            new_baseline[key] = {"rating": final_rating,
                                 "status": final_status,
                                 "review": final_review,
                                 "notes": final_notes}

    if args.dry_run:
        print(f"(dry run — nothing written; {len(conflicts)} conflicts)")
        for c in conflicts:
            print(f"  CONFLICT {c}")
        return

    save_baseline(new_baseline)

    log(f"Sync done: {len(updated)} updated, {len(created)} created, "
        f"{len(pushed)} pushed, {len(conflicts)} conflicts"
        + (" [seeded baseline]" if seeding else ""))

    if updated:
        notify("Hardcover -> vault", "\n".join(f"- {u}" for u in updated[:15]))
    if pushed:
        notify("Vault -> Hardcover", "\n".join(f"- {p}" for p in pushed[:15]))
    if published:
        notify("Review is now PUBLIC on Hardcover",
               "Published to your profile:\n"
               + "\n".join(f"- {t}" for t in published[:10]))
    if created:
        notify("Hardcover: new note", "\n".join(f"- {t}" for t in created))
    if conflicts:
        for c in conflicts:
            log(f"  CONFLICT {c}")
        notify("Hardcover conflicts, resolve by hand",
               "\n".join(f"- {c}" for c in conflicts[:10]))


if __name__ == "__main__":
    main()
