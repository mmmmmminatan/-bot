"""Turso/libSQL score storage.

This module is an isolated first migration step. It deliberately does not replace
PostgreSQL call sites yet; switch callers only after the schema/data migration and
the remaining PostgreSQL-specific SQL have been converted and tested.
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from typing import Iterator

import libsql


_CURRENCY_RE = re.compile(r"^[A-Z0-9_]{2,16}$")


def _database_config() -> tuple[str, str]:
    url = (os.getenv("TURSO_DATABASE_URL") or "").strip()
    token = (os.getenv("TURSO_AUTH_TOKEN") or "").strip()
    if not url:
        raise RuntimeError("TURSO_DATABASE_URL is required.")
    if not token:
        raise RuntimeError("TURSO_AUTH_TOKEN is required.")
    if not url.startswith(("libsql://", "https://")):
        raise ValueError("TURSO_DATABASE_URL must be a libsql:// or https:// URL.")
    return url, token


@contextmanager
def connection() -> Iterator[object]:
    """Open one authenticated remote libSQL connection and always close it."""
    url, token = _database_config()
    conn = libsql.connect(database=url, auth_token=token)
    try:
        yield conn
    except Exception:
        try:
            conn.rollback()
        finally:
            conn.close()
        raise
    else:
        try:
            conn.commit()
        finally:
            conn.close()


def initialize() -> None:
    """Create the normalized per-user score table if it does not exist."""
    with connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_scores (
                user_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                score INTEGER NOT NULL DEFAULT 0 CHECK (score >= 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, currency)
            )
            """
        )


def _normalize(user_id: object, currency: str) -> tuple[str, str]:
    uid = str(user_id).strip()
    code = str(currency).strip().upper()
    if not uid:
        raise ValueError("user_id must not be empty.")
    if not _CURRENCY_RE.fullmatch(code):
        raise ValueError("currency must be 2-16 uppercase letters, digits, or underscores.")
    return uid, code


def get_score(user_id: object, currency: str = "OWO") -> int:
    """Return a user's score, initializing a missing record to zero."""
    uid, code = _normalize(user_id, currency)
    with connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO user_scores (user_id, currency, score) VALUES (?, ?, 0)",
            (uid, code),
        )
        row = conn.execute(
            "SELECT score FROM user_scores WHERE user_id = ? AND currency = ?",
            (uid, code),
        ).fetchone()
    return int(row[0]) if row else 0


def set_score(user_id: object, score: int, currency: str = "OWO") -> int:
    """Set a user's score. Negative values are rejected."""
    uid, code = _normalize(user_id, currency)
    value = int(score)
    if value < 0:
        raise ValueError("score cannot be negative.")
    with connection() as conn:
        row = conn.execute(
            """
            INSERT INTO user_scores (user_id, currency, score, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id, currency) DO UPDATE SET
                score = excluded.score,
                updated_at = CURRENT_TIMESTAMP
            RETURNING score
            """,
            (uid, code, value),
        ).fetchone()
    return int(row[0])


def adjust_score(user_id: object, delta: int, currency: str = "OWO") -> int:
    """Atomically add/subtract points; reject a result below zero."""
    uid, code = _normalize(user_id, currency)
    change = int(delta)
    with connection() as conn:
        row = conn.execute(
            """
            INSERT INTO user_scores (user_id, currency, score, updated_at)
            SELECT ?, ?, ?, CURRENT_TIMESTAMP
            WHERE ? >= 0
            ON CONFLICT(user_id, currency) DO UPDATE SET
                score = user_scores.score + excluded.score,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_scores.score + excluded.score >= 0
            RETURNING score
            """,
            (uid, code, change, change),
        ).fetchone()
    if row is None:
        raise ValueError("insufficient score: result would be negative.")
    return int(row[0])
