#!/usr/bin/env python3
"""
vault_notes.py -- the bits every "<service> -> Obsidian" sync here needs.

Shared by jellyfin-sync.py, navidrome-sync.py, manga-sync.py,
audiobookshelf-sync.py and hardcover-sync.py. It deliberately contains no
knowledge of any service: it reads the config, finds notes, changes a few
frontmatter keys without disturbing anything else, and fails loudly.

THE TWO RULES THE ONE-WAY SYNCS FOLLOW
--------------------------------------
1. Find notes by WALKING THE VAULT for a frontmatter `type:`, never by a fixed
   path. Notes get refiled between folders in Obsidian, and a script that
   trusts one path goes silent the day its note moves, with nobody told.

2. Own a named handful of keys and nothing else. `set_fm_keys` rewrites only
   the lines it is given, so ratings, plots, tags and the whole body come back
   byte-identical -- which is what makes it safe to run one of these every
   half hour against hundreds of notes you also edit by hand.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import unicodedata
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"
CONFIG_ENV = "MEDIA_SYNC_CONFIG"
MEDIADB_CFG = Path(".obsidian") / "plugins" / "obsidian-media-db-plugin" / "data.json"

SKIP_DIRS = {".git", ".trash", ".obsidian", ".stfolder", "node_modules"}

# A frontmatter key name has to be safe inside a regex and on a YAML line.
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

CFG = None  # the loaded Config, set by load_config()


# ── config ────────────────────────────────────────────────────────────────────
class Config:
    """config.toml, read once. Paths in it may be absolute, start with ~, or be
    relative to the folder the config file is in. Secrets can come from the
    environment instead of the file (each script says which variable)."""

    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        try:
            with open(self.path, "rb") as fh:
                self.data = tomllib.load(fh)
        except FileNotFoundError:
            sys.exit(f"no config at {self.path}: copy config.example.toml to config.toml "
                     f"and fill it in (or point {CONFIG_ENV} / --config at yours)")
        except tomllib.TOMLDecodeError as exc:
            sys.exit(f"{self.path}: {exc}")
        self.base = self.path.parent

        if not self.data.get("vault"):
            sys.exit(f"{self.path}: `vault` is not set")
        self.vault = self.path_of(self.data["vault"])
        if not self.vault.is_dir():
            sys.exit(f"{self.path}: vault {self.vault} is not a folder")
        self.state_dir = self.path_of(self.data.get("state_dir") or "state")
        self.log_dir = self.path_of(self.data.get("log_dir") or (self.state_dir / "logs"))
        self.ignore = [str(p).strip("/") for p in self.data.get("ignore_folders") or [] if str(p).strip("/")]
        self.created_tag = str(self.data.get("created_tag") or "").strip()
        self.notify_cmd = os.environ.get("NOTIFY_CMD") or str(self.data.get("notify_cmd") or "")

    def path_of(self, value):
        p = Path(os.path.expanduser(str(value)))
        return p if p.is_absolute() else self.base / p

    def vault_path(self, value):
        """A path inside the vault, unless it is absolute."""
        p = Path(os.path.expanduser(str(value)))
        return p if p.is_absolute() else self.vault / p

    def section(self, name):
        return self.data.get(name) or {}

    def get(self, section, key, default=None):
        value = self.section(section).get(key)
        return default if value in (None, "") else value

    def secret(self, section, key, env):
        """The environment wins, so a key never has to live in the file."""
        return (os.environ.get(env) or str(self.section(section).get(key) or "")).strip()

    def keys(self, section, defaults):
        """The frontmatter key names a script owns, renamed by [<section>.keys]."""
        got = dict(defaults)
        for name, value in (self.section(section).get("keys") or {}).items():
            if name not in defaults:
                sys.exit(f"[{section}.keys]: unknown key {name!r} "
                         f"(this script knows {', '.join(defaults)})")
            if not KEY_RE.match(str(value)):
                sys.exit(f"[{section}.keys]: {value!r} is not a usable frontmatter key name")
            got[name] = str(value)
        if len(set(got.values())) != len(got):
            sys.exit(f"[{section}.keys]: two of them have the same name")
        return got

    def mediadb(self):
        """The Media DB plugin's settings, if the vault has the plugin. New notes
        then land in the folders, with the templates and file names, the plugin
        itself would use."""
        path = self.vault / MEDIADB_CFG
        if path.exists():
            try:
                return json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def new_notes(self, section, kind, default_folder, bundled, default_name, prefix=""):
        """-> (folder, template path, file name template) for creating notes of
        one Media DB kind ("movie", "series", "musicRelease", "manga").

        Each comes from this script's section first (`<prefix>folder`,
        `<prefix>template`, `<prefix>filename`), then the Media DB plugin's own
        settings, then a default. A template that does not exist falls back to
        the copy in templates/ with a warning, rather than failing a run."""
        mdb = self.mediadb()
        folder = self.get(section, f"{prefix}folder") or mdb.get(f"{kind}Folder") or default_folder
        template = self.get(section, f"{prefix}template") or mdb.get(f"{kind}Template") or ""
        name = (self.get(section, f"{prefix}filename") or mdb.get(f"{kind}FileNameTemplate")
                or default_name)
        tpath = self.vault_path(template) if template else TEMPLATES / bundled
        if not tpath.exists():
            print(f"warning: template {tpath} not found, using templates/{bundled}", file=sys.stderr)
            tpath = TEMPLATES / bundled
        return self.vault_path(folder), tpath, name


def load_config(path=None):
    """--config, then $MEDIA_SYNC_CONFIG, then config.toml beside the scripts."""
    global CFG
    CFG = Config(path or os.environ.get(CONFIG_ENV) or HERE / "config.toml")
    return CFG


def add_config_arg(ap):
    ap.add_argument("--config", metavar="PATH",
                    help=f"config file (default: ${CONFIG_ENV}, else config.toml beside the scripts)")


# ── book notes have two writers ───────────────────────────────────────────────
# hardcover-sync.py and audiobookshelf-sync.py both write book notes, and the
# whole arrangement rests on their keys never overlapping: Hardcover's conflict
# detector compares the vault against its own baseline, so anything else that
# writes one of ITS keys reads as your own edit and gets pushed up to Hardcover
# as truth. The key names are configurable, so the split is checked rather than
# assumed. The defaults live here so both scripts agree on them.
HARDCOVER_KEYS = {"rating": "rating", "status": "status", "read": "read",
                  "consuming": "consuming", "progress": "progress",
                  "bookId": "hardcoverBookId", "privacy": "hardcoverPrivacy"}
AUDIOBOOKSHELF_KEYS = {k: k for k in ("listening", "listened", "listenProgress", "lastListened")}


def check_book_writers(cfg):
    """Exit if the two book writers are configured to share a key."""
    hc = set(cfg.keys("hardcover", HARDCOVER_KEYS).values())
    abs_ = set(cfg.keys("audiobookshelf", AUDIOBOOKSHELF_KEYS).values())
    shared = sorted(hc & abs_)
    if shared:
        sys.exit(f"[hardcover.keys] and [audiobookshelf.keys] both name {', '.join(shared)}: "
                 "two writers on one key is exactly what these scripts exist to prevent")


# ── logging, alerting ─────────────────────────────────────────────────────────
def make_logger(name):
    def log(msg):
        if CFG is None:
            return
        try:
            CFG.log_dir.mkdir(parents=True, exist_ok=True)
            with (CFG.log_dir / f"{name}.log").open("a") as fh:
                fh.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
        except OSError:
            pass

    return log


def notify(title, message, log=None):
    """Tell a human: runs NOTIFY_CMD "<title>" "<message>", or prints to stderr
    when no command is set.

    Returns True ONLY on confirmed delivery (the command exited 0). Callers that
    record "already told" state must gate that write on this, because a lost
    message whose slot is banked anyway is never reported again.
    """
    cmd = CFG.notify_cmd if CFG else ""
    if not cmd:
        print(f"{title}: {message}", file=sys.stderr)
        return True
    try:
        argv = shlex.split(cmd) + [title, message]
        return subprocess.run(argv, stdout=subprocess.DEVNULL, timeout=90).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if log:
            log(f"notify failed: {exc}")
        return False


# ── text helpers ──────────────────────────────────────────────────────────────
def norm_title(s):
    """Fold a title down to something two catalogues can agree on."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", "and")
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def first_year(value):
    m = re.search(r"(\d{4})", str(value or ""))
    return m.group(1) if m else ""


