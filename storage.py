"""SQLite storage for images, folders, and indexing state.

Images and folders are stored separately: `folder_images` records which
indexed folders contain each image, so overlapping folders (a parent and
one of its subfolders) can both be indexed without interfering.

Every operation opens its own short-lived connection, so the Storage
object is safe to share between Streamlit sessions and threads.

`all_images` and `folder_images` keep the records they read in memory. Triggers
log which images change, so later calls reload only those, even when another
Storage object or another process made the change. Treat the returned records
as read-only: they are shared between callers.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Iterator

import numpy as np

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    path         TEXT PRIMARY KEY,
    size         INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    width        INTEGER,
    height       INTEGER,
    thumbnail    TEXT,
    status       TEXT NOT NULL DEFAULT 'ok',   -- ok | partial | error
    error        TEXT,
    ocr_text     TEXT,
    ocr_model    TEXT,
    ocr_confidence REAL,                       -- mean recognizer confidence, 0-1
    embedding    BLOB,
    embed_model  TEXT,
    embed_dim    INTEGER,
    sha256       TEXT,                         -- content hash: the image's identity
    region_embeddings BLOB,                    -- float32 rows, one per image region (see indexer)
    region_model TEXT,
    -- Generated labels (see labels.py): uncertain metadata, never treated as facts.
    source_app        TEXT,                    -- NULL when the source app is unknown
    source_confidence REAL,
    source_evidence   TEXT,                    -- e.g. "interface, text"
    tags         TEXT,                         -- JSON [[label, score], ...]
    label_model  TEXT,
    indexed_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS folders (
    path                TEXT PRIMARY KEY,
    added_at            TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_opened_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_scan_at        TEXT,
    last_scan_complete  INTEGER,
    backup              INTEGER NOT NULL DEFAULT 0  -- user opted in to account backup
);
CREATE TABLE IF NOT EXISTS folder_images (
    folder  TEXT NOT NULL REFERENCES folders(path) ON DELETE CASCADE,
    image   TEXT NOT NULL REFERENCES images(path) ON DELETE CASCADE,
    PRIMARY KEY (folder, image)
);
CREATE TABLE IF NOT EXISTS removed_images (   -- screenshots the user removed; skipped by later scans
    path        TEXT PRIMARY KEY,
    removed_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (          -- this library's preferences
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_folder_images_image ON folder_images(image);
CREATE INDEX IF NOT EXISTS idx_images_sha256 ON images(sha256);
-- Which images changed, so records kept in memory can be refreshed one by one. Holds only the
-- latest change per image, by rowid (no paths, so nothing about removed screenshots stays here).
CREATE TABLE IF NOT EXISTS image_changes (
    seq    INTEGER PRIMARY KEY AUTOINCREMENT,
    image  INTEGER NOT NULL                    -- images.rowid
);
CREATE INDEX IF NOT EXISTS idx_image_changes_image ON image_changes(image);
CREATE TRIGGER IF NOT EXISTS image_insert AFTER INSERT ON images BEGIN
    DELETE FROM image_changes WHERE image = NEW.rowid;
    INSERT INTO image_changes (image) VALUES (NEW.rowid);
END;
CREATE TRIGGER IF NOT EXISTS image_update AFTER UPDATE ON images BEGIN
    DELETE FROM image_changes WHERE image = NEW.rowid;
    INSERT INTO image_changes (image) VALUES (NEW.rowid);
END;
CREATE TRIGGER IF NOT EXISTS image_delete AFTER DELETE ON images BEGIN
    DELETE FROM image_changes WHERE image = OLD.rowid;
    INSERT INTO image_changes (image) VALUES (OLD.rowid);
END;
"""


@dataclass
class ImageRecord:
    path: str
    size: int
    mtime_ns: int
    width: int | None = None
    height: int | None = None
    thumbnail: str | None = None
    status: str = "ok"
    error: str | None = None
    ocr_text: str | None = None
    ocr_model: str | None = None
    ocr_confidence: float | None = None
    embedding: np.ndarray | None = None
    embed_model: str | None = None
    sha256: str | None = None
    region_embeddings: np.ndarray | None = None  # shape (regions, embed_dim)
    region_model: str | None = None
    source_app: str | None = None
    source_confidence: float | None = None
    source_evidence: str | None = None
    tags: list[tuple[str, float]] | None = None
    label_model: str | None = None

    @property
    def name(self) -> str:
        return Path(self.path).name


