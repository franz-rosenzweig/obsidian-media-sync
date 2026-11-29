# Obsidian media sync

I keep a note in Obsidian for every film and show I watch, the albums I like, the books I read and
the manga on my shelf, and I wanted those notes to keep themselves up to date. The servers I already
run know what I watched and read: Jellyfin, Navidrome, Audiobookshelf, Komga and Hardcover. These
scripts copy that into the notes' frontmatter, so a note says `watched: true` or
`listenProgress: 45` without me typing it, and a note appears for something I've started that
didn't have one yet.

I run them from cron on a small Linux server at home, next to the servers they read. They aren't
part of any of those projects and aren't made by their authors.

The part that took the most care is that I ALSO edit these notes by hand. I mark films I saw in a
cinema, I rate things, I write in the body. A sync that mirrors a server would undo all of that the
next time it ran, because Jellyfin can't see a cinema and Navidrome can't see a record player. So
each script owns a short, named list of frontmatter keys and never touches anything else, and the
one-way ones only ever move FORWARD: they can mark something watched, but never unwatched, and a
count never goes down. That's what makes it safe to run them every half hour against hundreds of
notes I also edit myself.

## What's in here

| Script | Reads from | Notes it looks after | Keys it owns |
|---|---|---|---|
| `jellyfin-sync.py` | Jellyfin's API | `type: movie`, `type: series` | `watched` `consuming` `status` `lastWatched` `episodesWatched` `episodesTotal` |
| `navidrome-sync.py` | Navidrome's database, read-only | `type: musicRelease` | `listened` `status` `lastListened` `playCount` |
| `audiobookshelf-sync.py` | Audiobookshelf's database, read-only | `type: book` | `listening` `listened` `listenProgress` `lastListened` |
| `manga-sync.py` | a manga folder + Komga's read state | `type: manga` | `read` `consuming` `chaptersRead` `lastRead` |
| `hardcover-sync.py` | Hardcover's API, TWO-WAY | book notes with a `hardcoverBookId` | `rating` `status` `read` `consuming` `progress` + a review block and a private notes block |

Every key name can be changed in the config. The shared pieces are `vault_notes.py` (finding notes,
changing frontmatter, state, notifications), `media_meta.py` (anime and manga metadata from
MyAnimeList, through Jikan, with AniList as a fallback) and `manga_files.py` (reading volume and
chapter numbers out of file names, Komga, MangaDex). `templates/` holds the note templates used when
a vault has none of its own.

## How the notes are shaped