def safe_filename(name):
    """Filesystem- and Obsidian-safe. Keeps emoji, drops what breaks links.

    A colon becomes " - ", the way the Media DB plugin names these notes
    ("Star Wars: Episode IV" -> "Star Wars - Episode IV", "Some Show: The
    Movie" -> "Some Show - The Movie"), so a generated note sorts beside the
    plugin-made ones.
    """
    name = re.sub(r"\s*:\s+", " - ", str(name))  # "A: B" -> "A - B"
    name = name.replace(":", "-")                    # "Re:Start" -> "Re-Start"
    name = re.sub(r'[\\/*?"<>|#^\[\]]', "", name)
    return re.sub(r"\s+", " ", name).strip().rstrip(".")


def na(value):
    v = str(value or "").strip()
    return "" if v in ("N/A", "None", "null") else v


# ── notes ─────────────────────────────────────────────────────────────────────
FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)


def split_note(text):
    """-> (frontmatter_text, frontmatter_dict, rest). (None, {}, text) if none."""
    m = FM_RE.match(text)
    if not m:
        return None, {}, text
    try:
        data = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return m.group(1), data, text[m.end():]


class Note:
    __slots__ = ("path", "fm", "kind", "source", "ident", "title", "year")

    def __init__(self, path, fm):
        self.path = path
        self.fm = fm
        self.kind = str(fm.get("type", "")).strip()
        self.source = str(fm.get("dataSource", "")).strip()
        self.ident = str(fm.get("id", "")).strip()
        self.title = str(fm.get("title", "") or "").strip()
        self.year = first_year(fm.get("year"))

    def __repr__(self):
        return f"<Note {self.path.name}>"


