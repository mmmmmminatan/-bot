"""Shared Turso/libSQL connection layer for both the Discord bot and Flask web app.

All application database access must go through connect(). PostgreSQL SQL emitted by
legacy call sites is normalized here only where SQLite/libSQL has an equivalent.
"""
import json
import logging
import os
import time
import re
import sqlite3
import threading
from datetime import date, datetime

libsql = None  # Loaded only when the Turso backend is selected.

TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
LOCAL_DATABASE_PATH = os.environ.get("TURSO_LOCAL_DATABASE_PATH", "/tmp/mbot.db")
_CONNECTION_LOCK = threading.RLock()
_INITIALIZATION_LOCK = threading.RLock()
_INITIALIZED = False
_THREAD_CONNECTION = threading.local()
_BALANCE_CACHE = {}
_BALANCE_CACHE_LOCK = threading.RLock()
_BALANCE_USER_LOCKS = {}
_BALANCE_CACHE_GENERATION = 0


def set_request_id(request_id):
    """Attach the active HTTP request id to DB logs on this worker thread."""
    _THREAD_CONNECTION.request_id = str(request_id or "-")


def _request_id():
    return getattr(_THREAD_CONNECTION, "request_id", "-")


def get_cached_owo_balance(
    user_id, loader, ttl_seconds=3.0, stale_seconds=30.0,
    request_id="-", return_meta=False,
):
    """3s process cache; coalesce misses per user and serve bounded stale data on errors."""
    key = str(user_id)
    now = time.monotonic()
    with _BALANCE_CACHE_LOCK:
        cached = _BALANCE_CACHE.get(key)
        if cached and cached[0] > now:
            result = (cached[2], True, "hit")
            _DB_LOGGER.info(
                "BALANCE_CACHE request_id=%s user=%s state=hit",
                request_id, key,
            )
            return result if return_meta else result[:2]
        user_lock = _BALANCE_USER_LOCKS.setdefault(key, threading.Lock())

    # Only one thread per user may refresh an expired cache entry.
    with user_lock:
        now = time.monotonic()
        with _BALANCE_CACHE_LOCK:
            cached = _BALANCE_CACHE.get(key)
            generation = _BALANCE_CACHE_GENERATION
            if cached and cached[0] > now:
                result = (cached[2], True, "hit_after_wait")
                _DB_LOGGER.info(
                    "BALANCE_CACHE request_id=%s user=%s state=hit_after_wait",
                    request_id, key,
                )
                return result if return_meta else result[:2]

        try:
            load_started = time.perf_counter()
            value = int(loader())
            load_ms = (time.perf_counter() - load_started) * 1000
        except Exception:
            now = time.monotonic()
            with _BALANCE_CACHE_LOCK:
                cached = _BALANCE_CACHE.get(key)
                stale_ok = bool(cached and cached[1] > now)
            if stale_ok:
                _DB_LOGGER.exception(
                    "BALANCE_CACHE request_id=%s user=%s state=stale_fallback",
                    request_id, key,
                )
                result = (cached[2], True, "stale")
                return result if return_meta else result[:2]
            _DB_LOGGER.exception(
                "BALANCE_CACHE request_id=%s user=%s state=miss_error",
                request_id, key,
            )
            raise

        now = time.monotonic()
        with _BALANCE_CACHE_LOCK:
            # A concurrent committed write may have invalidated the cache while
            # this read was in flight. Never repopulate from that old snapshot.
            if generation == _BALANCE_CACHE_GENERATION:
                ttl = max(0.0, float(ttl_seconds))
                stale_ttl = max(ttl, float(stale_seconds))
                _BALANCE_CACHE[key] = (now + ttl, now + stale_ttl, value)
                if len(_BALANCE_CACHE) > 4096:
                    expired = [
                        cache_key for cache_key, entry in _BALANCE_CACHE.items()
                        if entry[1] <= now
                    ]
                    for expired_key in expired:
                        _BALANCE_CACHE.pop(expired_key, None)
        _DB_LOGGER.info(
            "BALANCE_CACHE request_id=%s user=%s state=miss load_ms=%.2f",
            request_id, key, load_ms,
        )
        result = (value, False, "miss")
        return result if return_meta else result[:2]


