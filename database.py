import json
import os
import re
import sqlite3
import threading
from datetime import date, datetime

import libsql_experimental as libsql


TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "")
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "")
LOCAL_DATABASE_PATH = "/tmp/mbot.db"
_CONNECTION_LOCK = threading.RLock()


class TursoConnection:
    def __init__(self):
        if not TURSO_DATABASE_URL:
            raise RuntimeError("TURSO_DATABASE_URL is required.")
        if not TURSO_AUTH_TOKEN:
            raise RuntimeError("TURSO_AUTH_TOKEN is required.")
        self._connection = libsql.connect(
            LOCAL_DATABASE_PATH,
            sync_url=TURSO_DATABASE_URL,
            auth_token=TURSO_AUTH_TOKEN,
        )
        self._lock_acquired = False
        self._dirty = False

    def __enter__(self):
        _CONNECTION_LOCK.acquire()
        self._lock_acquired = True
        try:
            self._connection.sync()
            self._connection.execute("BEGIN IMMEDIATE")
        except Exception:
            _CONNECTION_LOCK.release()
            self._lock_acquired = False
            self._connection.close()
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                if self._dirty:
                    self.commit()
                else:
                    self.rollback()
            else:
                self.rollback()
        finally:
            self._connection.close()
            if self._lock_acquired:
                _CONNECTION_LOCK.release()
                self._lock_acquired = False
        return False

    def commit(self):
        self._connection.commit()
        if self._dirty:
            self._connection.sync()
        self._dirty = False

    def rollback(self):
        self._connection.rollback()
        self._dirty = False

    def close(self):
        self._connection.close()

    def cursor(self, *args, **kwargs):
        return TursoCursor(self, self._connection.cursor(*args, **kwargs))

    def execute(self, statement, *args, **kwargs):
        self._mark_dirty(statement)
        args = _normalize_arguments(args)
        try:
            cursor = self._connection.execute(statement, *args, **kwargs)
        except ValueError as error:
            _raise_integrity_error(error)
        return TursoCursor(self, cursor)

    def _mark_dirty(self, statement):
        if re.match(r"\s*(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b", statement, re.I):
            self._dirty = True

    def __getattr__(self, name):
        return getattr(self._connection, name)


class TursoCursor:
    def __init__(self, connection, cursor):
        self._connection = connection
        self._cursor = cursor

    def execute(self, statement, *args, **kwargs):
        self._connection._mark_dirty(statement)
        args = _normalize_arguments(args)
        try:
            self._cursor.execute(statement, *args, **kwargs)
        except ValueError as error:
            _raise_integrity_error(error)
        return self

    def executemany(self, statement, *args, **kwargs):
        self._connection._mark_dirty(statement)
        args = _normalize_arguments(args)
        try:
            self._cursor.executemany(statement, *args, **kwargs)
        except ValueError as error:
            _raise_integrity_error(error)
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._cursor.close()
        return False

    def fetchone(self):
        row = self._cursor.fetchone()
        return self._decode_row(row) if row is not None else None

    def fetchall(self):
        return [self._decode_row(row) for row in self._cursor.fetchall()]

    def fetchmany(self, size=None):
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        return [self._decode_row(row) for row in rows]

    def _decode_row(self, row):
        json_columns = {"data", "payload", "state"}
        columns = self._cursor.description or ()
        return tuple(
            json.loads(value) if column[0].lower() in json_columns and isinstance(value, str) else value
            for column, value in zip(columns, row)
        )

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def connect(*args, **kwargs):
    return TursoConnection()


def _normalize_arguments(args):
    if not args:
        return args

    def normalize(value):
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, tuple):
            return tuple(normalize(item) for item in value)
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        return value

    return (normalize(args[0]), *args[1:])


def _raise_integrity_error(error):
    if re.match(
        r"(?:UNIQUE|PRIMARY KEY|NOT NULL|CHECK|FOREIGN KEY) constraint failed",
        str(error),
        re.I,
    ):
        raise sqlite3.IntegrityError(str(error)) from error
    raise error


def to_isoformat(value):
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def ensure_column(cursor, table, definition):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError(f"Invalid table name: {table!r}")
    column = definition.split(None, 1)[0]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", column):
        raise ValueError(f"Invalid column definition: {definition!r}")
    cursor.execute(f"PRAGMA table_info({table})")
    if not any(row[1] == column for row in cursor.fetchall()):
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