def rel(path):
    """A path as it reads inside the vault, for state files and messages."""
    try:
        return str(Path(path).relative_to(CFG.vault))
    except (ValueError, AttributeError):
        return str(path)


def index_vault(types, verbose=False):
    """Every note whose frontmatter `type:` is in `types`, wherever it lives."""
    wanted = set(types)
    vault = CFG.vault
    notes = []
    for path in vault.rglob("*.md"):
        relative = path.relative_to(vault)
        parts = relative.parts[:-1]
        if any(p in SKIP_DIRS or p.startswith(".") for p in parts):
            continue
        folder = "/".join(parts)
        if any(folder == ig or folder.startswith(ig + "/") for ig in CFG.ignore):
            continue
        try:
            head = path.read_text(errors="replace")[:4000]
        except OSError:
            continue
        if not head.startswith("---"):
            continue
        _, fm, _ = split_note(head)
        if str(fm.get("type", "")).strip() in wanted:
            notes.append(Note(path, fm))
    if verbose:
        print(f"  indexed {len(notes)} notes of type {'/'.join(sorted(wanted))}")
    return notes


def fmt_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def set_fm_keys(fm_text, updates, key_order=()):
    """Set top-level scalar keys. Every untouched line stays byte-identical."""
    lines = fm_text.split("\n")
    for key, value in updates.items():
        new_line = f"{key}: {fmt_value(value)}"
        idx = None
        for i, line in enumerate(lines):
            if re.match(rf"^{re.escape(key)}\s*:", line):
                idx = i
                break
        if idx is not None:
            end = idx + 1
            # swallow an indented block value so a list is never orphaned
            while end < len(lines) and lines[end].startswith((" ", "\t", "-")) and lines[end].strip():
                end += 1
            lines[idx:end] = [new_line]
            continue
        # new key: land it next to its siblings rather than at a random tail
        anchor = None
        pos = key_order.index(key) if key in key_order else -1
        for prev in reversed(list(key_order[:pos]) if pos > 0 else []):
            for i, line in enumerate(lines):
                if re.match(rf"^{re.escape(prev)}\s*:", line):
                    anchor = i
                    break
            if anchor is not None:
                break
        if anchor is None:
            for i, line in enumerate(lines):
                if re.match(r"^(id|title)\s*:", line):
                    anchor = i
        lines.insert((anchor + 1) if anchor is not None else len(lines), new_line)
    return "\n".join(lines)


