"""SQLite storage for CompScout.

The live database deliberately sits OUTSIDE the project folder (in
~/.compscout by default) because cloud-sync tools such as OneDrive or iCloud
lock files while uploading them, which corrupts or stalls a busy SQLite file.
A clean backup copy is written into ./backups once a day.

The Settings page can choose another folder. The choice is kept in
data_folder.txt beside this file: line 1 is the folder in use, line 2 the one
used before it. The launchers read it too, so the app's Python packages and its
background browser live in the same folder. A COMPSCOUT_HOME environment
variable set by hand overrides the file.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

APP_DIR = Path(__file__).resolve().parent
FOLDER_FILE = APP_DIR / "data_folder.txt"
DEFAULT_FOLDER = Path.home() / ".compscout"
SPACE_NEEDED_GB = 3  # packages and background browser take about 1.6 GB


def folder_choice() -> tuple[Path | None, Path | None]:
    """The folder chosen in Settings and the one used before it, from data_folder.txt."""
    try:
        lines = FOLDER_FILE.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None, None
    paths = [Path(line.strip()) if line.strip() else None for line in lines[:2]] + [None, None]
    # A Windows path on a Mac, or the reverse, is not absolute here, so it is ignored.
    now, before = (p if p and p.is_absolute() else None for p in paths[:2])
    return now, before


DATA_DIR = Path(os.environ.get("COMPSCOUT_HOME") or folder_choice()[0] or DEFAULT_FOLDER)
DB_PATH = DATA_DIR / "compscout.db"
os.environ.setdefault("COMPSCOUT_HOME", str(DATA_DIR))  # background checks stay with the folder this start uses
if (DATA_DIR / "browsers").is_dir():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(DATA_DIR / "browsers"))
CONFIG_PATH = APP_DIR / "sites_config.json"
ERROR_DIR = APP_DIR / "error_logs"
BACKUP_DIR = APP_DIR / "backups"

DEFAULT_SETTINGS: dict[str, Any] = {
    # Live monitor
    "live_mode": True,
    "scan_minutes": 15,
    "sniper_minutes": 3,
    "sniper_window_minutes": 60,
    "concurrency": 8,
    "detail_pages_per_site": 10,
    "audio_alerts": True,
    # What counts as a gem
    "gem_min_ev": 1.0,
    "gem_max_odds": 250,
    "gem_max_price": 5.0,
    "gem_min_prize": 50.0,
    # Valuation assumptions
    "resale_factor": 0.80,
    "credit_factor": 0.60,
    # Radar filters (remembered between visits)
    "f_max_price": 5.0,
    "f_max_odds": 100000,
    "f_max_hours": 336,
    "f_cash_only": False,
    "f_categories": [],
    "f_min_prize": 0.0,
    # Bankroll
    "bankroll": 200.0,
    "monthly_cap": 50.0,
    "kelly_fraction": 0.25,
    "budget": 50.0,
    "per_comp": 5.0,             # the spend each card's odds are worked out for
    "hide_free": True,
    "f_sites": [],
    "f_instant": False,
    "my_names": {},              # the name or username used on each site, by site id; "" is the usual one
    "helped": {},                # the filters as they were before Help me choose set them; empty when it hasn't
    # How the app opens and closes
    "app_window": True,          # open in its own window instead of a browser tab
    "keep_running": False,       # keep checking after the window is closed
    "popups": False,             # Windows notifications for new alerts
    # The coffee reminder
    "coffee_day": "",            # the last day it appeared as the app opened
    "coffee_next": "",           # when it may appear once more that day; empty once it has
    "coffee_off": False,         # a thank-you code was entered
    # Postal entry costs (Royal Mail prices from 7 April 2026)
    "stamp_first": 1.80,
    "stamp_second": 0.91,
    "stationery": 0.12,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS draws (
    draw_key TEXT PRIMARY KEY,
    site_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    image TEXT,
    category TEXT,
    price REAL,
    total INTEGER,
    sold INTEGER,
    pct_sold REAL,
    sold_is_estimate INTEGER DEFAULT 0,
    end_at TEXT,
    end_precision TEXT,
    first_end_at TEXT,
    started_at TEXT,
    cash_alt REAL,
    prize_value REAL,
    value_source TEXT,
    user_value REAL,
    instant_pool REAL,
    instant_total INTEGER,
    instant_left INTEGER,
    instants TEXT,                 -- the instant prizes: [{n: name, v: pounds, k: kind, t: total, l: left}]
    instant_sold INTEGER,          -- tickets sold when those were counted
    instants_at TEXT,
    instant_odds REAL,             -- "1 in X" as stated by the site
    reader INTEGER DEFAULT 0,      -- version of the page reader that last read the competition's own page
    max_per_user INTEGER,
    bundles TEXT DEFAULT '[]',
    postal INTEGER DEFAULT 0,
    draw_type TEXT DEFAULT 'main',
    winners INTEGER DEFAULT 1,
    status TEXT DEFAULT 'active',
    detail_at TEXT,
    sold_at TEXT,                  -- when the number sold was last read from the site
    shut_at TEXT,                  -- when its own page last said that entries have closed
    end_seen INTEGER DEFAULT 0,    -- checks in a row that agreed on end_at
    end_before TEXT,               -- the closing date it had before, until the new one is confirmed
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    missed_scans INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_draws_site ON draws(site_id, status);
CREATE INDEX IF NOT EXISTS idx_draws_end ON draws(status, end_at);

CREATE TABLE IF NOT EXISTS past_draws (
    ref TEXT PRIMARY KEY,          -- address of the published result or entry list
    site_id TEXT NOT NULL,
    title TEXT,
    drawn_at TEXT,
    total INTEGER,                 -- tickets available, when published
    sold INTEGER,                  -- tickets in the draw
    entrants INTEGER,              -- number of different names on the list
    largest INTEGER,               -- most tickets held by one name
    winner_tickets REAL,           -- tickets held by the winner
    expected_tickets REAL,         -- what chance alone predicts for the winner
    variance REAL,
    buckets TEXT,                  -- tickets and entrants by holding size, no names
    read_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_past_site ON past_draws(site_id);

CREATE TABLE IF NOT EXISTS entrants (  -- one competition's entry list, read on request; deleted when the draw closes
    draw_key TEXT PRIMARY KEY,
    read_at TEXT NOT NULL,
    state TEXT NOT NULL,           -- all, part, long, none, refused or failed
    place TEXT,                    -- where the list is
    tickets INTEGER,               -- tickets read
    stated INTEGER,                -- how many the list says it has
    people TEXT DEFAULT '[]',      -- [[name or "", tickets, code]], most first; names for the top of the list only
    me INTEGER                     -- which of those is the person using the app, when known
);

CREATE TABLE IF NOT EXISTS results (   -- who won the competitions in My entries
    draw_key TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    tries INTEGER DEFAULT 0,
    winners TEXT DEFAULT '[]',     -- [{name, ticket, held, of, me}]
    place TEXT                     -- where it was published
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draw_key TEXT NOT NULL,
    ts TEXT NOT NULL,
    sold INTEGER,
    total INTEGER,
    price REAL,
    estimated INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_snap ON snapshots(draw_key, ts);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    draw_key TEXT,
    site_id TEXT,
    title TEXT NOT NULL,
    url TEXT,
    category TEXT,
    method TEXT DEFAULT 'paid',
    tickets INTEGER NOT NULL,
    spend REAL NOT NULL,
    win_prob REAL,
    prize_value REAL,
    draw_at TEXT,
    outcome TEXT DEFAULT 'pending',
    winnings REAL DEFAULT 0,
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS watchlist (
    draw_key TEXT PRIMARY KEY,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    words TEXT NOT NULL UNIQUE,
    max_price REAL,
    alert INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_hits (
    search_id INTEGER NOT NULL,
    draw_key TEXT NOT NULL,
    found_at TEXT NOT NULL,
    seen INTEGER DEFAULT 0,
    PRIMARY KEY (search_id, draw_key)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    draw_key TEXT,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    dedupe TEXT UNIQUE,
    seen INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS site_health (
    site_id TEXT PRIMARY KEY,
    last_scan TEXT,
    status TEXT,
    found INTEGER DEFAULT 0,
    complete INTEGER DEFAULT 0,
    seconds REAL,
    message TEXT,
    snapshot_file TEXT,
    cooldown_until TEXT,
    fail_streak INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS date_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    site_id TEXT NOT NULL,
    draw_key TEXT NOT NULL,
    title TEXT,
    old_end TEXT,
    new_end TEXT,
    UNIQUE(draw_key, new_end)
);

CREATE TABLE IF NOT EXISTS candidates (
    domain TEXT PRIMARY KEY,
    name TEXT,
    url TEXT,
    found_via TEXT,
    level TEXT DEFAULT 'unchecked',
    score INTEGER DEFAULT 0,
    evidence TEXT DEFAULT '',
    evidence_url TEXT DEFAULT '',
    signals TEXT DEFAULT '[]',
    listing_url TEXT DEFAULT '',
    status TEXT DEFAULT 'new',
    checked_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    started TEXT NOT NULL,
    finished TEXT,
    pid INTEGER,
    done INTEGER DEFAULT 0,
    total INTEGER DEFAULT 0,
    message TEXT DEFAULT ''
);
"""


