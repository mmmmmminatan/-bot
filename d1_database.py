"""Cloudflare D1 HTTP adapter used by the existing shared database layer.

This intentionally keeps the DB-API surface small and compatible with the
legacy cursor usage in Mbot. D1 commits each statement independently; callers
must not assume multi-statement transactions are atomic.
"""
import json
import os
import re
import sqlite3
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


class D1Cursor:
    def __init__(self, connection):
        self.connection = connection
        self._rows = []
        self._index = 0
        self.description = None
        self.rowcount = -1
        self.lastrowid = None

    def execute(self, statement, params=None):
        sql = self.connection.translate_sql(statement)
        if sql in ("BEGIN", "COMMIT", "ROLLBACK"):
            return self
        result = self.connection.query(sql, params or ())
        raw_rows = result.get("results", []) or []
        # Cloudflare D1 returns each result row as a dict. Converting dict
        # directly with tuple(row) yields column names, not values.
        self._rows = [
            tuple(row.values()) if isinstance(row, dict) else tuple(row)
            for row in raw_rows
        ]
        columns = result.get("meta", {}).get("columns") or []
        if not columns and raw_rows and isinstance(raw_rows[0], dict):
            columns = list(raw_rows[0].keys())
        self.description = [(name, None, None, None, None, None, None) for name in columns] if columns else None
        meta = result.get("meta", {})
        changes = meta.get("changes", -1)
        self.rowcount = int(changes) if changes is not None else -1
        self.lastrowid = meta.get("last_row_id")
        self._index = 0
        return self

    def executemany(self, statement, seq):
        for params in seq:
            self.execute(statement, params)
        return self

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rows = self._rows[self._index:]
        self._index = len(self._rows)
        return rows

    def fetchmany(self, size=None):
        size = 1 if size is None else int(size)
        rows = self._rows[self._index:self._index + size]
        self._index += len(rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class D1Connection:
    def __init__(self, connect_timeout=None, read_only=False):
        self.account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        self.database_id = os.environ.get("CLOUDFLARE_D1_DATABASE_ID", "").strip()
        self.token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
        if not all((self.account_id, self.database_id, self.token)):
            raise RuntimeError(
                "D1 requires CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_D1_DATABASE_ID "
                "and CLOUDFLARE_API_TOKEN environment variables."
            )
        self.endpoint = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + self.account_id + "/d1/database/" + self.database_id + "/query"
        )
        self.timeout = max(3, float(connect_timeout or os.environ.get("D1_HTTP_TIMEOUT", "20")))
        self.read_only = bool(read_only)

    @staticmethod
    def translate_sql(statement):
        sql = str(statement).strip().rstrip(";")
        sql = re.sub(r"::\s*(?:jsonb|json|text|integer|bigint|boolean)", "", sql, flags=re.I)
        sql = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", sql, flags=re.I)
        sql = re.sub(r"\bSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", sql, flags=re.I)
        sql = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", sql, flags=re.I)
        sql = re.sub(r"\bJSONB\b", "TEXT", sql, flags=re.I)
        sql = re.sub(r"\bBYTEA\b", "BLOB", sql, flags=re.I)
        sql = re.sub(r"\bBOOLEAN\b", "INTEGER", sql, flags=re.I)
        sql = re.sub(r"\bTRUE\b", "1", sql, flags=re.I)
        sql = re.sub(r"\bFALSE\b", "0", sql, flags=re.I)
        sql = re.sub(r"\s+ILIKE\s+", " LIKE ", sql, flags=re.I)
        sql = re.sub(r"\s+FOR\s+(?:NO\s+KEY\s+)?UPDATE\b", "", sql, flags=re.I)
        sql = re.sub(r"\s+SKIP\s+LOCKED\b", "", sql, flags=re.I)
        sql = re.sub(r"\s+FOR\s+SHARE\b", "", sql, flags=re.I)
        sql = re.sub(r"NOW\(\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
        sql = sql.replace("%s", "?")
        if re.match(r"^(NOTIFY|LISTEN|UNLISTEN)\b", sql, re.I):
            return "SELECT 1"
        if re.match(r"^(DO\s+\$|CREATE\s+OR\s+REPLACE\s+FUNCTION\b)", sql, re.I):
            return "SELECT 1"
        return sql

    def query(self, sql, params=()):
        body = json.dumps({"sql": sql, "params": list(params)}, default=str).encode("utf-8")
        request = Request(
            self.endpoint,
            data=body,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        started = time.perf_counter()
        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1200]
            if "constraint" in detail.lower() or "unique" in detail.lower():
                raise sqlite3.IntegrityError(detail) from exc
            raise RuntimeError("Cloudflare D1 HTTP %s: %s" % (exc.code, detail)) from exc
        except (URLError, TimeoutError) as exc:
            raise RuntimeError("Cloudflare D1 request failed: %s" % exc) from exc
        elapsed = (time.perf_counter() - started) * 1000
        if not payload.get("success", False):
            errors = payload.get("errors") or []
            message = "; ".join(str(item.get("message", item)) for item in errors)
            if "constraint" in message.lower() or "unique" in message.lower():
                raise sqlite3.IntegrityError(message)
            raise RuntimeError("Cloudflare D1 query failed: " + message[:1200])
        results = payload.get("result") or []
        result = results[0] if results else {}
        return result

    def cursor(self, *args, **kwargs):
        return D1Cursor(self)

    def execute(self, statement, params=None):
        return self.cursor().execute(statement, params)

    def commit(self):
        # D1's HTTP query endpoint commits each statement immediately.
        return None

    def rollback(self):
        # Statements already sent to D1 cannot be rolled back by this adapter.
        return None

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def connect(*args, **kwargs):
    timeout = kwargs.pop("connect_timeout", None)
    read_only = kwargs.pop("read_only", False)
    return D1Connection(connect_timeout=timeout, read_only=read_only)