def invalidate_owo_balance_cache():
    global _BALANCE_CACHE_GENERATION
    with _BALANCE_CACHE_LOCK:
        _BALANCE_CACHE_GENERATION += 1
        _BALANCE_CACHE.clear()


_JSON_COLUMNS = {"data", "payload", "state", "conditions", "metadata", "config"}
_DB_LOGGER = logging.getLogger("mbot.database")
# This is SQLite's local lock wait only; it is not a remote HTTP timeout.
LOCAL_BUSY_TIMEOUT_MS = max(0, int(os.environ.get("TURSO_LOCAL_BUSY_TIMEOUT_MS", "750")))
SYNC_ON_WRITE = os.environ.get("TURSO_SYNC_ON_WRITE", "true").strip().lower() in ("1", "true", "yes", "on")


def _translate_sql(statement):
    sql = str(statement).strip()
    # Preserve transaction-scoped advisory locking with a row write.
    advisory = re.match(
        r"SELECT\s+pg_advisory_xact_lock\s*(?:\(\s*hashtext\(\s*(%s)\s*\)\s*\)|\(\s*(%s)\s*\))",
        sql,
        re.I,
    )
    if advisory:
        placeholder = "?"
        return (
            "INSERT INTO mbot_advisory_locks(lock_key, version) "
            "VALUES (" + placeholder + ", 1) "
            "ON CONFLICT(lock_key) DO UPDATE SET "
            "version = mbot_advisory_locks.version + 1"
        )
    # PostgreSQL catalog lookup used by optional game-state checks.
    regclass = re.fullmatch(r"SELECT\s+to_regclass\(\s*'(?:(?:public)\.)?([A-Za-z_][A-Za-z0-9_]*)'\s*\)", sql, re.I)
    if regclass:
        table_name = regclass.group(1).replace("'", "''")
        return "SELECT name FROM sqlite_master WHERE type='table' AND name='%s'" % table_name
    if re.match(r"^(NOTIFY|LISTEN|UNLISTEN)\b", sql, re.I):
        return "SELECT 1"
    # PostgreSQL notification trigger/function setup is not supported by libSQL.
    if re.match(r"^(DO\s+\$|CREATE\s+OR\s+REPLACE\s+FUNCTION\b)", sql, re.I):
        return "SELECT 1"
    sql = re.sub(
        r"EXTRACT\s*\(\s*EPOCH\s+FROM\s*\(\s*NOW\(\)\s*-\s*([A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\)",
        r"((julianday(CURRENT_TIMESTAMP) - julianday(\1\2)) * 86400.0)",
        sql,
        flags=re.I,
    )
    sql = re.sub(r"NOW\(\)\s*\+\s*INTERVAL\s+'(\d+)\s+hours?'", lambda m: "datetime('now','+%s hours')" % m.group(1), sql, flags=re.I)
    sql = re.sub(r"NOW\(\)\s*-\s*INTERVAL\s+'(\d+)\s+seconds?'", lambda m: "datetime('now','-%s seconds')" % m.group(1), sql, flags=re.I)
    sql = re.sub(r"NOW\(\)\s*\+\s*INTERVAL\s+'(\d+)\s+days?'", lambda m: "datetime('now','+%s days')" % m.group(1), sql, flags=re.I)
    sql = re.sub(r"NOW\(\)\s*-\s*\(\s*(%s)\s*\*\s*INTERVAL\s+'1 second'\s*\)", "datetime('now', '-' || %s || ' seconds')", sql, flags=re.I)
    sql = re.sub(r"jsonb_set\(\s*COALESCE\(payload,\s*'\{\}'(?:::\s*jsonb)?\)\s*,\s*ARRAY\[(%s)\](?:::\s*text\[\])?\s*,\s*to_jsonb\((%s)(?:::\s*bigint)?\)\s*,\s*true\s*\)", r"json_set(COALESCE(payload,'{}'), '$.' || \1, \2)", sql, flags=re.I)
    sql = re.sub(r"jsonb_set\(payload,\s*ARRAY\[(%s)\](?:::\s*text\[\])?,\s*to_jsonb\((%s)(?:::\s*bigint)?\),\s*true\s*\)", r"json_set(payload, '$.' || \1, \2)", sql, flags=re.I)
    # Nested JSONB score increments used by legacy game settlement code.
    sql = re.sub(
        r"jsonb_set\(\s*payload\s*,\s*ARRAY\[(%s)\](?:::\s*text\[\])?\s*,\s*to_jsonb\(\s*\(\s*COALESCE\(\s*\(\s*payload\s*->>\s*(%s)\s*\)\s*::\s*bigint\s*,\s*0\s*\)\s*\+\s*(%s)\s*\)\s*::\s*bigint\s*\)\s*,\s*true\s*\)",
        r"json_set(payload, '$.' || \1, COALESCE(CAST(json_extract(payload, '$.' || \2) AS INTEGER), 0) + \3)",
        sql,
        flags=re.I,
    )
    sql = re.sub(r"payload\s*->>\s*(%s)", r"json_extract(payload, '$.' || \1)", sql, flags=re.I)
    sql = re.sub(r"NOW\(\)\s*-\s*INTERVAL\s+'(\d+)\s+minutes?'", lambda m: "datetime('now','-%s minutes')" % m.group(1), sql, flags=re.I)
    # PostgreSQL generate_series used by the shared blackjack seating flow.
    # Replace the fixed 0..6 seat range with a SQLite VALUES CTE.
    sql = re.sub(
        r"SELECT\s+seat\s+FROM\s+generate_series\(\s*0\s*,\s*6\s*\)\s+AS\s+seat\s+WHERE\s+NOT\s+EXISTS",
        "WITH seats(seat) AS (VALUES (0),(1),(2),(3),(4),(5),(6)) SELECT seat FROM seats WHERE NOT EXISTS",
        sql,
        flags=re.I,
    )
    sql = re.sub(r"NOW\(\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
    # SQLite has no ILIKE keyword; LIKE is case-insensitive for ASCII by default.
    sql = re.sub(r"\s+ILIKE\s+", " LIKE ", sql, flags=re.I)
    sql = re.sub(r"::\s*(?:jsonb|json|text|integer|bigint|boolean)", "", sql, flags=re.I)
    sql = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", sql, flags=re.I)
    sql = re.sub(r"\bSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", sql, flags=re.I)
    sql = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", sql, flags=re.I)
    sql = re.sub(r"\bJSONB\b", "TEXT", sql, flags=re.I)
    sql = re.sub(r"\bBYTEA\b", "BLOB", sql, flags=re.I)
    sql = re.sub(r"\bSMALLINT\b", "INTEGER", sql, flags=re.I)
    sql = re.sub(r"\bBOOLEAN\b", "INTEGER", sql, flags=re.I)
    sql = re.sub(r"\bTRUE\b", "1", sql, flags=re.I)
    sql = re.sub(r"\bFALSE\b", "0", sql, flags=re.I)
    sql = re.sub(r"\s+FOR\s+(?:NO\s+KEY\s+)?UPDATE\b", "", sql, flags=re.I)
    sql = re.sub(r"\s+SKIP\s+LOCKED\b", "", sql, flags=re.I)
    sql = re.sub(r"\s+FOR\s+SHARE\b", "", sql, flags=re.I)
    sql = sql.replace("%s", "?")
    # SQLite supports ADD COLUMN but not PostgreSQL's IF NOT EXISTS modifier.
    alter = re.match(r"\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$", sql, re.I | re.S)
    return ("__ENSURE_COLUMN__:%s:%s:%s" % alter.groups()) if alter else sql


def _normalize(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, tuple):
        return tuple(_normalize(v) for v in value)
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


class TursoCursor:
    def __init__(self, connection, cursor):
        self.connection = connection
        self.cursor = cursor

    def execute(self, statement, params=None):
        sql = _translate_sql(statement)
        if sql.startswith("__ENSURE_COLUMN__:"):
            _, table, column, definition = sql.split(":", 3)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table + column):
                raise ValueError("Invalid identifier in ALTER TABLE")
            self.cursor.execute("PRAGMA table_info(%s)" % table)
            exists = any(row[1] == column for row in self.cursor.fetchall())
            if not exists:
                # SQLite cannot add a PRIMARY KEY/AUTOINCREMENT column or a
                # non-constant CURRENT_TIMESTAMP default to an existing table.
                needs_rowid = bool(re.search(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", definition, re.I))
                needs_timestamp = bool(re.search(r"DEFAULT\s+CURRENT_TIMESTAMP", definition, re.I))
                add_definition = definition
                if needs_rowid:
                    add_definition = "INTEGER"
                elif needs_timestamp:
                    add_definition = re.sub(r"\s+NOT\s+NULL\s+DEFAULT\s+CURRENT_TIMESTAMP", "", definition, flags=re.I)
                self.cursor.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, add_definition))
                if needs_rowid:
                    self.cursor.execute("UPDATE %s SET %s = rowid WHERE %s IS NULL" % (table, column, column))
                    trigger = "%s_%s_fill" % (table, column)
                    self.cursor.execute(
                        "CREATE TRIGGER IF NOT EXISTS %s AFTER INSERT ON %s "
                        "WHEN NEW.%s IS NULL BEGIN UPDATE %s SET %s=NEW.rowid WHERE rowid=NEW.rowid; END"
                        % (trigger, table, column, table, column)
                    )
                elif needs_timestamp:
                    self.cursor.execute("UPDATE %s SET %s=CURRENT_TIMESTAMP WHERE %s IS NULL" % (table, column, column))
                    trigger = "%s_%s_default" % (table, column)
                    self.cursor.execute(
                        "CREATE TRIGGER IF NOT EXISTS %s AFTER INSERT ON %s "
                        "WHEN NEW.%s IS NULL BEGIN UPDATE %s SET %s=CURRENT_TIMESTAMP WHERE rowid=NEW.rowid; END"
                        % (trigger, table, column, table, column)
                    )
            return self
        self.connection._mark_dirty(sql)
        params = _normalize(params or ())
        if sql == "SELECT 1":
            params = ()
        if "= ANY(?)" in sql and params:
            values = params[-1] if isinstance(params[-1], (list, tuple)) else [params[-1]]
            sql = sql.replace("= ANY(?)", "IN (" + ",".join("?" for _ in values) + ")")
            params = tuple(params[:-1]) + tuple(values)
        query_started = time.perf_counter()
        query_error = False
        try:
            self.cursor.execute(sql, params)
        except ValueError as exc:
            query_error = True
            _raise_integrity_error(exc)
        except Exception as exc:
            # libSQL embedded-replica streams can expire while a thread-local
            # connection is being reused. Retry once only before this request
            # has issued any write, so a partially executed transaction is
            # never replayed.
            if self.connection._is_expired_stream_error(exc) and not self.connection.dirty:
                try:
                    self.connection._reconnect(begin_transaction=not self.connection.read_only)
                    self.cursor = self.connection.raw.cursor()
                    self.cursor.execute(sql, params)
                    query_error = False
                except Exception:
                    query_error = True
                    raise
            else:
                query_error = True
                raise
        finally:
            _DB_LOGGER.info(
                "TURSO_QUERY request_id=%s query_ms=%.2f failed=%s sql_kind=%s",
                _request_id(), (time.perf_counter() - query_started) * 1000,
                query_error, sql.split(None, 1)[0].upper() if sql else "EMPTY",
            )
        return self

    def executemany(self, statement, seq):
        sql = _translate_sql(statement)
        self.connection._mark_dirty(sql)
        query_started = time.perf_counter()
        query_error = False
        try:
            self.cursor.executemany(sql, [_normalize(row) for row in seq])
        except ValueError as exc:
            query_error = True
            _raise_integrity_error(exc)
        except Exception:
            query_error = True
            raise
        finally:
            _DB_LOGGER.info(
                "TURSO_QUERY request_id=%s query_ms=%.2f failed=%s sql_kind=%s many=true",
                _request_id(), (time.perf_counter() - query_started) * 1000,
                query_error, sql.split(None, 1)[0].upper() if sql else "EMPTY",
            )
        return self

    def fetchone(self):
        row = self.cursor.fetchone()
        return self._decode(row) if row is not None else None

    def fetchall(self):
        return [self._decode(row) for row in self.cursor.fetchall()]

    def fetchmany(self, size=None):
        rows = self.cursor.fetchmany() if size is None else self.cursor.fetchmany(size)
        return [self._decode(row) for row in rows]

    def _decode(self, row):
        description = self.cursor.description or ()
        values = []
        for col, value in zip(description, row):
            if col[0].lower() in _JSON_COLUMNS and isinstance(value, str):
                try:
                    value = json.loads(value)
                except (ValueError, TypeError):
                    pass
            values.append(value)
        return tuple(values)

    def __iter__(self):
        return iter(self.fetchall())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.cursor.close()
        return False

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class TursoConnection:
    def __init__(self, connect_timeout=None, read_only=False):
        global _INITIALIZED, libsql
        if libsql is None:
            import libsql_experimental as libsql
        if not TURSO_DATABASE_URL or not TURSO_AUTH_TOKEN:
            raise RuntimeError("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are required.")
        # Keep one libSQL embedded-replica connection per worker thread.
        # Reopening it on every Flask request caused avoidable setup overhead.
        self.raw = getattr(_THREAD_CONNECTION, "raw", None)
        self.locked = False
        self.read_only = bool(read_only)
        self.dirty = False
        self.invalidate_balance_cache = False

        if self.raw is None:
            connect_started = time.perf_counter()
            self.raw = libsql.connect(
                LOCAL_DATABASE_PATH,
                sync_url=TURSO_DATABASE_URL,
                auth_token=TURSO_AUTH_TOKEN,
            )
            connect_ms = (time.perf_counter() - connect_started) * 1000
            busy_timeout_ms = LOCAL_BUSY_TIMEOUT_MS
            if connect_timeout is not None:
                busy_timeout_ms = min(busy_timeout_ms, max(0, int(float(connect_timeout) * 1000)))
            self.raw.execute("PRAGMA busy_timeout=%d" % busy_timeout_ms)
            _THREAD_CONNECTION.raw = self.raw
            _THREAD_CONNECTION.use_lock = threading.Lock()
            sync_ms = 0.0

            # Every thread-local embedded-replica connection must sync when it
            # is first opened. A process-wide flag is not sufficient: a
            # background executor can initialize first and leave Flask worker
            # connections with an unsynchronized local schema.
            with _INITIALIZATION_LOCK:
                if not _INITIALIZED:
                    self.raw.execute(
                        "CREATE TABLE IF NOT EXISTS mbot_advisory_locks (lock_key TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0)"
                    )
                    self.raw.commit()
                    _INITIALIZED = True
                sync_started = time.perf_counter()
                self.raw.sync()
                sync_ms = (time.perf_counter() - sync_started) * 1000
            _THREAD_CONNECTION.synced = True
            _DB_LOGGER.warning(
                "TURSO_CONNECTION request_id=%s connect_ms=%.1f initial_sync_ms=%.1f "
                "reused=false local_busy_timeout_ms=%d",
                _request_id(), connect_ms, sync_ms, LOCAL_BUSY_TIMEOUT_MS,
            )
        else:
            _DB_LOGGER.info(
                "TURSO_CONNECTION request_id=%s connect_ms=0.0 reused=true",
                _request_id(),
            )

    @staticmethod
    def _is_expired_stream_error(exc):
        message = str(exc).lower()
        return (
            "stream not found" in message
            or ("hrana" in message and "404" in message)
        )

    def _reconnect(self, begin_transaction=False):
        """Replace an expired thread-local libSQL stream and sync its replica."""
        old_raw = self.raw
        try:
            old_raw.close()
        except Exception:
            pass

        connect_started = time.perf_counter()
        raw = libsql.connect(
            LOCAL_DATABASE_PATH,
            sync_url=TURSO_DATABASE_URL,
            auth_token=TURSO_AUTH_TOKEN,
        )
        raw.execute("PRAGMA busy_timeout=%d" % LOCAL_BUSY_TIMEOUT_MS)
        sync_started = time.perf_counter()
        raw.sync()
        sync_ms = (time.perf_counter() - sync_started) * 1000

        self.raw = raw
        _THREAD_CONNECTION.raw = raw
        _THREAD_CONNECTION.synced = True
        # Re-open a transaction only when the caller explicitly requests it.
        # __enter__ also uses this path to recover a stale transaction before
        # starting a fresh one.
        if begin_transaction and not self.read_only:
            raw.execute("BEGIN")
        _DB_LOGGER.warning(
            "TURSO_RECONNECT request_id=%s connect_ms=%.1f sync_ms=%.1f",
            _request_id(),
            (time.perf_counter() - connect_started) * 1000 - sync_ms,
            sync_ms,
        )

    def __enter__(self):
        # A thread-local embedded-replica connection can still be reached by
        # overlapping request/stream work on the same worker. Never let two
        # contexts interleave transactions or cursor operations on that raw
        # libSQL connection.
        self._use_lock = getattr(_THREAD_CONNECTION, "use_lock", None)
        if self._use_lock is None:
            self._use_lock = threading.Lock()
            _THREAD_CONNECTION.use_lock = self._use_lock
        self._use_lock.acquire()
        self.locked = True
        try:
            # Read-only lookups avoid opening an interactive transaction.
            # Recover a thread-local connection left in an invalid Txn state
            # before starting the next request's transaction.
            if not self.read_only:
                try:
                    self.raw.execute("BEGIN")
                except Exception as exc:
                    message = str(exc).lower()
                    if "invalid state" not in message and "started with txn" not in message:
                        raise
                    self._reconnect(begin_transaction=False)
                    self.raw.execute("BEGIN")
            return self
        except Exception:
            self.locked = False
            self._use_lock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if not self.read_only:
                if exc_type is None:
                    self.commit()
                else:
                    self.rollback()
        finally:
            if self.locked:
                self.locked = False
                self._use_lock.release()
        return False

    def _mark_dirty(self, sql):
        # GET handlers often run idempotent CREATE TABLE IF NOT EXISTS guards.
        # Do not force a remote replica sync when the table/index already exists.
        table_match = re.match(
            r"\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+[\"'`]?([A-Za-z_][A-Za-z0-9_]*)",
            sql, re.I,
        )
        if table_match:
            exists = self.raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table_match.group(1),),
            ).fetchone()
            if exists:
                return
        index_match = re.match(
            r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+[\"'`]?([A-Za-z_][A-Za-z0-9_]*)",
            sql, re.I,
        )
        if index_match:
            exists = self.raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=? LIMIT 1",
                (index_match.group(1),),
            ).fetchone()
            if exists:
                return
        if re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b", sql, re.I):
            self.dirty = True
            if re.search(r"\bweb_owo_balances\b", sql, re.I):
                self.invalidate_balance_cache = True

    def cursor(self, *args, **kwargs):
        return TursoCursor(self, self.raw.cursor(*args, **kwargs))

    def execute(self, statement, params=None):
        cursor = self.cursor()
        return cursor.execute(statement, params)

    def commit(self):
        commit_started = time.perf_counter()
        self.raw.commit()
        commit_ms = (time.perf_counter() - commit_started) * 1000

        sync_ms = 0.0
        sync_ran = False
        sync_error = False
        if self.dirty and SYNC_ON_WRITE:
            sync_ran = True
            sync_started = time.perf_counter()
            try:
                self.raw.sync()
            except Exception:
                sync_error = True
                _DB_LOGGER.exception(
                    "TURSO_REMOTE_SYNC_FAILED request_id=%s sync_ran=true "
                    "remote_sync_ms=%.2f local_commit_succeeded=true",
                    _request_id(), (time.perf_counter() - sync_started) * 1000,
                )
            finally:
                sync_ms = (time.perf_counter() - sync_started) * 1000

        _DB_LOGGER.warning(
            "TURSO_WRITE request_id=%s commit_ms=%.2f remote_sync_ms=%.2f sync_ran=%s "
            "sync_error=%s dirty=%s",
            _request_id(), commit_ms, sync_ms, sync_ran, sync_error, self.dirty,
        )
        self.dirty = False
        if self.invalidate_balance_cache:
            # The local transaction committed, so invalidate even if remote sync failed.
            invalidate_owo_balance_cache()
            self.invalidate_balance_cache = False

    def rollback(self):
        try:
            self.raw.rollback()
        except Exception as exc:
            message = str(exc).lower()
            recoverable = (
                "no transaction is active" in message
                or "rolled back because the stream was idle" in message
                or "stream not found" in message
            )
            if not recoverable:
                raise
            _DB_LOGGER.warning(
                "TURSO_ROLLBACK_RECOVERED request_id=%s reason=%s",
                _request_id(), str(exc)[:240],
            )
            # Hrana may already have discarded the interactive transaction.
            # Retire this thread-local stream so the next request opens a clean one.
            try:
                self.raw.close()
            except Exception:
                pass
            if getattr(_THREAD_CONNECTION, "raw", None) is self.raw:
                del _THREAD_CONNECTION.raw
        finally:
            self.dirty = False
            self.invalidate_balance_cache = False

    def close(self):
        self.raw.close()
        if getattr(_THREAD_CONNECTION, "raw", None) is self.raw:
            del _THREAD_CONNECTION.raw

    def __getattr__(self, name):
        return getattr(self.raw, name)


def connect(*args, **kwargs):
    """Return the configured database connection.

    Set DATABASE_BACKEND=d1 to route all shared bot/web DB access to Cloudflare D1.
    Turso remains the default until the D1 environment variables are configured.
    """
    backend = os.environ.get("DATABASE_BACKEND", "turso").strip().lower()
    connect_timeout = kwargs.pop("connect_timeout", None)
    read_only = kwargs.pop("read_only", False)
    if backend == "d1":
        from d1_database import D1Connection
        return D1Connection(connect_timeout=connect_timeout, read_only=read_only)
    if backend != "turso":
        raise RuntimeError("DATABASE_BACKEND must be either 'turso' or 'd1'.")
    return TursoConnection(connect_timeout=connect_timeout, read_only=read_only)


def _raise_integrity_error(exc):
    if re.search(r"(UNIQUE|PRIMARY KEY|NOT NULL|CHECK|FOREIGN KEY) constraint failed", str(exc), re.I):
        raise sqlite3.IntegrityError(str(exc)) from exc
    raise exc


def to_isoformat(value):
    return value.isoformat() if hasattr(value, "isoformat") else str(value)