@dataclass
class FolderInfo:
    path: str
    last_scan_at: str | None
    last_scan_complete: bool | None
    image_count: int
    backup: bool = False


_COLUMNS = [f.name for f in fields(ImageRecord)] + ["embed_dim"]

# Columns added by each schema version, so older indexes are upgraded in place.
_ADDED_COLUMNS = {
    3: ["images ADD COLUMN sha256 TEXT", "folders ADD COLUMN backup INTEGER NOT NULL DEFAULT 0"],
    4: ["images ADD COLUMN region_embeddings BLOB", "images ADD COLUMN region_model TEXT"],
    5: ["images ADD COLUMN ocr_confidence REAL", "images ADD COLUMN source_app TEXT",
        "images ADD COLUMN source_confidence REAL", "images ADD COLUMN source_evidence TEXT",
        "images ADD COLUMN tags TEXT", "images ADD COLUMN label_model TEXT"],
}


class Storage:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._cache_lock = threading.Lock()
        self._records: dict[int, ImageRecord] | None = None  # images.rowid -> record, once loaded
        self._seen = 0  # the last image_changes.seq included in _records
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            has_tables = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='images'"
            ).fetchone()
            if has_tables and 2 <= version < SCHEMA_VERSION:
                # Versions 3 onward only add columns, so existing indexes are kept.
                for target in range(version + 1, SCHEMA_VERSION + 1):
                    for change in _ADDED_COLUMNS[target]:
                        conn.execute(f"ALTER TABLE {change}")
            elif has_tables and version != SCHEMA_VERSION:
                # The index is a rebuildable cache, so an outdated schema is dropped.
                conn.executescript(
                    "DROP TABLE IF EXISTS folder_images; DROP TABLE IF EXISTS folders;"
                    "DROP TABLE IF EXISTS images;"
                )
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ---- images ------------------------------------------------------------
    def upsert_image(self, rec: ImageRecord) -> None:
        values = _to_row(rec)
        cols = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        updates = ", ".join(f"{c}=excluded.{c}" for c in _COLUMNS if c != "path")
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO images ({cols}) VALUES ({marks}) "
                f"ON CONFLICT(path) DO UPDATE SET {updates}, indexed_at=CURRENT_TIMESTAMP",
                [values[c] for c in _COLUMNS],
            )

    def get(self, path: str) -> ImageRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM images WHERE path = ?", (path,)).fetchone()
        return _to_record(row) if row else None

    def get_many(self, paths: list[str]) -> dict[str, ImageRecord]:
        found: dict[str, ImageRecord] = {}
        with self._connect() as conn:
            for start in range(0, len(paths), 500):
                chunk = paths[start:start + 500]
                marks = ", ".join("?" for _ in chunk)
                for row in conn.execute(f"SELECT * FROM images WHERE path IN ({marks})", chunk):
                    found[row["path"]] = _to_record(row)
        return found

    def remove_images(self, paths: list[str]) -> list[ImageRecord]:
        """Remove images from the library and remember them so re-indexing doesn't bring them back.

        Only index data is deleted; the files on disk are never touched. Returns the removed
        records so the caller can clean up their thumbnails.
        """
        removed = list(self.get_many(paths).values())
        with self._connect() as conn:
            conn.executemany("INSERT OR IGNORE INTO removed_images (path) VALUES (?)",
                             [(p,) for p in paths])
            conn.executemany("DELETE FROM images WHERE path = ?", [(p,) for p in paths])
        return removed

    def rename_image(self, old: str, new: str, thumbnail: str | None) -> None:
        """Move an image's index data and folder memberships to a new path in one transaction."""
        rec = self.get(old)
        if rec is None:
            raise KeyError(old)
        rec.path, rec.thumbnail = new, thumbnail
        values = _to_row(rec)
        with self._connect() as conn:
            conn.execute(f"INSERT INTO images ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})",
                         [values[c] for c in _COLUMNS])
            conn.execute("UPDATE folder_images SET image = ? WHERE image = ?", (new, old))
            conn.execute("DELETE FROM images WHERE path = ?", (old,))
            conn.execute("DELETE FROM removed_images WHERE path = ?", (new,))

    def removed_paths(self) -> set[str]:
        with self._connect() as conn:
            return {r["path"] for r in conn.execute("SELECT path FROM removed_images")}

    def restore_removed(self, paths: list[str] | None = None) -> int:
        """Forget removals (all, or just `paths`), so indexing adds those screenshots again."""
        with self._connect() as conn:
            if paths is None:
                return conn.execute("DELETE FROM removed_images").rowcount
            return conn.executemany("DELETE FROM removed_images WHERE path = ?", [(p,) for p in paths]).rowcount

    # ---- settings ----------------------------------------------------------
    def setting(self, key: str, default: str) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    # ---- folders and membership ------------------------------------------
    def save_folder(self, folder: str, complete: bool | None = None) -> None:
        """Register a folder; when `complete` is given, record a finished scan."""
        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO folders (path) VALUES (?)", (folder,))
            if complete is not None:
                conn.execute(
                    "UPDATE folders SET last_scan_at = CURRENT_TIMESTAMP, last_scan_complete = ? "
                    "WHERE path = ?",
                    (int(complete), folder),
                )

    def mark_opened(self, folder: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE folders SET last_opened_at = CURRENT_TIMESTAMP WHERE path = ?", (folder,)
            )

    def list_folders(self) -> list[FolderInfo]:
        """Indexed folders, most recently opened first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT f.path, f.last_scan_at, f.last_scan_complete, f.backup,
                          (SELECT COUNT(*) FROM folder_images m WHERE m.folder = f.path) AS n
                   FROM folders f ORDER BY f.last_opened_at DESC, f.rowid DESC"""
            ).fetchall()
        return [
            FolderInfo(
                r["path"], r["last_scan_at"],
                None if r["last_scan_complete"] is None else bool(r["last_scan_complete"]),
                r["n"], bool(r["backup"]),
            )
            for r in rows
        ]

    def set_backup(self, folder: str, enabled: bool) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE folders SET backup = ? WHERE path = ?", (int(enabled), folder))

    def set_sha256(self, path: str, sha256: str, size: int, mtime_ns: int) -> None:
        """Record a content hash, only if the file is still the version that was indexed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE images SET sha256 = ? WHERE path = ? AND size = ? AND mtime_ns = ?",
                (sha256, path, size, mtime_ns),
            )

    def find_by_sha256(self, sha256: str, exclude: str | None = None) -> ImageRecord | None:
        """An indexed copy of the same content (most recently indexed first), not counting `exclude`.
        Records that failed are skipped; their results are no use to a copy."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM images WHERE sha256 = ? AND path != ? AND status != 'error' "
                "ORDER BY status = 'ok' DESC, indexed_at DESC, path LIMIT 1",
                (sha256, exclude or ""),
            ).fetchone()
        return _to_record(row) if row else None

    def update_file_info(self, path: str, size: int, mtime_ns: int) -> None:
        """Record a new size and modified time for a file whose content is known to be unchanged."""
        with self._connect() as conn:
            conn.execute("UPDATE images SET size = ?, mtime_ns = ? WHERE path = ?", (size, mtime_ns, path))

    def member_paths(self, folder: str) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT image FROM folder_images WHERE folder = ?", (folder,))
            return {r["image"] for r in rows}

    def member_files(self, folder: str) -> dict[str, tuple[int, int]]:
        """Path -> (size, mtime_ns) as indexed, for every image in a folder."""
        with self._connect() as conn:
            rows = conn.execute("SELECT i.path, i.size, i.mtime_ns FROM folder_images m "
                                "JOIN images i ON i.path = m.image WHERE m.folder = ?", (folder,))
            return {r["path"]: (r["size"], r["mtime_ns"]) for r in rows}

    def add_members(self, folder: str, paths: list[str]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO folder_images (folder, image) VALUES (?, ?)",
                [(folder, p) for p in paths],
            )

    def remove_members(self, folder: str, paths: list[str]) -> list[ImageRecord]:
        """Remove images from a folder. Returns images no longer in any folder (now deleted)."""
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM folder_images WHERE folder = ? AND image = ?",
                [(folder, p) for p in paths],
            )
            return _delete_orphans(conn, paths)

    def remove_folder(self, folder: str) -> list[ImageRecord]:
        """Forget a folder. Returns images no longer in any folder (now deleted)."""
        paths = sorted(self.member_paths(folder))
        with self._connect() as conn:
            conn.execute("DELETE FROM folders WHERE path = ?", (folder,))
            return _delete_orphans(conn, paths)

    def all_images(self) -> list[ImageRecord]:
        """Every image in at least one indexed folder (each listed once), newest file first."""
        return self._members("SELECT DISTINCT image FROM folder_images")

    def folder_images(self, folder: str) -> list[ImageRecord]:
        """Images in a folder, newest file first."""
        return self._members("SELECT image FROM folder_images WHERE folder = ?", folder)

    def _members(self, sql: str, *params: str) -> list[ImageRecord]:
        with self._cache_lock, self._connect() as conn:
            conn.execute("BEGIN")  # one snapshot for the records and the folder's list of images
            self._refresh(conn)
            paths = {row["image"] for row in conn.execute(sql, params)}
            found = [rec for rec in self._records.values() if rec.path in paths]
        return sorted(found, key=lambda r: (-r.mtime_ns, r.path))

    def _refresh(self, conn: sqlite3.Connection) -> None:
        """Bring the records in memory up to date: all of them the first time, then only changed ones."""
        latest = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM image_changes").fetchone()[0]
        if self._records is None or latest < self._seen:
            self._records = {r["row_id"]: _to_record(r) for r in conn.execute("SELECT rowid AS row_id, * FROM images")}
        elif latest > self._seen:
            for (row_id,) in conn.execute("SELECT image FROM image_changes WHERE seq > ?", (self._seen,)).fetchall():
                row = conn.execute("SELECT * FROM images WHERE rowid = ?", (row_id,)).fetchone()
                if row:
                    self._records[row_id] = _to_record(row)
                else:
                    self._records.pop(row_id, None)
        self._seen = latest


