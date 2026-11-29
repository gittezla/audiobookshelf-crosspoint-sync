"""SQLite storage: which EPUB belongs to which audiobook, known places, the manual transcription list and the audit log."""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS pairs (
                item_id        TEXT PRIMARY KEY,   -- Audiobookshelf item
                title          TEXT NOT NULL,
                epub           TEXT NOT NULL,      -- file name in the ebooks folder
                created_at     TEXT NOT NULL,
                set_second     REAL,               -- where the last sync put the audiobook
                set_text       REAL                -- where the last sync put the reader
            );
            CREATE TABLE IF NOT EXISTS anchors (
                item_id TEXT NOT NULL, second INTEGER NOT NULL, text INTEGER NOT NULL, epub_chars INTEGER NOT NULL,
                PRIMARY KEY (item_id, second)
            );
            CREATE TABLE IF NOT EXISTS wanted (item_id TEXT PRIMARY KEY, title TEXT NOT NULL, position INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL
            );
        """)

    def _run(self, sql: str, args=()) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def pair(self, item_id: str) -> Optional[dict]:
        r = self._run("SELECT * FROM pairs WHERE item_id = ?", (item_id,))
        return dict(r[0]) if r else None

    def pairs(self) -> list:
        return [dict(r) for r in self._run("SELECT * FROM pairs ORDER BY title")]

    def add_pair(self, item_id: str, title: str, epub: str):
        self._run("INSERT INTO pairs (item_id, title, epub, created_at) VALUES (?, ?, ?, ?) ON CONFLICT (item_id) DO UPDATE SET "
                  "title = excluded.title, epub = excluded.epub, set_second = NULL, set_text = NULL", (item_id, title, epub, now()))

    def remove_pair(self, item_id: str):
        self._run("DELETE FROM pairs WHERE item_id = ?", (item_id,))
        self._run("DELETE FROM anchors WHERE item_id = ?", (item_id,))

    def remember(self, item_id: str, second: Optional[float] = None, text: Optional[float] = None):
        if second is not None:
            self._run("UPDATE pairs SET set_second = ? WHERE item_id = ?", (second, item_id))
        if text is not None:
            self._run("UPDATE pairs SET set_text = ? WHERE item_id = ?", (text, item_id))

    def anchors(self, item_id: str, epub_chars: int) -> list:
        """Known places, only those measured on exactly this text."""
        return [(r["second"], r["text"]) for r in
                self._run("SELECT * FROM anchors WHERE item_id = ? AND epub_chars = ? ORDER BY second", (item_id, epub_chars))]

    def add_anchors(self, item_id: str, anchors: list, epub_chars: int):
        for second, text in anchors:
            self._run("INSERT OR REPLACE INTO anchors VALUES (?, ?, ?, ?)", (item_id, int(round(second)), int(text), epub_chars))

    def wanted(self) -> list:
        return [dict(r) for r in self._run("SELECT * FROM wanted ORDER BY position")]

    def want(self, item_id: str, title: str, first: bool = False):
        edge = self._run("SELECT COALESCE(MIN(position), 0) lo, COALESCE(MAX(position), 0) hi FROM wanted")[0]
        self._run("INSERT OR REPLACE INTO wanted VALUES (?, ?, ?)", (item_id, title, edge["lo"] - 1 if first else edge["hi"] + 1))

    def unwant(self, item_id: str) -> bool:
        there = bool(self._run("SELECT 1 FROM wanted WHERE item_id = ?", (item_id,)))
        self._run("DELETE FROM wanted WHERE item_id = ?", (item_id,))
        return there

    def audit(self, actor: str, action: str, details: dict):
        self._run("INSERT INTO audit_log (at, actor, action, details) VALUES (?, ?, ?, ?)",
                  (now(), actor, action, json.dumps(details, ensure_ascii=False, default=str)))
