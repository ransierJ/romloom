"""SQLite index: connection helper and schema.

The index is a disposable cache of what's on disk — it can always be rebuilt by
re-scanning, so the schema favors fast reads (systems list, per-system paging,
coverage filters) over normalization.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS systems (
    id            TEXT PRIMARY KEY,   -- canonical platform id (e.g. "snes")
    folder        TEXT NOT NULL,      -- source folder name under ROMS_ROOT
    display_name  TEXT NOT NULL,
    known         INTEGER NOT NULL DEFAULT 1,
    es_id         TEXT,
    batocera_id   TEXT,
    retrobat_id   TEXT,
    neostation_id TEXT,
    rom_count     INTEGER NOT NULL DEFAULT 0,
    complete_count INTEGER NOT NULL DEFAULT 0,
    scan_sig      TEXT               -- content signature for incremental rescans
);

CREATE TABLE IF NOT EXISTS games (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    system_id     TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
    rom_filename  TEXT NOT NULL,      -- e.g. "ActRaiser (USA).zip"
    stem          TEXT NOT NULL,      -- join key, e.g. "ActRaiser (USA)"
    ext           TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL DEFAULT 0,

    -- metadata parsed from media/textual/<stem>.xml
    name          TEXT,
    description   TEXT,
    rating        REAL,
    releasedate   TEXT,
    developer     TEXT,
    publisher     TEXT,
    genre         TEXT,
    players       TEXT,

    -- media presence; value is the on-disk filename or NULL if absent
    cover_file      TEXT,
    screenshot_file TEXT,
    wheel_file      TEXT,
    marquee_file    TEXT,
    video_file      TEXT,
    region          TEXT,              -- comma-joined region tags (USA,Europe,…)
    has_textual     INTEGER NOT NULL DEFAULT 0,

    -- arcade (MAME) metadata, joined from catver.ini / languages.ini by set name
    is_mature       INTEGER NOT NULL DEFAULT 0,
    mame_cat        TEXT,              -- top-level catver category, e.g. "Shooter"
    mame_lang       TEXT,              -- languages.ini language (US-availability proxy)
    mame_region     TEXT,              -- 'US' / 'NONUS' from ARCADE.dat, when downloaded

    -- cartridge identity (M2): whole-file hashes + No-Intro match result
    crc32           TEXT,
    sha1            TEXT,
    norm_crc32      TEXT,              -- hash of the header/byte-order-normalized form (M4)
    norm_sha1       TEXT,
    dat_match       TEXT,              -- canonical No-Intro name if a hash matched
    verified        INTEGER,           -- 1 matched, 0 no match, NULL not checked

    -- derived: "complete" | "partial" | "missing"
    coverage      TEXT NOT NULL DEFAULT 'missing'
);

CREATE INDEX IF NOT EXISTS idx_games_system   ON games(system_id);
CREATE INDEX IF NOT EXISTS idx_games_coverage ON games(system_id, coverage);
CREATE INDEX IF NOT EXISTS idx_games_name     ON games(system_id, name);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Curated collections. Membership is keyed by the stable natural key
-- (system_id, rom_filename) rather than games.id, because the scanner
-- deletes and re-inserts game rows on every rescan (ids are volatile).
-- This also means a collection survives a ROM temporarily going missing.
CREATE TABLE IF NOT EXISTS collections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    note          TEXT,
    rules         TEXT,               -- JSON rule set; non-null = smart collection
    created_epoch INTEGER NOT NULL DEFAULT 0,
    updated_epoch INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS collection_games (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    system_id     TEXT NOT NULL,
    rom_filename  TEXT NOT NULL,
    added_epoch   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (collection_id, system_id, rom_filename)
);

CREATE INDEX IF NOT EXISTS idx_cg_collection ON collection_games(collection_id);
CREATE INDEX IF NOT EXISTS idx_cg_system     ON collection_games(collection_id, system_id);

-- Per-system mapping overrides, applied after each scan so they survive the
-- scanner rewriting the systems table from the built-in platform map.
CREATE TABLE IF NOT EXISTS system_overrides (
    system_id    TEXT PRIMARY KEY,
    display_name TEXT,
    es_id        TEXT,
    batocera_id  TEXT,
    retrobat_id  TEXT,
    neostation_id TEXT
);

-- Reusable export presets (target + media selection + copy/link mode).
CREATE TABLE IF NOT EXISTS export_presets (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    target  TEXT NOT NULL,
    assets  TEXT NOT NULL,          -- comma-separated asset keys
    mode    TEXT NOT NULL DEFAULT 'copy'
);

-- Reference catalog (No-Intro / Redump via libretro-database): the complete set
-- of known titles per system, used by the Missing view. Parsed from a cached
-- .dat; one row per deduped base title with its region buckets.
CREATE TABLE IF NOT EXISTS catalog_titles (
    system_id  TEXT NOT NULL,
    title      TEXT NOT NULL,       -- display title, article un-folded
    title_norm TEXT NOT NULL,       -- match key vs on-disk games
    regions    TEXT,                -- csv, e.g. "USA,World"
    PRIMARY KEY (system_id, title_norm)
);
CREATE INDEX IF NOT EXISTS idx_catalog_system ON catalog_titles(system_id);

-- Arcade (MAME) reference metadata, parsed from the progettosnaps support files
-- (catver.ini + languages.ini). Keyed by MAME set short name — the same value as
-- games.stem for arcade zips. Drives the arcade filters and (M3) the arcade
-- Missing view. Repopulated on scan; independent of scraping.
CREATE TABLE IF NOT EXISTS arcade_catalog (
    set_name    TEXT PRIMARY KEY,      -- MAME short name, e.g. "sf2"
    parent      TEXT,                  -- cloneof parent set, or NULL (M3)
    is_clone    INTEGER NOT NULL DEFAULT 0,
    category    TEXT,                  -- full catver category, e.g. "Shooter / Flying Vertical"
    top_cat     TEXT,                  -- first segment, e.g. "Shooter"
    is_mature   INTEGER NOT NULL DEFAULT 0,
    language    TEXT,                  -- languages.ini language, or NULL (neutral)
    description TEXT                   -- MAME full title w/ region (M3)
);

-- Per-game user data (favorite, rating, completion, tags, notes). Keyed by the
-- stable natural key — NOT games.id — so it survives the scanner rebuilding the
-- games table each scan, exactly like collection membership.
CREATE TABLE IF NOT EXISTS game_user_data (
    system_id     TEXT NOT NULL,
    rom_filename  TEXT NOT NULL,
    favorite      INTEGER NOT NULL DEFAULT 0,
    rating        REAL,              -- user star rating 0–5 (half steps)
    status        TEXT,              -- '', playing, beaten, completed, dropped
    tags          TEXT,              -- comma-separated
    notes         TEXT,
    updated_epoch INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (system_id, rom_filename)
);
CREATE INDEX IF NOT EXISTS idx_gud_fav ON game_user_data(favorite);

-- Hash cache (M2): computed CRC32/SHA1 per source file, keyed by identity
-- (path+size+mtime) so an unchanged ROM is never re-hashed across scans.
CREATE TABLE IF NOT EXISTS hash_cache (
    path       TEXT PRIMARY KEY,
    size       INTEGER NOT NULL,
    mtime      INTEGER NOT NULL,
    crc32      TEXT,
    sha1       TEXT,
    norm_crc32 TEXT,
    norm_sha1  TEXT
);

-- One row per system whose catalog has been fetched: when and which DAT version.
CREATE TABLE IF NOT EXISTS catalog_meta (
    system_id     TEXT PRIMARY KEY,
    source        TEXT,             -- "no-intro" | "redump"
    version       TEXT,             -- DAT version string
    total         INTEGER NOT NULL DEFAULT 0,
    fetched_epoch INTEGER NOT NULL DEFAULT 0
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive, idempotent column migrations for existing databases."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(systems)")}
    if cols and "scan_sig" not in cols:
        conn.execute("ALTER TABLE systems ADD COLUMN scan_sig TEXT")
    if cols and "neostation_id" not in cols:
        conn.execute("ALTER TABLE systems ADD COLUMN neostation_id TEXT")
    socols = {r[1] for r in conn.execute("PRAGMA table_info(system_overrides)")}
    if socols and "neostation_id" not in socols:
        conn.execute("ALTER TABLE system_overrides ADD COLUMN neostation_id TEXT")
    gcols = {r[1] for r in conn.execute("PRAGMA table_info(games)")}
    if gcols and "video_file" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN video_file TEXT")
    if gcols and "region" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN region TEXT")
    if gcols and "is_mature" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN is_mature INTEGER NOT NULL DEFAULT 0")
    if gcols and "mame_cat" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN mame_cat TEXT")
    if gcols and "mame_lang" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN mame_lang TEXT")
    if gcols and "mame_region" not in gcols:
        conn.execute("ALTER TABLE games ADD COLUMN mame_region TEXT")
    for col, decl in (("crc32", "TEXT"), ("sha1", "TEXT"),
                      ("norm_crc32", "TEXT"), ("norm_sha1", "TEXT"),
                      ("dat_match", "TEXT"), ("verified", "INTEGER")):
        if gcols and col not in gcols:
            conn.execute(f"ALTER TABLE games ADD COLUMN {col} {decl}")
    hcols = {r[1] for r in conn.execute("PRAGMA table_info(hash_cache)")}
    for col in ("norm_crc32", "norm_sha1"):
        if hcols and col not in hcols:
            conn.execute(f"ALTER TABLE hash_cache ADD COLUMN {col} TEXT")
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(collections)")}
    if ccols and "rules" not in ccols:
        conn.execute("ALTER TABLE collections ADD COLUMN rules TEXT")


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Multiple per-thread connections may now contend on writes; wait for the
    # writer lock instead of raising "database is locked" immediately.
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


class ThreadLocalConnection:
    """A drop-in ``sqlite3.Connection`` proxy that gives every thread its own
    real connection.

    FastAPI serves sync endpoints from a worker threadpool. A single shared
    sqlite3 connection — even with ``check_same_thread=False`` — is NOT safe for
    concurrent use: two threads running the *same* SQL share one cached prepared
    statement, so a second ``execute`` can rebind and reset it before the first
    thread's ``fetchone()`` runs, and request A reads request B's row. That is
    exactly what made the boxart wall serve one game's cover under another game's
    tile under load. WAL mode (set in ``connect``) lets independent per-thread
    connections read concurrently and serialize writes, which is both correct
    and faster than locking one connection. Attribute access is delegated, so
    every existing ``_conn.execute(...)`` / ``_conn.commit()`` call site keeps
    working with no change."""

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path
        self._local = threading.local()

    def _get(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self._db_path)
            self._local.conn = conn
        return conn

    def __getattr__(self, name):
        # __getattr__ only fires for names not found normally, so the private
        # attributes above are safe from recursion.
        return getattr(self._get(), name)


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
