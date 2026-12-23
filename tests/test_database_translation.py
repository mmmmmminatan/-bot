import sqlite3
import sys
import types
import unittest

# The translator tests do not need a live Turso connection.
sys.modules.setdefault("libsql_experimental", types.SimpleNamespace(connect=None))
import database


class SQLTranslationTests(unittest.TestCase):
    def test_placeholders_and_types(self):
        sql = database._translate_sql(
            "CREATE TABLE t (id BIGSERIAL PRIMARY KEY, payload JSONB, created_at TIMESTAMPTZ DEFAULT NOW())"
        )
        self.assertIn("INTEGER PRIMARY KEY AUTOINCREMENT", sql)
        self.assertIn("payload TEXT", sql)
        self.assertIn("created_at TEXT DEFAULT CURRENT_TIMESTAMP", sql)

    def test_jsonb_set_object_property(self):
        sql = database._translate_sql(
            "UPDATE bot_json_data SET payload=jsonb_set(COALESCE(payload,'{}'::jsonb), ARRAY[%s], to_jsonb(%s::bigint), TRUE) WHERE data_key=%s"
        )
        self.assertIn("json_set(COALESCE(payload,'{}'), '$.' || ?, ?)", sql)
        self.assertNotIn("jsonb_set", sql)

    def test_nested_jsonb_score_increment(self):
        sql = database._translate_sql(
            "UPDATE bot_json_data SET payload=jsonb_set(payload,ARRAY[%s]::text[],to_jsonb((COALESCE((payload->>%s)::bigint,0)+%s)::bigint),true) WHERE data_key=%s"
        )
        self.assertIn("COALESCE(CAST(json_extract(payload, '$.' || ?) AS INTEGER), 0) + ?", sql)
        self.assertNotIn("jsonb_set", sql)

    def test_advisory_lock_becomes_transactional_write(self):
        sql = database._translate_sql("SELECT pg_advisory_xact_lock(hashtext(%s))")
        self.assertIn("INSERT INTO mbot_advisory_locks", sql)
        self.assertNotEqual("SELECT 1", sql)

    def test_skip_locked_is_removed(self):
        sql = database._translate_sql(
            "SELECT user_id FROM queue WHERE status='waiting' FOR UPDATE SKIP LOCKED"
        )
        self.assertNotIn("SKIP LOCKED", sql)
        self.assertNotIn("FOR UPDATE", sql)

    def test_epoch_extract(self):
        sql = database._translate_sql(
            "SELECT EXTRACT(EPOCH FROM (NOW()-started_at)) FROM web_crash_rounds"
        )
        self.assertIn("julianday(CURRENT_TIMESTAMP)", sql)
        self.assertIn("julianday(started_at)", sql)
        self.assertNotIn("EXTRACT", sql)

    def test_json_score_write_executes_in_sqlite(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE bot_json_data (data_key TEXT PRIMARY KEY, payload TEXT)")
        conn.execute("INSERT INTO bot_json_data VALUES (?, ?)", ("scores.json", '{"42": 10}'))
        sql = database._translate_sql(
            "UPDATE bot_json_data SET payload=jsonb_set(COALESCE(payload,'{}'::jsonb), ARRAY[%s], to_jsonb(%s::bigint), TRUE) WHERE data_key=%s"
        )
        conn.execute(sql, ("42", 25, "scores.json"))
        value = conn.execute(
            "SELECT json_extract(payload, '$.42') FROM bot_json_data WHERE data_key=?",
            ("scores.json",),
        ).fetchone()[0]
        self.assertEqual(value, 25)

    def test_advisory_lock_write_executes_in_sqlite(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE mbot_advisory_locks (lock_key TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0)")
        sql = database._translate_sql("SELECT pg_advisory_xact_lock(hashtext(%s))")
        conn.execute(sql, ("user:42",))
        conn.execute(sql, ("user:42",))
        version = conn.execute(
            "SELECT version FROM mbot_advisory_locks WHERE lock_key=?",
            ("user:42",),
        ).fetchone()[0]
        self.assertEqual(version, 2)

    def test_epoch_expression_executes_in_sqlite(self):
        conn = sqlite3.connect(":memory:")
        sql = database._translate_sql(
            "SELECT EXTRACT(EPOCH FROM (NOW()-started_at))"
        )
        elapsed = conn.execute(sql.replace("started_at", "'2000-01-01 00:00:00'")).fetchone()[0]
        self.assertGreater(elapsed, 0)

    def test_blackjack_seat_series_is_sqlite_compatible(self):
        sql = database._translate_sql("""
            SELECT seat FROM generate_series(0,6) AS seat
            WHERE NOT EXISTS (
                SELECT 1 FROM web_blackjack_table_presence
                WHERE table_id=1 AND seat_index=seat
            ) ORDER BY seat LIMIT 1
        """)
        self.assertNotIn("generate_series", sql)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE web_blackjack_table_presence (table_id INTEGER, seat_index INTEGER)")
        conn.execute("INSERT INTO web_blackjack_table_presence VALUES (1,0),(1,1),(1,2)")
        self.assertEqual(conn.execute(sql).fetchone()[0], 3)


    def test_to_regclass_lookup_uses_sqlite_catalog(self):
        sql = database._translate_sql("SELECT to_regclass('public.web_videoslot_state')")
        self.assertIn("sqlite_master", sql)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE web_videoslot_state (user_id TEXT)")
        self.assertEqual(conn.execute(sql).fetchone()[0], "web_videoslot_state")
        conn.execute("DROP TABLE web_videoslot_state")
        self.assertIsNone(conn.execute(sql).fetchone())


    def test_any_array_expands_parameters_and_executes(self):
        class FakeConnection:
            def _mark_dirty(self, sql):
                pass

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE balances (user_id TEXT)")
        conn.executemany("INSERT INTO balances VALUES (?)", [("u1",), ("u2",), ("u3",)])
        cursor = database.TursoCursor(FakeConnection(), conn.cursor())
        cursor.execute(
            "SELECT user_id FROM balances WHERE user_id = ANY(?) ORDER BY user_id",
            (["u1", "u3"],),
        )
        self.assertEqual([row[0] for row in cursor.fetchall()], ["u1", "u3"])

    def test_any_array_placeholder(self):
        sql = database._translate_sql("SELECT user_id FROM balances WHERE user_id = ANY(%s)")
        self.assertIn("= ANY(?)", sql)


if __name__ == "__main__":
    unittest.main()