def write_fm(note, changes, key_order=()):
    """Apply `changes` to the note on disk. -> True if written."""
    text = note.path.read_text(errors="replace")
    fm_text, _, rest = split_note(text)
    if fm_text is None:
        return False
    note.path.write_text(f"---\n{set_fm_keys(fm_text, changes, key_order)}\n---\n{rest}")
    note.fm.update(changes)
    return True


# ── note creation from Media DB-style templates ───────────────────────────────
PLACEHOLDER = re.compile(r"\{\{\s*(ENUM:)?([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def render_template(template_text, fields):
    def sub(m):
        enum, key = m.group(1), m.group(2)
        val = fields.get(key, "")
        if enum or isinstance(val, list):
            val = ", ".join(str(x) for x in (val if isinstance(val, list) else [val]) if str(x))
        return str(val)

    return PLACEHOLDER.sub(sub, template_text)


def note_filename(name_template, fields):
    """A Media DB-style file name template ("{{ title }} ({{ year }})") -> a
    safe file name with .md on the end."""
    return safe_filename(render_template(name_template, fields)) + ".md"


def stamp_created_tag(text):
    """Put `created_tag` (if one is configured) on its own line right after the
    frontmatter, so notes these scripts made can be told from your own. A note
    has to carry it from birth: a tag added later by hand is a tag nobody
    remembers to add."""
    tag = CFG.created_tag if CFG else ""
    if not tag or tag in text:
        return text
    return re.sub(r"\A(---\r?\n.*?\r?\n---\r?\n)", lambda m: f"{m.group(1)}\n{tag}\n",
                  text, count=1, flags=re.S)


# ── "will retry" is only an answer for so long ────────────────────────────────
# A title whose metadata lookup failed is not news on its own: the next run
# picks it up. But a lookup can also fail on EVERY run for weeks, and if the
# only alert is keyed on "never mentioned before", a title that was mentioned
# once for some other reason is never mentioned again. So "stuck" gets its own
# memory: a count of consecutive failed runs per title.

# Consecutive failed runs before a retrying thing is worth a message. At a
# half-hourly cron that is about five hours of a dead API.
DEFER_ALERT_AFTER = 10


def update_stuck(state, failing, threshold=DEFER_ALERT_AFTER):
    """Count consecutive failed runs per key. Call once per real run.

    `failing` is every key that failed this run. Returns the keys that are over
    `threshold` and have not been alerted for yet. A key that stops failing
    drops out of both the count and the alerted set, so a later relapse alerts
    afresh instead of being treated as the old, already-reported one.
    """
    prev = state.get("deferrals", {})
    counts = {k: prev.get(k, 0) + 1 for k in failing}
    state["deferrals"] = counts
    alerted = set(state.get("stuck_alerted", [])) & set(counts)
    state["stuck_alerted"] = sorted(alerted)
    return sorted(k for k, n in counts.items() if n >= threshold and k not in alerted)


def mark_stuck_alerted(state, keys):
    """Bank `keys` as told -- ONLY after notify() confirmed delivery. A lost
    message must leave them un-banked so the next run tries again."""
    state["stuck_alerted"] = sorted(set(state.get("stuck_alerted", [])) | set(keys))


# ── state ─────────────────────────────────────────────────────────────────────
def load_state(name, default=None):
    path = CFG.state_dir / f"{name}.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return dict(default or {})


def save_state(name, state):
    CFG.state_dir.mkdir(parents=True, exist_ok=True)
    path = CFG.state_dir / f"{name}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.replace(path)
