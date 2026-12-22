"""SQLite persistence. The single surface for durable state.

Tasks, topics, thoughts, sales notes and transcript lines are instances of one
pattern — a typed list of items with an id, a timestamp, some text and an
optional severity — so they share one table and one set of operations rather
than being copied per kind (handoff §6). Whatever a kind needs beyond those
columns (a task's owner and deadline, a sales note's bullets, a transcript
line's speaker) goes in the JSON `data` column, so a new kind never needs a new
column either.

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

from . import roles

log = logging.getLogger(__name__)

# The list kinds. Adding one means adding it here and configuring the UI list
# module once more — no new table, no new query.
KINDS = ("task", "topic", "thought", "advice", "utterance")

# What the page is sent when it loads. The transcript is kept out: it is only
# read by the debrief, and an hour of it is hundreds of rows the UI never draws.
SNAPSHOT_KINDS = tuple(kind for kind in KINDS if kind != "utterance")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    text       TEXT    NOT NULL,
    detail     TEXT,
    severity   TEXT,
    emoji      TEXT,
    session_id TEXT,
    data       TEXT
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
    "advice_fresh_ms": 45000,
    "transcription_model": "gpt-transcribe",
    "summary_model": "gpt-6.2-sol",
    # One on/off flag per role, plus any briefing a role declares.
    **roles.setting_defaults(),
}


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    raw_data = row["data"]
    return {
        "id": row["id"],
        "kind": row["kind"],
        "created_at": row["created_at"],
        "text": row["text"],
        "detail": row["detail"],
        "severity": row["severity"],
        "emoji": row["emoji"],
        # Written by add_item with json.dumps; if it does not parse, the row is
        # corrupt and that should be loud.
        "data": json.loads(raw_data) if raw_data is not None else None,
    }


def _check_kinds(kinds: Iterable[str]) -> tuple[str, ...]:
    kinds = tuple(kinds)
    if not kinds:
        raise ValueError("at least one item kind is required")
    for kind in kinds:
        if kind not in KINDS:
            raise ValueError(f"unknown item kind {kind!r}")
    return kinds


def _items_sync(conn: sqlite3.Connection, kinds: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {kind: [] for kind in kinds}
    marks = ", ".join("?" for _ in kinds)
    for row in conn.execute(
        f"SELECT * FROM items WHERE kind IN ({marks}) ORDER BY created_at ASC, id ASC", kinds
    ):
        grouped[row["kind"]].append(_row_to_item(row))
    return grouped


def _emotion_sync(conn: sqlite3.Connection) -> dict[str, Any] | None:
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


def _settings_sync(conn: sqlite3.Connection) -> dict[str, Any]:
    """Defaults overlaid with whatever has been persisted."""
    merged = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value FROM settings"):
        if row["key"] not in DEFAULT_SETTINGS:
            continue  # drop settings from an older build
        try:
            merged[row["key"]] = json.loads(row["value"])
        except json.JSONDecodeError:
            log.warning("settings: %s is not valid JSON, using default", row["key"])
    return merged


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
        # A database from before the `data` column existed: add it in place.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(items)")}
        if "data" not in columns:
            conn.execute("ALTER TABLE items ADD COLUMN data TEXT")
            log.info("store: added the items.data column to an older database")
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
        data: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Add one item.

        `data` holds whatever the kind needs beyond the shared columns.
        `created_at` is for an item that describes an earlier moment than the
        one it is stored at (a transcript line arrives after it was spoken);
        None means now.
        """
        _check_kinds((kind,))
        if created_at is None:
            created_at = time.time()
        encoded = json.dumps(data) if data is not None else None

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            cur = conn.execute(
                "INSERT INTO items (kind, created_at, text, detail, severity, emoji, session_id, data)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, created_at, text, detail, severity, emoji, session_id, encoded),
            )
            return {
                "id": cur.lastrowid,
                "kind": kind,
                "created_at": created_at,
                "text": text,
                "detail": detail,
                "severity": severity,
                "emoji": emoji,
                "data": data,
            }

        return await self._write(op)

    async def list_items(self, kind: str, limit: int | None = None) -> list[dict[str, Any]]:
        _check_kinds((kind,))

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

    async def all_items(self, kinds: Iterable[str] = KINDS) -> dict[str, list[dict[str, Any]]]:
        """Items grouped by kind, oldest first, for the kinds asked for. One query."""
        return await self._read(_items_sync, _check_kinds(kinds))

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

    async def clear_items(self, *kinds: str) -> int:
        """Delete every item of the given kinds. Returns how many went."""
        kinds = _check_kinds(kinds)
        marks = ", ".join("?" for _ in kinds)

        def op(conn: sqlite3.Connection) -> int:
            return conn.execute(f"DELETE FROM items WHERE kind IN ({marks})", kinds).rowcount

        return await self._write(op)

    async def reset_session(self) -> int:
        """Start a new conversation: every item and the emotion go, settings stay.

        One transaction, so a crash cannot leave half of the last call behind.
        """
        def op(conn: sqlite3.Connection) -> int:
            removed = conn.execute("DELETE FROM items").rowcount
            conn.execute("DELETE FROM emotion")
            return removed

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
        return await self._read(_emotion_sync)

    # -- settings --------------------------------------------------------

    async def get_settings(self) -> dict[str, Any]:
        """Defaults overlaid with whatever has been persisted."""
        return await self._read(_settings_sync)

    async def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        unknown = set(values) - set(DEFAULT_SETTINGS)
        if unknown:
            raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        # Refuse a wrong-typed value here, before it is persisted: a stored
        # "yes" where a flag belongs would fail every start-up after this one.
        for key, value in values.items():
            default = DEFAULT_SETTINGS[key]
            if isinstance(default, bool):
                ok = isinstance(value, bool)
            elif isinstance(default, (int, float)):
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                ok = isinstance(value, type(default))
            if not ok:
                raise ValueError(
                    f"setting {key!r} must be {type(default).__name__}, got {type(value).__name__}"
                )

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, json.dumps(value)) for key, value in values.items()],
            )
            return _settings_sync(conn)  # same trip: write, then read back

        return await self._write(op)

    # -- export ----------------------------------------------------------

    async def snapshot(self, kinds: Iterable[str] = SNAPSHOT_KINDS) -> dict[str, Any]:
        """Items, emotion and settings in one trip to the database.

        The default is what the page needs to render itself from cold; the
        debrief passes KINDS to get the transcript as well.
        """
        kinds = _check_kinds(kinds)

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            return {
                "items": _items_sync(conn, kinds),
                "emotion": _emotion_sync(conn),
                "settings": _settings_sync(conn),
            }

        return await self._read(op)


def coerce_severity(value: str, allowed: Iterable[str], field: str) -> str:
    """Validate an enum coming from the model. Raises rather than defaulting."""
    allowed = tuple(allowed)
    normalised = value.strip().lower()
    if normalised not in allowed:
        raise ValueError(f"{field} must be one of {', '.join(allowed)}, got {value!r}")
    return normalised