# --------------------------------------------------------------------- time
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------- connection
_init_lock = threading.Lock()
_initialised: set[str] = set()


def _open() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    return con


def same_folder(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def folder_problem(text: str) -> str | None:
    """Why a folder cannot hold the app's data, or None if it can."""
    text = text.strip().strip('"')
    example = "D:\\CompScout" if os.name == "nt" else str(Path.home() / "CompScout")
    path = Path(text)
    if not text or not path.is_absolute() or (os.name == "nt" and text.startswith(("\\\\", "//"))):
        return f"Type a full folder path on this computer, such as {example}."
    if path.parent == path:
        return f"Add a folder name after the drive, such as {example}."
    if any(c in text for c in '<>|?*%!^&"'):
        return "Use a folder name without symbols such as % & ! or ?."
    if same_folder(path, DATA_DIR):
        return "Your data is already in that folder."
    synced = ("onedrive", "dropbox", "icloud", "google drive", "googledrive", "my drive")
    if any(word in part.lower() for part in path.parts for word in synced):
        return "That folder is synced to the cloud, which can damage a busy database. Choose one outside OneDrive, Dropbox and similar."
    try:
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            return "That folder already has files in it. Choose a new or empty folder."
        there = next(p for p in (path, *path.parents) if p.exists())
        if shutil.disk_usage(there).free < SPACE_NEEDED_GB * 1024 ** 3:
            return f"That drive has less than {SPACE_NEEDED_GB} GB free."
        path.mkdir(parents=True, exist_ok=True)
        test = path / "write-test.tmp"
        test.write_text("ok", encoding="utf-8")
        test.unlink()
    except StopIteration:
        return "That drive was not found."
    except OSError:
        return "CompScout is not allowed to save files there. Choose another folder."
    return None


def choose_folder(text: str) -> None:
    """Use this folder from the next start. The data itself moves then, once nothing is writing to it."""
    FOLDER_FILE.write_text(f"{Path(text.strip().strip(chr(34)))}\n{DATA_DIR}\n", encoding="utf-8")


def pending_folder() -> Path | None:
    """The folder that takes over at the next start, if one has been chosen since this start."""
    now, _ = folder_choice()
    return now if now and not same_folder(now, DATA_DIR) else None


def cancel_folder() -> None:
    """Forget a folder chosen since this start and stay with the one in use."""
    waiting = pending_folder()
    if same_folder(DATA_DIR, DEFAULT_FOLDER):
        FOLDER_FILE.unlink(missing_ok=True)
    else:
        FOLDER_FILE.write_text(f"{DATA_DIR}\n", encoding="utf-8")
    if waiting:
        try:
            waiting.rmdir()  # only succeeds while it is still empty
        except OSError:
            pass


def old_folder() -> Path | None:
    """A previous data folder that is still on disk but no longer used."""
    now, before = folder_choice()
    if now and before and same_folder(now, DATA_DIR) and not same_folder(before, DATA_DIR) and before.is_dir():
        return before
    return None


def _bring_data_across() -> None:
    """First start in a new folder: copy the old database in, and check the copy before using it."""
    before = old_folder()
    if DB_PATH.exists() or not before or not (before / "compscout.db").exists():
        return
    part = DB_PATH.with_suffix(".part")
    part.unlink(missing_ok=True)
    src, dst = sqlite3.connect(before / "compscout.db", timeout=30), sqlite3.connect(part)
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"The copy of your data from {before} failed its check, so nothing was changed.")
    finally:
        dst.close()
        src.close()
    os.replace(part, DB_PATH)
    print(f"Moved your data from {before} to {DATA_DIR}")