def _delete_orphans(conn: sqlite3.Connection, paths: list[str]) -> list[ImageRecord]:
    orphans = []
    for path in paths:
        row = conn.execute(
            "SELECT * FROM images WHERE path = ? AND NOT EXISTS "
            "(SELECT 1 FROM folder_images WHERE image = images.path)",
            (path,),
        ).fetchone()
        if row:
            orphans.append(_to_record(row))
            conn.execute("DELETE FROM images WHERE path = ?", (path,))
    return orphans


def _to_row(rec: ImageRecord) -> dict:
    values = {f.name: getattr(rec, f.name) for f in fields(ImageRecord)}
    if rec.embedding is not None:
        vector = np.asarray(rec.embedding, dtype=np.float32)
        values["embedding"] = vector.tobytes()
        values["embed_dim"] = int(vector.size)
    else:
        values["embed_dim"] = None
    if rec.region_embeddings is not None:
        values["region_embeddings"] = np.asarray(rec.region_embeddings, dtype=np.float32).tobytes()
    if rec.tags is not None:
        values["tags"] = json.dumps([[label, round(float(score), 4)] for label, score in rec.tags])
    return values


def _to_record(row: sqlite3.Row) -> ImageRecord:
    values = {f.name: row[f.name] for f in fields(ImageRecord)}
    if values["embedding"] is not None:
        values["embedding"] = np.frombuffer(values["embedding"], dtype=np.float32)
    if values["region_embeddings"] is not None and row["embed_dim"]:
        values["region_embeddings"] = np.frombuffer(values["region_embeddings"],
                                                    dtype=np.float32).reshape(-1, row["embed_dim"])
    else:
        values["region_embeddings"] = None
    if values["tags"] is not None:
        values["tags"] = [(label, score) for label, score in json.loads(values["tags"])]
    return ImageRecord(**values)
