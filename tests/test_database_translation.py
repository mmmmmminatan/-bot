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

    def test_any_array_placeholder(self):
        sql = database._translate_sql("SELECT user_id FROM balances WHERE user_id = ANY(%s)")
        self.assertIn("= ANY(?)", sql)


if __name__ == "__main__":
    unittest.main()