def init_db() -> None:
    """Create the database if needed. Safe to call repeatedly."""
    with _init_lock:
        if str(DB_PATH) in _initialised and DB_PATH.exists():
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _bring_data_across()
        ERROR_DIR.mkdir(exist_ok=True)
        con = _open()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            have = {r[1] for r in con.execute("PRAGMA table_info(draws)")}
            for column, kind in (("image", "TEXT"), ("user_value", "REAL"), ("instants", "TEXT"), ("instant_sold", "INTEGER"),
                                 ("instants_at", "TEXT"), ("instant_odds", "REAL"), ("reader", "INTEGER DEFAULT 0"),
                                 ("shut_at", "TEXT"), ("sold_at", "TEXT"), ("end_seen", "INTEGER DEFAULT 0"), ("end_before", "TEXT")):
                if column not in have:  # database made by an earlier version
                    con.execute(f"ALTER TABLE draws ADD COLUMN {column} {kind}")
            _refile(con)
            _unmix_dates(con, "end_before" not in have)
            con.commit()
        finally:
            con.close()
        _initialised.add(str(DB_PATH))


CASH_POT = re.compile(r"£[\d,.]+\s?[km]?\s+(?:in\s+)?(?:tax[- ]?free\s+)?cash\s+(?:pot\b|prizes\b|instants?\b|instantly\b)", re.I)


def misread(prizes: list[dict[str, Any]], count: int | None, tickets: int | None) -> bool:
    """A saved list of instant prizes that an earlier version read wrongly, so its page should be read again."""
    return bool(count and tickets and count > tickets) or any(
        (p.get("v") or 0) >= 1_000_000 or re.search(r"^(?:win the second you|total: |tickets left: |check your ticket|featured £)", p["n"], re.I) for p in prizes) or (
        len(prizes) > 2 and all(p.get("l") == 0 and p.get("v") is None and p["k"] == "item" for p in prizes))


