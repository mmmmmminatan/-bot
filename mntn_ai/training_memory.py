"""Consent-based collection of MNTN AI conversation examples for human review.

Records are candidates only. They are never added to training data automatically.
"""
import json
from datetime import datetime, timezone

from database import connect

_READY = False


def _ensure_table():
    global _READY
    if _READY:
        return
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_training_consent (
                    user_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_training_candidates (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    guild_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    conversation_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                )
            """)
    _READY = True


def set_consent(user_id, enabled):
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_training_consent (user_id, enabled, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled, updated_at = EXCLUDED.updated_at
            """, (str(user_id), 1 if enabled else 0, datetime.now(timezone.utc).isoformat()))


def has_consent(user_id):
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT enabled FROM mntn_ai_training_consent WHERE user_id = %s",
                (str(user_id),),
            )
            row = cursor.fetchone()
    return bool(row and row[0])


def save_candidate(user_id, guild_id, channel_id, turns):
    """Save a pending review candidate only when the user opted in."""
    if not has_consent(user_id):
        return False
    import uuid
    payload = json.dumps(turns[-12:], ensure_ascii=False)
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_training_candidates
                    (id, user_id, guild_id, channel_id, conversation_json, status, created_at)
                VALUES (%s, %s, %s, %s, %s, 'pending', %s)
            """, (
                str(uuid.uuid4()), str(user_id), str(guild_id), str(channel_id),
                payload, datetime.now(timezone.utc).isoformat(),
            ))
    return True


def get_training_status(user_id):
    """Return the caller's consent and their pending candidate count."""
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT enabled FROM mntn_ai_training_consent WHERE user_id = %s",
                (str(user_id),),
            )
            row = cursor.fetchone()
            cursor.execute(
                "SELECT COUNT(*) FROM mntn_ai_training_candidates "
                "WHERE user_id = %s AND status = 'pending'",
                (str(user_id),),
            )
            count_row = cursor.fetchone()
    return {
        "enabled": bool(row and row[0]),
        "pending": int(count_row[0]) if count_row else 0,
    }