The notes follow what the [Media DB](https://github.com/mProjectsCode/obsidian-media-db-plugin)
plugin makes (films, shows, albums, manga) and what the Book Search plugin makes (books), because
that's how mine were made. A film note the script can work with looks like this:

```yaml
---
type: movie
title: "The Example Picture"
year: "1999"
dataSource: "OMDbAPI"
id: "tt0000001"
watched: false
status: to-watch
rating: 8
---
```

After Jellyfin has played it, the next run changes `watched` to `true`, `status` to `watched` and
adds `lastWatched: 2026-03-14`. The rating, the title, the body and every other line come back
byte for byte the same.

Notes are matched on their ids first: the IMDb id for OMDb notes, the MyAnimeList id for anime and
manga, the MusicBrainz release-group id for albums, the ISBN for audiobooks and `hardcoverBookId`
for Hardcover. When there's no id, a normalised title (plus the year or the artist) is used, and
only when it's unique. The one-way scripts find notes by walking the whole vault for their
frontmatter `type:`, not by looking in one folder, which means you can move notes around and
nothing breaks.

When something has no note yet, `jellyfin-sync`, `navidrome-sync` and `manga-sync` make one, from
OMDb (films and shows), MyAnimeList (anime and manga) or the album's own tags. New notes go in the
folder, with the template and the file name, that the Media DB plugin is set up with, if your vault
has it, and otherwise what the config says. `hardcover-sync` makes notes for books on your
Hardcover shelves that don't have one. `audiobookshelf-sync` never makes notes; it reports
audiobooks it can't place instead.

## The ownership rules

These are the whole point, so here they are in plain words. There's a longer version, key by key,
in [docs/ownership.md](docs/ownership.md).

1. **Each script owns a named handful of keys.** It changes those lines and only those lines.
   Everything else in the frontmatter and the whole body is left exactly as it was.
2. **The four one-way scripts only advance.** `watched`, `listened` and `read` go from false to true
   and never back. `episodesWatched`, `chaptersRead` and `listenProgress` are high-water marks, so
   skipping back in an audiobook or re-reading a manga from chapter 1 never lowers them. `lastRead`
   never moves to an earlier day. This is why they need no baseline and no conflict detection:
   there's no direction in which a note can lose something you set by hand.
3. **`status` is kept up to date, never added.** A note that has a `status:` key gets it updated;
   a note that doesn't, doesn't grow one.
4. **Book notes have two writers, and their keys never overlap.** Hardcover owns `rating`,
   `status`, `read`, `consuming` and `progress`; Audiobookshelf owns `listening`, `listened`,
   `listenProgress` and `lastListened`. This matters more than it looks: Hardcover's sync compares
   the note against its own record of the last run, so ANY other script writing one of its keys
   would look like your edit and get pushed up to Hardcover. If you rename keys so the two lists
   overlap, both scripts refuse to run.
5. **Hardcover never resolves a conflict by itself.** If a value changed in the note AND on
   Hardcover since the last run, it leaves both alone and tells you.

## What you need

- Python 3.11 or newer and PyYAML (`pip install -r requirements.txt`).
- For Jellyfin: an API key (Dashboard, API Keys) and the name of the user whose history counts. To
  make notes for films and shows it also needs an [OMDb](https://www.omdbapi.com) key; if the Media
  DB plugin already has one, that's used.
- For Navidrome and Audiobookshelf: read access to their SQLite database files. They're opened
  read-only and immutable, so there's no password to store and no way to write to them.
- For manga: the library folder, laid out one folder per series, and a Komga API key for each Komga
  account you read as (Komga keeps read progress per user).
- For Hardcover: an API key from hardcover.app (Settings, API).

You only need the parts you use. Each script reads its own section of the config and nothing else.

## Setting it up

```bash
git clone https://github.com/franz-rosenzweig/obsidian-media-sync
cd obsidian-media-sync
pip install -r requirements.txt
cp config.example.toml config.toml     # then fill in your vault and servers
```

The API keys can go in `config.toml` or in the environment (`JELLYFIN_API_KEY`, `OMDB_API_KEY`,
`HARDCOVER_API_KEY`, `KOMGA_API_KEYS`), whichever you prefer. `config.toml` is ignored by git.

Then try each one with `--dry-run` first. It prints every change it would make and changes nothing,
in the notes or on the servers:

```bash
python3 jellyfin-sync.py --dry-run
python3 navidrome-sync.py --dry-run
python3 audiobookshelf-sync.py --dry-run
python3 manga-sync.py --dry-run
python3 hardcover-sync.py --dry-run
```

When that looks right, add them to cron. `flock` keeps two runs of the same script from
overlapping:

```
7,37 * * * *  flock -n /tmp/jellyfin-sync.lock  python3 /path/to/obsidian-media-sync/jellyfin-sync.py --quiet  >> ~/media-sync.log 2>&1
12 * * * *    flock -n /tmp/navidrome-sync.lock python3 /path/to/obsidian-media-sync/navidrome-sync.py --quiet >> ~/media-sync.log 2>&1
22 * * * *    flock -n /tmp/manga-sync.lock     python3 /path/to/obsidian-media-sync/manga-sync.py --quiet     >> ~/media-sync.log 2>&1
32 * * * *    flock -n /tmp/abs-sync.lock       python3 /path/to/obsidian-media-sync/audiobookshelf-sync.py --quiet >> ~/media-sync.log 2>&1
*/30 * * * *  flock -n /tmp/hardcover-sync.lock python3 /path/to/obsidian-media-sync/hardcover-sync.py >> ~/media-sync.log 2>&1
```

If the vault syncs to other devices (Syncthing, Obsidian Sync), run the scripts on ONE machine
only. Two copies writing the same notes is how you get conflict files.

## Using it

All five take `--config PATH` (or the `MEDIA_SYNC_CONFIG` variable) and `--dry-run`. The others:

- `jellyfin-sync.py --explain "title"` shows how one title resolves: what Jellyfin knows, which note
  it matched and why, and what would change. Nothing is written. `--no-create` never makes notes,
  `--max-writes` and `--max-creates` cap a run, `--user` picks a different Jellyfin user.
- `navidrome-sync.py --min-plays 2` also makes notes for albums played at least twice, not only the
  starred ones. (`min_plays` in the config does the same.)
- `manga-sync.py --explain "series"` does the same as Jellyfin's for one series folder.
- `hardcover-sync.py --pull-only` brings Hardcover's changes into the notes and never writes to
  Hardcover. `--reseed-baseline` throws the baseline away and starts again from Hardcover, as on
  the first run.
- `--quiet` prints only the summary line, `--no-notify` sends no messages.

## Hardcover, both ways

Hardcover is the one that writes back. If I rate a book in its note, the rating goes up to
Hardcover; if I mark it read in the Hardcover app, the note follows. To tell which side changed,
the script keeps a baseline file (`hardcover-baseline.json` in the state folder) with what both
sides agreed on after the last run, and compares three values for every field: the note now,
Hardcover now, and the baseline. One side changed: that side wins. Both changed to different
things: it's a conflict, nothing is touched, and you get a message until you fix one side by hand.

A few things to know:

- **The first run never writes to Hardcover.** With no baseline yet, it pulls only and records
  what Hardcover has. Otherwise every note's state would be pushed up as if you'd just edited it.
- **`--dry-run` and `--pull-only` can't write to Hardcover at all.** That's enforced in the one
  function that talks to the API, which refuses to send a change in those runs, not only in the
  places that decide whether to push.
- **A review is a public post.** The block between `<!-- hardcover-review -->` and
  `<!-- /hardcover-review -->` in a note is your Hardcover review, so text you put there shows on
  your profile (you get a separate message saying so). The block between `<!-- hardcover-notes -->`
  and `<!-- /hardcover-notes -->` is Hardcover's private notes. An empty block means "nothing to
  say" and pushes nothing. Notes the script creates get both blocks; in other notes, add the markers
  where you want them.
- **`hardcoverPrivacy: private`** (or `followers`, or `public`) in a note sets that book's
  visibility on Hardcover. The note decides, and it's applied before anything else is pushed for
  that book, so status and progress never land on a book that's still public.
- Writes are capped at 40 a run (`max_writes`) and spaced out, so a bug can't flood the API.
- Ratings in the notes are on a 10-point scale by default (Hardcover's 4.5 stars is a 9). Set
  `rating_scale = 5` if your notes use five.

## When something else writes `progress`

`progress` is the one key that can have two owners. Hardcover pushes a book's progress up from the
note and pulls Hardcover's progress down into it, but only ever FORWARD. If you also have an
e-reader tool that copies the device's position into the note, the two fight: the device reports
where it is NOW, which goes backwards every time you flip back a few pages, Hardcover pulls its
higher number back in, the device writes its lower one again, and that repeats on every run, with a
message each time.

So the config has a setting for it. With `progress_written_by_other_tool = true`, Hardcover never
pulls into `progress` and only pushes from it, which means the device's number is the truth and
Hardcover just follows it up. If that tool marks the notes it handles (a comment it puts around its
highlights, say), put the marker in `progress_marker` and only those notes are left to it; the rest
still pull. A finished book's `progress` is never touched at all, not pulled, not pushed, not
removed, because removing it is its own loop with a tool that writes it back.

## Notifications

When something needs a human (new notes were made, a watched title has no note and no way to make
one, a metadata lookup has failed for hours, Hardcover is down or has a conflict), the scripts run

```
$NOTIFY_CMD "<title>" "<message>"
```

so you can point it at whatever you use: `ntfy publish my-topic`, Apprise, `signal-cli`, a mail
script. Put it in `notify_cmd` in the config or the `NOTIFY_CMD` variable. Without one, messages
go to stderr, which cron mails to you or the log keeps. Routine runs say nothing beyond their
one-line summary.

Things that are only reported once (an unmatched title, a wrong id) are only marked as reported
when the command exits 0, so a message that didn't get through is tried again next run.

## State and logs

Everything the scripts remember is in `state_dir` (default `./state`, ignored by git): one JSON
file per script, Hardcover's baseline, and `logs/`. Deleting a state file is mostly harmless, the
next run works it out again, with three exceptions: Hardcover's baseline (delete it and the next
run seeds a new one, pull-only), `navidrome-sync.json` (it remembers which album notes it made, so
deleting one of those notes sticks; without the file, they come back), and `manga-sync.json`
(MangaDex lookups get done again).

## Things to know

- **Jikan is unreliable.** It's the MyAnimeList API the Media DB plugin uses, and it goes down for
  hours or weeks at a time. When it fails, the metadata comes from AniList instead, reshaped to look
  the same, except the online rating, which is left blank because AniList's score is a different
  crowd's. A lookup that fails is retried next run, and only after 10 failed runs in a row are you
  told about it.
- **Jellyfin's anime ids can be flat wrong**, and a wrong id builds a perfectly formed note for the
  wrong show. So before any anime or manga note is made, the title that comes back is checked
  against the name Jellyfin (or the folder) gave. On a mismatch nothing is made and you're told
  once. Fix it by identifying the item again in Jellyfin, or make the note by hand.
- **Anime seasons:** Jellyfin puts all seasons under one show, MyAnimeList gives each season its
  own entry. So episodes are counted per season for notes with a MyAnimeList id, and a season
  folder whose episode count matches the note's `episodes:` wins when several carry the same id.
- **A partly stocked season is not a finished one.** If the note says 25 episodes and the server
  only has 10, watching all 10 makes it `consuming`, not `watched`.
- **Things with no IMDb or MyAnimeList id** get no note made for them. Make one by hand with
  `dataSource: Jellyfin` and `id:` set to the Jellyfin item id, and it's kept up to date from then on.
- **Deleting a note:** Navidrome remembers the albums it made notes for and won't make them again.
  Jellyfin and manga don't remember, so a note for something you've watched comes back next run.
- **Manga progress comes from the file names, never an app's chapter numbers.** Apps that guess a
  chapter from a file name will take the year in `Some Series v01 (2003).cbz` as chapter 2003. A
  volume file becomes the last chapter of that volume through MangaDex's volume list, and if that
  list looks wrong (too few volumes, numbers out of order), it isn't used and only chapter files
  count. You can give your own volume lists in a series map file; see the top of `manga-sync.py`.
  A manga is only marked `read` when its note knows the total number of chapters and you've reached it.
- **Komga keeps read progress per user,** so give it a key for each account you read as and the
  results are added together.
- **Audiobookshelf podcasts are skipped**, since there's no id to match them on.
- **File names:** a colon in a title becomes " - " ("Star Wars: Episode IV" becomes
  "Star Wars - Episode IV"), the same as the Media DB plugin does.
- **Dates** are written in the machine's local time zone, so set `TZ` in the cron environment if
  the server's isn't yours.

## License

MIT, see [LICENSE](LICENSE).
