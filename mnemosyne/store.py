"""SQLite persistence. The single surface for durable state.

Tasks, topics and thoughts are three instances of one pattern — a typed list of
items with an id, a timestamp, an enum severity and some text — so they share
one table and one set of operations rather than being triplicated (handoff §6).

Every state change is one transaction. The connection lives on a single
background thread because sqlite3 objects are not safe to share across threads
and the rest of the app is asyncio; callers await the async methods.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger(__name__)

# The three list kinds. Adding a fourth means adding it here and configuring the
# UI list module once more — no new table, no new query.
KINDS = ("task", "topic", "thought")

SEVERITY_FIELD = {"task": "priority", "topic": "importance", "thought": None}

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    text       TEXT    NOT NULL,
    detail     TEXT,
    severity   TEXT,
    emoji      TEXT,
    session_id TEXT
);
CREATE INDEX IF NOT EXISTS items_kind_created ON items (kind, created_at);

CREATE TABLE IF NOT EXISTS emotion (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at     REAL NOT NULL,
    primary_emotion TEXT NOT NULL,
    intensity      REAL NOT NULL,
    emoji          TEXT NOT NULL,
    advice         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "model": "gpt-realtime-2.1",
    "vad_type": "server_vad",
    "vad_threshold": 0.5,
    "vad_silence_ms": 500,
    "vad_prefix_padding_ms": 300,
    "vad_eagerness": "auto",
    "session_context": "",
    "far_gain": 1.0,
    "near_gain": 1.0,
    "thought_visible_ms": 15000,
}


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "created_at": row["created_at"],
        "text": row["text"],
        "detail": row["detail"],
        "severity": row["severity"],
        "emoji": row["emoji"],
    }


class Store:
    def __init__(self, path: Path):
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    # -- lifecycle -------------------------------------------------------

    async def open(self) -> None:
        await asyncio.to_thread(self._open_sync)

    def _open_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.commit()
        self._conn = conn
        log.info("store open at %s", self.path)

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await asyncio.to_thread(conn.close)

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store is not open")
        return self._conn

    async def _write(self, fn, *args):
        """Run fn(conn, *args) in one transaction on the store thread."""
        async with self._lock:
            return await asyncio.to_thread(self._write_sync, fn, *args)

    def _write_sync(self, fn, *args):
        conn = self.conn
        try:
            with conn:  # one BEGIN/COMMIT, rolled back if fn raises
                return fn(conn, *args)
        except sqlite3.Error:
            log.exception("store write failed")
            raise

    async def _read(self, fn, *args):
        return await asyncio.to_thread(fn, self.conn, *args)

    # -- items -----------------------------------------------------------

    async def add_item(
        self,
        kind: str,
        *,
        text: str,
        detail: str | None,
        severity: str | None,
        emoji: str | None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"unknown item kind {kind!r}")
        created_at = time.time()

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            cur = conn.execute(
                "INSERT INTO items (kind, created_at, text, detail, severity, emoji, session_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, created_at, text, detail, severity, emoji, session_id),
            )
            return {
                "id": cur.lastrowid,
                "kind": kind,
                "created_at": created_at,
                "text": text,
                "detail": detail,
                "severity": severity,
                "emoji": emoji,
            }

        return await self._write(op)

    async def list_items(self, kind: str, limit: int | None = None) -> list[dict[str, Any]]:
        if kind not in KINDS:
            raise ValueError(f"unknown item kind {kind!r}")

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            sql = "SELECT * FROM items WHERE kind = ? ORDER BY created_at ASC, id ASC"
            params: tuple = (kind,)
            if limit is not None:
                sql = ("SELECT * FROM (SELECT * FROM items WHERE kind = ?"
                       " ORDER BY created_at DESC, id DESC LIMIT ?)"
                       " ORDER BY created_at ASC, id ASC")
                params = (kind, limit)
            return [_row_to_item(row) for row in conn.execute(sql, params)]

        return await self._read(op)

    async def all_items(self) -> dict[str, list[dict[str, Any]]]:
        def op(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
            grouped: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}
            for row in conn.execute("SELECT * FROM items ORDER BY created_at ASC, id ASC"):
                grouped.setdefault(row["kind"], []).append(_row_to_item(row))
            return grouped

        return await self._read(op)

    async def item_texts(self, kind: str) -> list[str]:
        """Existing texts for a kind. Feeds duplicate detection in tools.py."""
        def op(conn: sqlite3.Connection) -> list[str]:
            return [
                row["text"]
                for row in conn.execute(
                    "SELECT text FROM items WHERE kind = ? ORDER BY created_at DESC LIMIT 200",
                    (kind,),
                )
            ]

        return await self._read(op)

    async def remove_item(self, kind: str, item_id: int) -> bool:
        def op(conn: sqlite3.Connection) -> bool:
            cur = conn.execute("DELETE FROM items WHERE kind = ? AND id = ?", (kind, item_id))
            return cur.rowcount > 0

        return await self._write(op)

    async def clear_items(self, kind: str) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown item kind {kind!r}")

        def op(conn: sqlite3.Connection) -> int:
            return conn.execute("DELETE FROM items WHERE kind = ?", (kind,)).rowcount

        return await self._write(op)

    # -- emotion ---------------------------------------------------------

    async def set_emotion(
        self, *, primary_emotion: str, intensity: float, emoji: str, advice: str
    ) -> dict[str, Any]:
        updated_at = time.time()

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute(
                "INSERT INTO emotion (id, updated_at, primary_emotion, intensity, emoji, advice)"
                " VALUES (1, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   updated_at = excluded.updated_at,"
                "   primary_emotion = excluded.primary_emotion,"
                "   intensity = excluded.intensity,"
                "   emoji = excluded.emoji,"
                "   advice = excluded.advice",
                (updated_at, primary_emotion, intensity, emoji, advice),
            )
            return {
                "updated_at": updated_at,
                "primary_emotion": primary_emotion,
                "intensity": intensity,
                "emoji": emoji,
                "advice": advice,
            }

        return await self._write(op)

    async def get_emotion(self) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM emotion WHERE id = 1").fetchone()
            if row is None:
                return None
            return {
                "updated_at": row["updated_at"],
                "primary_emotion": row["primary_emotion"],
                "intensity": row["intensity"],
                "emoji": row["emoji"],
                "advice": row["advice"],
            }

        return await self._read(op)

    # -- settings --------------------------------------------------------

    async def get_settings(self) -> dict[str, Any]:
        """Defaults overlaid with whatever has been persisted."""
        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            merged = dict(DEFAULT_SETTINGS)
            for row in conn.execute("SELECT key, value FROM settings"):
                if row["key"] not in DEFAULT_SETTINGS:
                    continue  # drop settings from an older build
                try:
                    merged[row["key"]] = json.loads(row["value"])
                except json.JSONDecodeError:
                    log.warning("settings: %s is not valid JSON, using default", row["key"])
            return merged

        return await self._read(op)

    async def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        unknown = set(values) - set(DEFAULT_SETTINGS)
        if unknown:
            raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")

        def op(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, json.dumps(value)) for key, value in values.items()],
            )

        await self._write(op)
        return await self.get_settings()

    # -- export ----------------------------------------------------------

    async def snapshot(self) -> dict[str, Any]:
        """Everything the UI needs to render itself from cold."""
        items = await self.all_items()
        return {
            "items": items,
            "emotion": await self.get_emotion(),
            "settings": await self.get_settings(),
        }


def coerce_severity(value: str, allowed: Iterable[str], field: str) -> str:
    """Validate an enum coming from the model. Raises rather than defaulting."""
    allowed = tuple(allowed)
    normalised = value.strip().lower()
    if normalised not in allowed:
        raise ValueError(f"{field} must be one of {', '.join(allowed)}, got {value!r}")
    return normalised