def _refile(con: sqlite3.Connection) -> None:
    """Move saved competitions into today's categories after the list of categories changes."""
    import categories

    version = json.dumps(categories.VERSION)
    row = con.execute("SELECT value FROM settings WHERE key='category_version'").fetchone()
    if row and row[0] == version:
        return
    con.execute("UPDATE draws SET instant_total=NULL, instant_left=NULL WHERE instants IS NULL")  # counted again by the new page reader
    usual = {s["id"]: s.get("default_category", "Other") for s in load_sites()}
    for r in con.execute("SELECT draw_key, site_id, title, instant_total, instants, total FROM draws").fetchall():
        # Earlier versions saved the card's closing time, odds and button as part of some names.
        title = re.sub(r"^closing (?:today|tomorrow|(?:on )?\w+day) \d{1,2}(?:[:.]\d\d)?\s?[ap]m\s+", "", r["title"], flags=re.I)
        title = re.sub(r"\s*\bodds: ?1 in [\d.,]+\b.*$", "", title, flags=re.I).strip() or r["title"]
        con.execute("UPDATE draws SET category=?, title=? WHERE draw_key=?",
                    (categories.categorise(title, usual.get(r["site_id"], "Other"), bool(r["instant_total"])), title, r["draw_key"]))
        if r["instants"] and misread(json.loads(r["instants"]), r["instant_total"], r["total"]):
            con.execute("UPDATE draws SET instants=NULL, instant_total=NULL, instant_left=NULL, instant_pool=NULL, instants_at=NULL, detail_at=NULL WHERE draw_key=?", (r["draw_key"],))
            if r["total"] and (r["instant_total"] or 0) > r["total"]:
                con.execute("UPDATE draws SET total=NULL, sold=NULL WHERE draw_key=?", (r["draw_key"],))
        if re.search(r"\bmystery (?:box|bundle|bag)\b", title, re.I) and not r["instant_total"]:
            con.execute("UPDATE draws SET instant_pool=NULL WHERE draw_key=?", (r["draw_key"],))
        if CASH_POT.search(title):  # an earlier version took the whole pot for the main prize; the next check fills in the real one
            con.execute("UPDATE draws SET prize_value=NULL, value_source=NULL WHERE draw_key=? AND value_source='cash prize'", (r["draw_key"],))
    for r in con.execute("SELECT id, title FROM ledger").fetchall():
        con.execute("UPDATE ledger SET category=? WHERE id=?", (categories.categorise(r["title"]), r["id"]))
    saved = con.execute("SELECT value FROM settings WHERE key='f_categories'").fetchone()
    if saved:
        con.execute("UPDATE settings SET value=? WHERE key='f_categories'", (json.dumps(categories.translate(json.loads(saved[0]))),))
    con.execute("INSERT INTO settings(key, value) VALUES('category_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (version,))


def _unmix_dates(con: sqlite3.Connection, older: bool) -> None:
    """An earlier version took a banner about another draw for this one closing, then reported the real date as a move."""
    if not older:
        return
    con.execute("UPDATE draws SET end_at = CASE WHEN first_end_at > ? THEN first_end_at END, detail_at=NULL "
                "WHERE (julianday(detail_at) - julianday(end_at)) * 86400 BETWEEN 55 AND 66", (iso(utcnow()),))
    con.execute("DELETE FROM date_changes")
    con.execute("DELETE FROM alerts WHERE kind='extension'")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    init_db()
    con = _open()
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def rows(sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
    with connect() as con:
        return [dict(r) for r in con.execute(sql, tuple(args)).fetchall()]


def execute(sql: str, args: Iterable[Any] = ()) -> int:
    with connect() as con:
        cur = con.execute(sql, tuple(args))
        return cur.lastrowid or cur.rowcount


def daily_backup(keep: int = 7) -> Path | None:
    """Copy the live database into ./backups at most once per day."""
    init_db()
    BACKUP_DIR.mkdir(exist_ok=True)
    target = BACKUP_DIR / f"compscout-{datetime.now():%Y%m%d}.db"
    if target.exists():
        return None
    src = _open()
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for old in sorted(BACKUP_DIR.glob("compscout-*.db"))[:-keep]:
        old.unlink(missing_ok=True)
    return target


# ----------------------------------------------------------------- settings
def get_settings() -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    for r in rows("SELECT key, value FROM settings"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except json.JSONDecodeError:
            continue
    return out


def save_settings(values: dict[str, Any]) -> None:
    with connect() as con:
        con.executemany(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [(k, json.dumps(v)) for k, v in values.items()],
        )


# ------------------------------------------------------------- site config
def load_sites() -> list[dict[str, Any]]:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)["sites"]


def save_sites(sites: list[dict[str, Any]]) -> None:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        doc = json.load(fh)
    doc["sites"] = sites
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)


def set_site_enabled(site_id: str, enabled: bool) -> None:
    sites = load_sites()
    for s in sites:
        if s["id"] == site_id:
            s["enabled"] = bool(enabled)
    save_sites(sites)


# ------------------------------------------------------------------- draws
STATIC_FIELDS = (
    "total", "cash_alt", "prize_value", "value_source", "instant_pool", "instant_total",
    "max_per_user", "started_at", "instants", "instant_sold", "instants_at", "instant_odds", "reader",
)


def upsert_draw(d: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Insert or refresh one draw and append a sales snapshot.

    Fields missing from a quick listing scan keep the value learned from an
    earlier detail-page visit. Returns {'new': bool, 'moved': (old, new)|None}.
    """
    now = now or utcnow()
    ts = iso(now)
    result: dict[str, Any] = {"new": False, "moved": None}
    counted = any(d.get(k) is not None for k in ("sold", "pct_sold", "left"))  # sales were read this time, not carried over
    with connect() as con:
        old = con.execute("SELECT * FROM draws WHERE draw_key = ?", (d["draw_key"],)).fetchone()
        rec = dict(d)
        rec["bundles"] = json.dumps(d.get("bundles") or [])
        if old:
            for f in STATIC_FIELDS:
                if rec.get(f) is None:
                    rec[f] = old[f]
            for f in ("price", "instant_left", "end_at", "end_precision", "detail_at", "image"):
                if rec.get(f) is None:
                    rec[f] = old[f]
            if rec["bundles"] == "[]":
                rec["bundles"] = old["bundles"]
            rec["postal"] = max(int(rec.get("postal") or 0), int(old["postal"] or 0))
            if rec.get("category") in (None, "Other"):
                rec["category"] = old["category"]  # its own page may have shown it to be an instant-win game
            if not d.get("from_detail") and old["draw_type"] != "main":
                rec["draw_type"] = old["draw_type"]
            if rec.get("sold") is None and rec.get("left") is not None and (rec.get("total") or 0) >= rec["left"]:
                rec["sold"], rec["sold_is_estimate"] = rec["total"] - rec["left"], 0
            if rec.get("sold") is None and rec.get("pct_sold") is not None and rec.get("total"):
                rec["sold"] = round(rec["pct_sold"] / 100 * rec["total"])
                rec["sold_is_estimate"] = 1
            # A percentage-only reading must not overwrite an exact count that
            # already rounds to the same percentage.
            if (rec.get("sold_is_estimate") and old["sold"] is not None and rec.get("total")
                    and not old["sold_is_estimate"] and rec.get("sold") is not None
                    and abs(rec["sold"] - old["sold"]) <= max(1, 0.006 * rec["total"])):
                rec["sold"], rec["sold_is_estimate"] = old["sold"], 0
            # Some lists round up, so 3 sold of 3,000 shows as 1%. While that percentage hasn't moved, the exact count still stands.
            elif rec.get("sold_is_estimate") and old["sold"] is not None and not old["sold_is_estimate"] and rec.get("total") == old["total"] and rec.get("total"):
                rounded = con.execute("SELECT sold FROM snapshots WHERE draw_key=? AND estimated=1 ORDER BY ts DESC LIMIT 1", (d["draw_key"],)).fetchone()
                if rounded and rounded["sold"] == rec["sold"] and abs(rec["sold"] - old["sold"]) <= 0.01 * rec["total"] + 1:
                    rec["sold"], rec["sold_is_estimate"] = old["sold"], 0
            # Sold tickets stay sold, so a slightly lower count comes from a page that lags behind.
            if (rec.get("sold") is not None and old["sold"] is not None and rec.get("total") == old["total"] and rec.get("total")
                    and not rec.get("sold_is_estimate") and not old["sold_is_estimate"]
                    and rec["sold"] < old["sold"]
                    and (old["sold"] - rec["sold"] <= 0.1 * rec["total"] or (old["detail_at"] and not d.get("from_detail")))):
                rec["sold"] = old["sold"]
            if rec.get("sold") is None:
                rec["sold"] = old["sold"]
                rec["sold_is_estimate"] = old["sold_is_estimate"]
            old_end, new_end = parse_iso(old["end_at"]), parse_iso(rec.get("end_at"))
            if (old_end and new_end and old["end_precision"] == "exact" and rec.get("end_precision") == "day"
                    and timedelta(0) <= new_end - old_end < timedelta(hours=24)):
                rec["end_at"], rec["end_precision"] = old["end_at"], "exact"  # same date, and the time is already known
            # One odd reading is not a move: the old date must have been steady, and the new one must be too.
            rec["end_seen"], rec["end_before"] = old["end_seen"] or 0, old["end_before"]
            if old_end and new_end and old["end_precision"] == rec.get("end_precision") == "exact":
                near = timedelta(hours=12)
                if abs(new_end - old_end) < near:
                    rec["end_seen"] += 1
                else:
                    if not rec["end_before"] and rec["end_seen"] >= 3:
                        rec["end_before"] = old["end_at"]
                    rec["end_seen"] = 1
                before = parse_iso(rec["end_before"])
                if before and abs(new_end - before) < near:
                    rec["end_before"], rec["end_seen"] = None, 3
                elif before and rec["end_seen"] >= 3:
                    if new_end > before:
                        con.execute(
                            "INSERT OR IGNORE INTO date_changes(ts, site_id, draw_key, title, old_end, new_end)"
                            " VALUES(?,?,?,?,?,?)",
                            (ts, rec["site_id"], rec["draw_key"], rec["title"], rec["end_before"], rec["end_at"]),
                        )
                        result["moved"] = (rec["end_before"], rec["end_at"])
                    rec["end_before"] = None
            # A list can go on showing a competition after its own page has said it is closed.
            rec["shut_at"] = None if d.get("from_detail") else old["shut_at"]
            rec["first_seen"] = old["first_seen"]
            rec["first_end_at"] = old["first_end_at"] or rec.get("end_at")
        else:
            result["new"] = True
            rec["first_seen"] = ts
            rec["first_end_at"] = rec.get("end_at")
        if rec.get("sold") is not None and rec.get("total"):
            rec["sold"] = max(0, min(int(rec["sold"]), int(rec["total"])))
            rec["pct_sold"] = round(100 * rec["sold"] / rec["total"], 2)
        rec["last_seen"] = ts
        rec["sold_at"] = ts if counted else old["sold_at"] if old else None
        if d.get("shut"):
            rec["shut_at"] = ts
        elif not old:
            rec["shut_at"] = None
        shut = parse_iso(rec["shut_at"])
        status = "closed" if shut and now - shut < timedelta(hours=24) else "active"
        cols = [
            "draw_key", "site_id", "url", "title", "image", "category", "price", "total", "sold", "pct_sold",
            "sold_is_estimate", "end_at", "end_precision", "first_end_at", "started_at", "cash_alt",
            "prize_value", "value_source", "instant_pool", "instant_total", "instant_left",
            "instants", "instant_sold", "instants_at", "instant_odds", "reader", "max_per_user", "bundles", "postal", "draw_type", "winners", "detail_at", "sold_at", "first_seen",
            "last_seen", "shut_at", "end_seen", "end_before", "status",
        ]
        rec["status"] = status
        vals = [rec.get(c) for c in cols]
        defaults = {"sold_is_estimate": 0, "postal": 0, "draw_type": "main", "winners": 1, "end_seen": 1}
        vals = [defaults.get(c) if v is None and c in defaults else v for c, v in zip(cols, vals)]
        con.execute(
            f"INSERT INTO draws({','.join(cols)}, missed_scans) "
            f"VALUES({','.join('?' * len(cols))}, 0) ON CONFLICT(draw_key) DO UPDATE SET "
            + ",".join(f"{c}=excluded.{c}" for c in cols if c != "draw_key")
            + ", missed_scans=0",
            vals,
        )
        if rec.get("sold") is not None and counted:
            last = con.execute(
                "SELECT sold, ts FROM snapshots WHERE draw_key=? ORDER BY ts DESC LIMIT 1",
                (rec["draw_key"],),
            ).fetchone()
            last_ts = parse_iso(last["ts"]) if last else None
            if (last is None or last["sold"] != rec["sold"] or last_ts is None
                    or now - last_ts >= timedelta(minutes=10)):
                con.execute(
                    "INSERT INTO snapshots(draw_key, ts, sold, total, price, estimated) VALUES(?,?,?,?,?,?)",
                    (rec["draw_key"], ts, rec["sold"], rec.get("total"), rec.get("price"),
                     int(rec.get("sold_is_estimate") or 0)),
                )
    return result


def close_missing(site_id: str, seen: set[str], now: datetime | None = None) -> int:
    """Retire draws that have finished or vanished from a successful full scan."""
    now = now or utcnow()
    closed = 0
    with connect() as con:
        for r in con.execute(
            "SELECT draw_key, end_at, missed_scans FROM draws WHERE site_id=? AND status='active'", (site_id,)
        ).fetchall():
            end = parse_iso(r["end_at"])
            if end and end < now - timedelta(minutes=5):
                con.execute("UPDATE draws SET status='closed' WHERE draw_key=?", (r["draw_key"],))
                closed += 1
            elif r["draw_key"] not in seen:
                gone = r["missed_scans"] + 1 >= 3
                con.execute(
                    "UPDATE draws SET missed_scans = missed_scans + 1, status=? WHERE draw_key=?",
                    ("closed" if gone else "active", r["draw_key"]),
                )
                closed += int(gone)
    return closed


def close_expired(now: datetime | None = None) -> None:
    cutoff = iso(now or utcnow())
    execute("UPDATE draws SET status='closed' WHERE status='active' AND end_at IS NOT NULL AND end_at < ?", (cutoff,))
    forget_entrants()


def set_total(draw_key: str, total: int) -> None:
    """Use a ticket total typed in by the person, for a site that shows only the percentage sold."""
    execute("UPDATE draws SET total=?, sold=ROUND(COALESCE(pct_sold, 0) / 100.0 * ?), sold_is_estimate=1 WHERE draw_key=?",
            (int(total), int(total), draw_key))


def save_page_facts(draw_key: str, facts: dict[str, Any]) -> None:
    """Keep what was read from page text the person pasted in, for a site whose pages the app does not open."""
    allowed = ("total", "price", "max_per_user", "instants", "instant_total", "instant_left", "instant_pool", "instants_at", "end_at",
               "end_precision", "cash_alt")
    keep = {k: v for k, v in facts.items() if k in allowed and v is not None}
    if "instants" in keep:
        keep["instants"] = json.dumps(keep["instants"], ensure_ascii=False)
    if keep:
        execute(f"UPDATE draws SET {','.join(f'{k}=?' for k in keep)} WHERE draw_key=?", [*keep.values(), draw_key])
    if facts.get("total"):
        if facts.get("sold") is not None:
            execute("UPDATE draws SET sold=?, pct_sold=ROUND(100.0 * ? / total, 2), sold_is_estimate=0 WHERE draw_key=?",
                    (facts["sold"], facts["sold"], draw_key))
        else:
            set_total(draw_key, facts["total"])
    if facts.get("instants_at"):
        execute("UPDATE draws SET instant_sold=sold WHERE draw_key=?", (draw_key,))


def price_changes(days: int = 7) -> dict[str, float]:
    """Draws whose ticket price has dropped: {draw_key: the highest price seen lately}."""
    since = iso(utcnow() - timedelta(days=days))
    return {r["draw_key"]: r["was"] for r in rows(
        "SELECT s.draw_key, MAX(s.price) AS was FROM snapshots s JOIN draws d USING(draw_key) "
        "WHERE d.status='active' AND s.ts >= ? AND s.price > 0 AND d.price > 0 GROUP BY s.draw_key HAVING MAX(s.price) > d.price * 1.02", (since,))}


# ----------------------------------------------------------- saved searches
def searches() -> list[dict[str, Any]]:
    return rows("SELECT s.*, (SELECT COUNT(*) FROM search_hits h JOIN draws d USING(draw_key) WHERE h.search_id=s.id AND h.seen=0 "
                "AND d.status='active') AS fresh FROM searches s ORDER BY s.id")


def save_search(words: str, max_price: float | None, found: Iterable[str]) -> int:
    """Remember a search. What it finds today is already known, so only later arrivals count as new."""
    now = iso(utcnow())
    with connect() as con:
        con.execute("INSERT INTO searches(words, max_price, created_at) VALUES(?,?,?) ON CONFLICT(words) DO UPDATE SET max_price=excluded.max_price",
                    (words, max_price, now))
        sid = con.execute("SELECT id FROM searches WHERE words=?", (words,)).fetchone()[0]
        con.executemany("INSERT OR IGNORE INTO search_hits(search_id, draw_key, found_at, seen) VALUES(?,?,?,1)", [(sid, k, now) for k in found])
    return sid


def delete_search(search_id: int) -> None:
    execute("DELETE FROM search_hits WHERE search_id=?", (search_id,))
    execute("DELETE FROM searches WHERE id=?", (search_id,))


def set_search_alert(search_id: int, on: bool) -> None:
    execute("UPDATE searches SET alert=? WHERE id=?", (int(on), search_id))


def add_search_hit(search_id: int, draw_key: str) -> bool:
    with connect() as con:
        return con.execute("INSERT OR IGNORE INTO search_hits(search_id, draw_key, found_at) VALUES(?,?,?)",
                           (search_id, draw_key, iso(utcnow()))).rowcount > 0


def search_seen(search_id: int) -> set[str]:
    """The search's unseen finds, marked as seen from now on."""
    fresh = {r["draw_key"] for r in rows("SELECT draw_key FROM search_hits WHERE search_id=? AND seen=0", (search_id,))}
    if fresh:
        execute("UPDATE search_hits SET seen=1 WHERE search_id=?", (search_id,))
    return fresh


def set_user_value(draw_key: str, value: float | None) -> None:
    execute("UPDATE draws SET user_value=? WHERE draw_key=?", (value or None, draw_key))


def active_draws(site_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Draws that can be entered right now.

    Anything past its closing time, or missing from the site's latest full scan,
    is left out. Its record stays in the database for the sales statistics.
    """
    close_expired()
    out = rows("SELECT * FROM draws WHERE status='active' AND missed_scans=0")
    if site_ids is not None:
        wanted = set(site_ids)
        out = [d for d in out if d["site_id"] in wanted]
    for d in out:
        d["bundles"] = json.loads(d["bundles"] or "[]")
        d["instants"] = json.loads(d["instants"] or "[]")
    return out


def snapshots_for(keys: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    keys = list(keys)
    out: dict[str, list[dict[str, Any]]] = {k: [] for k in keys}
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        q = (f"SELECT draw_key, ts, sold, total, price, estimated FROM snapshots "
             f"WHERE draw_key IN ({','.join('?' * len(chunk))}) ORDER BY ts")
        for r in rows(q, chunk):
            out[r["draw_key"]].append(r)
    return out


def closed_draws_with_history() -> list[dict[str, Any]]:
    """Finished draws whose sales were read in the last 15 minutes, so the figure held is the real final one."""
    out = []
    for d in rows("SELECT * FROM draws WHERE status='closed' AND end_at IS NOT NULL AND total > 0 AND sold IS NOT NULL"):
        end, last = parse_iso(d["end_at"]), parse_iso(d["sold_at"] or d["last_seen"])
        if end and last and end - last <= timedelta(minutes=15):
            out.append(d)
    return out


def save_past_draw(rec: dict[str, Any]) -> None:
    cols = ["ref", "site_id", "title", "drawn_at", "total", "sold", "entrants", "largest", "winner_tickets",
            "expected_tickets", "variance", "buckets"]
    vals = [json.dumps(rec[c]) if c == "buckets" and rec.get(c) else rec.get(c) for c in cols]
    execute(f"INSERT OR REPLACE INTO past_draws({','.join(cols)}, read_at) VALUES({','.join('?' * (len(cols) + 1))})",
            [*vals, iso(utcnow())])


def past_draws(site_id: str | None = None) -> list[dict[str, Any]]:
    out = rows("SELECT * FROM past_draws" + (" WHERE site_id=?" if site_id else "") + " ORDER BY drawn_at DESC",
               (site_id,) if site_id else ())
    for r in out:
        r["buckets"] = json.loads(r["buckets"]) if r["buckets"] else None
    return out


def final_fill() -> dict[str, dict[str, float]]:
    """How full each site's draws really were at the close: {site: {median, low, high, n}}."""
    seen: dict[str, list[float]] = {}
    for r in rows("SELECT site_id, sold, total FROM past_draws WHERE total >= 10 AND sold IS NOT NULL AND sold <= total"):
        seen.setdefault(r["site_id"], []).append(r["sold"] / r["total"])
    for d in closed_draws_with_history():
        seen.setdefault(d["site_id"], []).append(min(1.0, d["sold"] / d["total"]))
    out = {}
    for site, values in seen.items():
        values.sort()
        n = len(values)
        out[site] = {"median": values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2,
                     "low": values[n // 4], "high": values[min(n - 1, 3 * n // 4)], "n": n}
    return out


def prune_history(days: int = 120) -> None:
    cutoff = iso(utcnow() - timedelta(days=days))
    with connect() as con:
        con.execute(
            "DELETE FROM snapshots WHERE ts < ? AND draw_key NOT IN "
            "(SELECT draw_key FROM ledger WHERE draw_key IS NOT NULL)", (cutoff,))
        con.execute("DELETE FROM alerts WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM jobs WHERE started < ?", (cutoff,))


# --------------------------------------------------------------- watchlist
def watch_keys() -> set[str]:
    return {r["draw_key"] for r in rows("SELECT draw_key FROM watchlist")}


def set_watch(draw_key: str, on: bool) -> None:
    if on:
        execute("INSERT OR IGNORE INTO watchlist(draw_key, added_at) VALUES(?,?)", (draw_key, iso(utcnow())))
    else:
        execute("DELETE FROM watchlist WHERE draw_key=?", (draw_key,))


def sniper_draws(window_minutes: int) -> list[dict[str, Any]]:
    """Draws closing soon that you are watching or have entered."""
    now = utcnow()
    return rows(
        "SELECT * FROM draws WHERE status='active' AND end_at BETWEEN ? AND ? AND (draw_key IN (SELECT draw_key FROM watchlist) "
        "OR draw_key IN (SELECT draw_key FROM ledger WHERE outcome='pending' AND draw_key IS NOT NULL)) ORDER BY end_at",
        (iso(now), iso(now + timedelta(minutes=window_minutes))),
    )


# -------------------------------------------------------------- entry lists
def save_entrants(draw_key: str, found: dict[str, Any]) -> None:
    execute("INSERT OR REPLACE INTO entrants(draw_key, read_at, state, place, tickets, stated, people, me) VALUES(?,?,?,?,?,?,?,?)",
            (draw_key, iso(utcnow()), found["state"], found.get("where"), found.get("tickets"), found.get("stated"),
             json.dumps(found.get("people") or [], ensure_ascii=False), found.get("me")))
    if found["state"] == "all" and found.get("tickets"):
        sold_from_list(draw_key, int(found["tickets"]), utcnow())


def sold_from_list(draw_key: str, tickets: int, read: datetime) -> None:
    """A full entry list also says how many have sold. Some sites stop showing the count once a competition sells out."""
    d = next(iter(rows("SELECT * FROM draws WHERE draw_key=? AND status='active'", (draw_key,))), None)
    if not d or not d["total"] or not (d["sold"] or 0) < tickets <= d["total"]:
        return
    last = parse_iso(d["sold_at"] or d["last_seen"])
    if tickets < d["total"] and last and read - last < timedelta(minutes=10):
        return  # the site's own figure is just as new
    execute("UPDATE draws SET sold=?, pct_sold=?, sold_is_estimate=0, sold_at=? WHERE draw_key=?",
            (tickets, 100 * tickets / d["total"], iso(read), draw_key))
    execute("INSERT INTO snapshots(draw_key, ts, sold, total, price, estimated) VALUES(?,?,?,?,?,0)",
            (draw_key, iso(read), tickets, d["total"], d["price"]))


def entrants(draw_key: str) -> dict[str, Any] | None:
    r = rows("SELECT * FROM entrants WHERE draw_key=?", (draw_key,))
    return {**r[0], "people": json.loads(r[0]["people"] or "[]")} if r else None


def forget_entrants() -> None:
    """Delete the entry lists of draws that are over, except ones still waiting for a result to be checked against them."""
    execute("DELETE FROM entrants WHERE draw_key NOT IN (SELECT draw_key FROM draws WHERE status='active') "
            "AND (read_at < ? OR draw_key IN (SELECT draw_key FROM results WHERE winners != '[]') "
            "OR draw_key NOT IN (SELECT draw_key FROM ledger WHERE outcome='pending' AND draw_key IS NOT NULL))", (iso(utcnow() - timedelta(days=14)),))


def lists_due(now: datetime | None = None) -> list[dict[str, Any]]:
    """Entered competitions about to close, so their entry list is read while it is nearly final."""
    now = now or utcnow()
    return rows("SELECT DISTINCT d.draw_key, d.site_id FROM ledger l JOIN draws d ON d.draw_key = l.draw_key LEFT JOIN entrants n ON n.draw_key = l.draw_key"
                " WHERE l.outcome='pending' AND d.status='active' AND d.end_precision='exact' AND d.end_at BETWEEN ? AND ? AND (n.read_at IS NULL OR n.read_at < ?)"
                " ORDER BY d.end_at", (iso(now + timedelta(minutes=2)), iso(now + timedelta(minutes=20)), iso(now - timedelta(minutes=25))))


def results_due(now: datetime | None = None, every: bool = False) -> list[dict[str, Any]]:
    """Entries whose draw has passed and whose winner is not known yet. Checked often at first, then less, for a fortnight."""
    now, out = now or utcnow(), []
    for r in rows("SELECT l.draw_key, l.site_id, l.title, COALESCE(MAX(d.url), MAX(l.url)) AS url, MAX(d.sold) AS sold, MAX(d.total) AS total, MIN(l.ts) AS entered_at, GROUP_CONCAT(l.notes, ' ') AS notes,"
                  " COALESCE(MAX(d.end_at), MAX(l.draw_at)) AS draw_at, MAX(r.checked_at) AS checked_at, MAX(r.tries) AS tries, MAX(r.winners) AS winners"
                  " FROM ledger l LEFT JOIN draws d ON d.draw_key = l.draw_key LEFT JOIN results r ON r.draw_key = l.draw_key"
                  " WHERE l.outcome='pending' AND l.draw_key IS NOT NULL AND l.url IS NOT NULL GROUP BY l.draw_key"):
        drawn, last = parse_iso(r["draw_at"]), parse_iso(r["checked_at"])
        if not drawn or (r["winners"] or "[]") != "[]":
            continue
        age = now - drawn
        if not timedelta(minutes=0 if every else 20) <= age <= timedelta(days=60 if every else 14):
            continue
        wait = timedelta(minutes=45) if age < timedelta(hours=6) else timedelta(hours=4) if age < timedelta(days=2) else timedelta(hours=24)
        if every or not last or now - last >= wait or last < drawn:
            out.append(r)
    return out


def save_result(draw_key: str, winners: list[dict[str, Any]] | None, place: str | None) -> None:
    """Keep the outcome of a check. None means the site could not be read, which counts as a try."""
    execute("INSERT INTO results(draw_key, checked_at, tries, winners, place) VALUES(?,?,1,?,?) ON CONFLICT(draw_key) DO UPDATE SET "
            "checked_at=excluded.checked_at, tries=tries+1, winners=excluded.winners, place=excluded.place",
            (draw_key, iso(utcnow()), json.dumps(winners or [], ensure_ascii=False), place))


def results() -> dict[str, dict[str, Any]]:
    return {r["draw_key"]: {**r, "winners": json.loads(r["winners"] or "[]")} for r in rows("SELECT * FROM results")}


def my_names(site_id: str) -> list[str]:
    """What the person is called on this site's lists: their name there if they gave one, and their usual one."""
    names = get_settings()["my_names"]
    return [n for n in dict.fromkeys((names.get(site_id, ""), names.get("", ""))) if n]


# ------------------------------------------------------------------ alerts
def add_alert(kind: str, message: str, draw_key: str | None = None, dedupe: str | None = None) -> bool:
    with connect() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO alerts(ts, draw_key, kind, message, dedupe) VALUES(?,?,?,?,?)",
            (iso(utcnow()), draw_key, kind, message, dedupe or f"{kind}:{draw_key}:{message}"),
        )
        return cur.rowcount > 0


def unseen_alerts() -> list[dict[str, Any]]:
    return rows("SELECT * FROM alerts WHERE seen=0 ORDER BY id DESC LIMIT 20")


def mark_alerts_seen(ids: Iterable[int]) -> None:
    ids = list(ids)
    if ids:
        execute(f"UPDATE alerts SET seen=1 WHERE id IN ({','.join('?' * len(ids))})", ids)


# ------------------------------------------------------------------ ledger
def log_purchase(entry: dict[str, Any]) -> int:
    cols = ["draw_key", "site_id", "title", "url", "category", "method", "tickets", "spend", "win_prob",
            "prize_value", "draw_at", "notes"]
    return execute(
        f"INSERT INTO ledger(ts, {','.join(cols)}) VALUES(?, {','.join('?' * len(cols))})",
        [iso(utcnow())] + [entry.get(c) if entry.get(c) is not None or c != "notes" else "" for c in cols],
    )


def update_ledger(entry_id: int, **fields: Any) -> None:
    allowed = {"outcome", "winnings", "tickets", "spend", "win_prob", "prize_value", "notes", "title", "method"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if sets:
        execute(f"UPDATE ledger SET {','.join(f'{k}=?' for k in sets)} WHERE id=?", [*sets.values(), entry_id])


def delete_ledger(entry_id: int) -> None:
    execute("DELETE FROM ledger WHERE id=?", (entry_id,))


def ledger() -> list[dict[str, Any]]:
    return rows("SELECT * FROM ledger ORDER BY ts DESC, id DESC")


def spent_this_month() -> float:
    start = datetime.now().astimezone().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    r = rows("SELECT COALESCE(SUM(spend), 0) AS s FROM ledger WHERE ts >= ?", (iso(start),))
    return float(r[0]["s"])


# ------------------------------------------------------------- site health
def set_health(site_id: str, **fields: Any) -> None:
    fields = {"last_scan": iso(utcnow()), **fields}
    cols = list(fields)
    execute(
        f"INSERT INTO site_health(site_id, {','.join(cols)}) VALUES(?, {','.join('?' * len(cols))}) "
        f"ON CONFLICT(site_id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols)}",
        [site_id, *fields.values()],
    )


def health() -> dict[str, dict[str, Any]]:
    return {r["site_id"]: r for r in rows("SELECT * FROM site_health")}


def date_changes() -> list[dict[str, Any]]:
    return rows("SELECT * FROM date_changes ORDER BY id DESC LIMIT 200")


# -------------------------------------------------------------------- jobs
def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return code.value == 259
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_job(kind: str, total: int = 0) -> int | None:
    """Register a background job; returns None if one of this kind is running."""
    running = current_job(kind)
    if running:
        return None
    return execute("INSERT INTO jobs(kind, started, pid, total) VALUES(?,?,?,?)",
                   (kind, iso(utcnow()), os.getpid(), total))


def update_job(job_id: int, **fields: Any) -> None:
    execute(f"UPDATE jobs SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", [*fields.values(), job_id])


def finish_job(job_id: int, message: str) -> None:
    update_job(job_id, finished=iso(utcnow()), message=message)


def current_job(kind: str) -> dict[str, Any] | None:
    for r in rows("SELECT * FROM jobs WHERE kind=? AND finished IS NULL ORDER BY id DESC", (kind,)):
        started = parse_iso(r["started"])
        if pid_alive(r["pid"]) and started and utcnow() - started < timedelta(minutes=45):
            return r
        update_job(r["id"], finished=iso(utcnow()), message="Stopped before finishing")
    return None


def last_job(kind: str, complete: bool = False) -> dict[str, Any] | None:
    """The latest finished run. With complete, runs that were cut short or failed don't count."""
    only = "AND message NOT LIKE 'Stopped%' AND message NOT LIKE 'Failed%'" if complete else ""
    r = rows(f"SELECT * FROM jobs WHERE kind=? AND finished IS NOT NULL {only} ORDER BY id DESC LIMIT 1", (kind,))
    return r[0] if r else None


# -------------------------------------------------------------- candidates
def save_candidate(c: dict[str, Any]) -> None:
    cols = ["domain", "name", "url", "found_via", "level", "score", "evidence", "evidence_url", "signals",
            "listing_url", "checked_at"]
    vals = [json.dumps(c.get("signals") or []) if k == "signals" else c.get(k) for k in cols]
    execute(
        f"INSERT INTO candidates({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
        f"ON CONFLICT(domain) DO UPDATE SET {','.join(f'{k}=excluded.{k}' for k in cols[1:])}",
        vals,
    )


def candidates() -> list[dict[str, Any]]:
    out = rows("SELECT * FROM candidates ORDER BY score DESC, domain")
    for c in out:
        c["signals"] = json.loads(c["signals"] or "[]")
    return out


def set_candidate_status(domain: str, status: str) -> None:
    execute("UPDATE candidates SET status=? WHERE domain=?", (status, domain))


if __name__ == "__main__":
    init_db()
    print(f"Database ready: {DB_PATH}")
