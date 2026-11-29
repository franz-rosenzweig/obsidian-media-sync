# Who owns which key

This is the long version of the ownership rules in the README. Every script here writes into notes
that I also edit by hand, so each one has a written list of what it may touch, and everything not
on its list is left byte for byte as it was. If you change a key name in the config, the rule
follows the key: it's the line the script owns, whatever it's called.

## The four one-way syncs

| Script | Notes (`type:`) | Keys it owns | How each one moves |
|---|---|---|---|
| `jellyfin-sync.py` | `movie`, `series` | `watched` | false to true, never back |
| | | `consuming` | set while something is part-watched, cleared only when it's finished |
| | | `status` | `to-watch` / `watching` / `watched`, only if the note already has the key |
| | | `lastWatched` | the last day Jellyfin played it |
| | | `episodesWatched` | series only, a high-water mark: never lowered |
| | | `episodesTotal` | series only, the one count that can go down (see below) |
| `navidrome-sync.py` | `musicRelease` | `listened` | false to true, never back |
| | | `status` | `to-listen` / `listened`, only if the note already has the key |
| | | `lastListened` | the last day Navidrome played it |
| | | `playCount` | Navidrome's play count |
| `audiobookshelf-sync.py` | `book` | `listening` | set while an audiobook is part-listened, cleared when it's finished |
| | | `listened` | false to true, never back |
| | | `listenProgress` | 0 to 100, a high-water mark: never lowered |
| | | `lastListened` | the day it was finished, or last played |
| `manga-sync.py` | `manga` | `read` | false to true, never back, and only when the note knows the total |
| | | `consuming` | set when something's been read but it isn't finished |
| | | `chaptersRead` | a high-water mark: never lowered |
| | | `lastRead` | never moves to an earlier day |

The new keys (`lastWatched`, `episodesWatched` and so on) are only ever added to notes that have
activity on the server, so a note for something the server has never seen isn't touched at all.

### Why only forward

None of these servers can see everything. Jellyfin doesn't know about a cinema or a plane,
Navidrome doesn't know about a record player, and a manga folder doesn't know about a paper volume.
A plain mirror would take a note I marked `watched: true` by hand and set it back to false on the
next run. So the one-way scripts only ever advance what a note says, and because of that there's
no direction in which a note can lose: no baseline file and no conflict detection are needed. The
worst that can happen is a note saying `watched` when Jellyfin counted it played (it does that past
90%), which is Jellyfin's judgement and one you accept by using it.

The high-water marks exist for the same reason. Audiobookshelf reports where the playhead is NOW,
which goes back every time you skip back a chapter, and re-reading a manga starts at chapter 1. A
library can also hold only part of a season, or you watched some of it somewhere else, and letting
the server write the lower number would turn "30 episodes in" back into "24 episodes in".

`episodesTotal` is the deliberate exception. It's a denominator, not progress: the season's real
episode count when the note knows it (from MyAnimeList or OMDb) and that number is at least what's
been watched, and otherwise the number of episodes on the server. That can legitimately go down.

`status` is only ever maintained, never introduced. The Media DB templates give new notes a
`status:` line, which would otherwise sit at `to-watch` forever; older notes without one don't
grow one. The matching `**Status:**` line in the body of a new note is written once, when the
note is made, and then left alone like the rest of the body.

### Finding notes

The one-way scripts walk the whole vault for notes whose frontmatter `type:` they handle, instead
of looking in one folder. Notes get refiled, and a script that trusts a fixed path goes quiet the
day its note moves, without telling anyone. Hidden folders, `.trash` and `.obsidian` are skipped,
and so is anything in `ignore_folders` (put your templates folder there, since templates carry a
`type:` too).

## Book notes: two writers, kept apart

Book notes are written by two scripts, on purpose with no key in common:

- `hardcover-sync.py`: `rating`, `status`, `read`, `consuming`, `progress`, the review block and
  the private notes block. Two-way, with a baseline and conflict detection.
- `audiobookshelf-sync.py`: `listening`, `listened`, `listenProgress`, `lastListened`. One-way.

Audiobookshelf must NEVER touch Hardcover's keys. Hardcover's conflict detector compares each note
against its own baseline, so a write by any other script looks exactly like an edit I made by hand,
and it gets pushed up to Hardcover as the truth. That's also why `read` stays Hardcover's word on
whether the BOOK is read, and the audiobook only says what the audio edition did: if finishing an
audiobook should mark the book read, mark it in Hardcover and let the sync bring it back.

Because the key names can be renamed in the config, both scripts check the two lists at start-up
and refuse to run if they share a name.

`progress` is the one key that may have a second owner: an e-reader tool that copies the device's
position into the note. The README explains why that needs `progress_written_by_other_tool`, and
what happens without it.

## Hardcover's own rules

`hardcover-sync.py` keeps a baseline of what the note and Hardcover agreed on after the last run,
and decides per field:

| The note | Hardcover | What happens |
|---|---|---|
| same as Hardcover | | nothing |
| changed | unchanged | pushed to Hardcover |
| unchanged | changed | pulled into the note |
| changed | changed, differently | conflict: neither side is touched, and you're told every run until you fix one by hand |

- `read` and `consuming` aren't merged; they're worked out from `status` (`read` is
  `status: read`, `consuming` is `status: reading`), and only written to notes that already have
  those keys.
- A value deleted on Hardcover is cleared in the note too, but only when the baseline shows there
  was something there to delete. Otherwise the note would keep the old value, the next run would
  read it as a fresh edit, and push it back, bringing back a rating or a review you deleted.
- If a push fails or is put off by the write cap, the baseline for that book is held back, so the
  change is tried again next run instead of being undone by a pull.
- On a conflict the old baseline is kept on purpose, so the disagreement is found again next run
  instead of being quietly accepted.
- `progress` isn't merged three ways. It's pushed up when the note is further along than
  Hardcover, pulled down only when Hardcover is further along and no other tool owns the key in that
  note, and never touched on a finished book.
- `hardcoverPrivacy` is read, never written: the note says what the book's visibility on Hardcover
  should be, and it's applied before any other push for that book.
- Notes are matched on `hardcoverBookId` only, in the books folder. Syncthing conflict copies
  (`.sync-conflict-...`) are skipped, so a stale copy is never read or written as if it were the
  real note.
- When a key holds a YAML list (`status:` with `- read` on the next line), the whole list is
  replaced, never just the first line, which would leave a stray `- read` behind for Obsidian to
  fold into `status: read - read`.

## When "will retry" stops being an answer

A metadata lookup that fails (Jikan down, AniList slow) is retried on the next run, and that's
usually the end of it. But a lookup can also fail on EVERY run for weeks. So each script that
retries counts consecutive failed runs per title in its state file, and after 10 in a row (about
five hours at a half-hourly cron) it sends one message. It's only marked as told if the message
went through, and if the title recovers and later fails again, it's reported afresh. This is kept
apart from "already reported as unmatched", because a title reported once for one reason must not
then fail in silence for another.

## Debugging

```bash
jellyfin-sync.py --dry-run               # changes nothing, prints every change it would make
jellyfin-sync.py --explain "some title"  # how one title resolves, and why
manga-sync.py --explain "some series"
navidrome-sync.py --min-plays 2          # make notes from plays as well as stars
hardcover-sync.py --dry-run              # what would be pushed, pulled, created, and any conflicts
```

Logs are in `state_dir/logs/<script>.log`, state in `state_dir/<script>.json`.
