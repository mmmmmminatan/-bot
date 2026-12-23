"""Run the Flask web app without starting the Discord bot process."""

import re
from main import (
    app, run_web, WEB_DIR, session, request, jsonify, web_th_csrf_ok,
    excavation_read_score, excavation_write_score, schedule_web_coin_log,
    record_web_game_activity,
)
from database import connect


class _TursoCompatCursor:
    """Translate the remaining legacy PostgreSQL SQL into libSQL-compatible SQL."""
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, statement, params=None):
        statement = str(statement)
        if re.match(r"\s*SELECT\s+pg_advisory_xact_lock\s*\(", statement, re.I):
            statement = "SELECT 1"
        else:
            statement = re.sub(
                r"NOW\(\)\s*-\s*INTERVAL\s+'(\d+)\s+minutes?'",
                lambda m: "datetime('now','-%s minutes')" % m.group(1),
                statement,
                flags=re.I,
            )
            statement = re.sub(r"NOW\(\)", "CURRENT_TIMESTAMP", statement, flags=re.I)
            statement = re.sub(r"::\s*jsonb", "", statement, flags=re.I)
            statement = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", statement, flags=re.I)
            statement = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", statement, flags=re.I)
            statement = re.sub(r"\bJSONB\b", "TEXT", statement, flags=re.I)
            statement = re.sub(r"\bSMALLINT\b", "INTEGER", statement, flags=re.I)
            statement = re.sub(r"\bBOOLEAN\b", "INTEGER", statement, flags=re.I)
            statement = re.sub(r"\s+FOR\s+(?:NO\s+KEY\s+)?UPDATE\b", "", statement, flags=re.I)
            statement = re.sub(r"\s+FOR\s+SHARE\b", "", statement, flags=re.I)
            statement = statement.replace("%s", "?")

        alter = re.match(
            r"\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
            statement,
            re.I | re.S,
        )
        if alter:
            table, column, definition = alter.groups()
            self._cursor.execute("PRAGMA table_info(%s)" % table)
            if any(row[1] == column for row in self._cursor.fetchall()):
                return self
            statement = "ALTER TABLE %s ADD COLUMN %s %s" % (table, column, definition)

        self._cursor.execute(statement, params or ())
        return self

    def executemany(self, statement, seq):
        self._cursor.executemany(str(statement).replace("%s", "?"), seq)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany(size) if size is not None else self._cursor.fetchmany()

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _TursoCompatConnection:
    def __init__(self):
        self._connection = connect()

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return self._connection.__exit__(exc_type, exc_value, traceback)

    def cursor(self, *args, **kwargs):
        return _TursoCompatCursor(self._connection.cursor(*args, **kwargs))

    def commit(self):
        return self._connection.commit()

    def rollback(self):
        return self._connection.rollback()

    def close(self):
        return self._connection.close()

    def __getattr__(self, name):
        return getattr(self._connection, name)


def turso_compat_connect(*args, **kwargs):
    return _TursoCompatConnection()


from flask import send_from_directory, Response
from flask import send_from_directory, Response


@app.get("/robots.txt")
def web_robots_txt():
    return Response(
        "User-agent: *\\nAllow: /\\nSitemap: https://mbot-web-production.up.railway.app/sitemap.xml\\n",
        mimetype="text/plain",
    )


@app.get("/sitemap.xml")
def web_sitemap_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://mbot-web-production.up.railway.app/</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/clash</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/plinko</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/coinflip</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/roulette</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/chicken-road</loc></url>
  <url><loc>https://mbot-web-production.up.railway.app/royal-jewel-blast</loc></url>
</urlset>"""
    return Response(xml, mimetype="application/xml")


@app.get("/mroyal-play-load-icon.png")
def web_mroyal_play_load_icon():
    # Serve the shared MROYAL PLAY loading artwork from the checked-in web assets.
    response = send_from_directory(
        str(WEB_DIR / "common-assets"),
        "B7C3765F-233B-4745-A704-B451E87B6917.png",
        mimetype="image/png",
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/royal-jewel-blast/materials/<asset_name>")
def web_royal_jewel_blast_material(asset_name):
    # Serve the original user-supplied Royal Jewel Blast artwork without moving or renaming files.
    materials = {
        "landscape.png": "3DAA9A34-D7F5-438B-ADB7-C0C5AEB88117.png",
        "portrait.png": "92F1925F-CCE4-4D96-95D6-E4CA54A54934.png",
        "frame.png": "CB5A8E24-5ABE-4099-BBD6-94E449222C2A.png",
    }
    filename = materials.get(asset_name)
    if not filename:
        return "Not Found", 404
    response = send_from_directory(str(WEB_DIR / "Royal Jewel Blast" / "materials"), filename, max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/Royal Jewel Blast/<path:asset_path>")
def web_royal_jewel_blast_asset(asset_path):
    # Serve the checked-in game assets directly from their existing folder.
    response = send_from_directory(
        str(WEB_DIR / "Royal Jewel Blast"),
        asset_path,
        conditional=True,
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/royal-jewel-blast")
@app.get("/royal-jewel-blast/")
def web_royal_jewel_blast_page():
    response = send_from_directory(str(WEB_DIR), "royal-jewel-blast.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/chicken")
@app.get("/chicken.html")
@app.get("/chicken-road")
@app.get("/chicken-road/")
@app.get("/chicken-classic-road")
@app.get("/chicken-classic-road/")
def web_chicken_page():
    # All Chicken Road entry points serve the requested new-chicken Canvas game.
    response = send_from_directory(str(WEB_DIR / "new-chicken"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/clash")
@app.get("/clash.html")
def web_clash_page():
    response = send_from_directory(str(WEB_DIR), "clash.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


# Chicken Classic Road uses the same authenticated Discord account and Neon OWO ledger.
CLASSIC_ROAD_DIFFICULTIES = {
    "easy": (0.055, 0.065),
    "medium": (0.095, 0.115),
    "hard": (0.165, 0.195),
    "hardcore": (0.285, 0.325),
}


def classic_road_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_classic_road_rounds (
            round_id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'OWO',
            bet BIGINT NOT NULL,
            difficulty TEXT NOT NULL,
            steps INTEGER NOT NULL DEFAULT 0,
            coins INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS web_classic_road_one_active
        ON web_classic_road_rounds(user_id) WHERE status='active'
    """)


def classic_road_multiplier(difficulty, steps, coins):
    step_gain, coin_gain = CLASSIC_ROAD_DIFFICULTIES[difficulty]
    return round(1.0 + int(steps) * step_gain + int(coins) * coin_gain, 2)


def classic_road_csrf_ok():
    return web_th_csrf_ok()


@app.get("/api/classic-road/state")
def classic_road_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    uid = str(user["id"])
    try:
        with turso_compat_connect() as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps, coins
                    FROM web_classic_road_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (uid,))
                row = cur.fetchone()
                score = excavation_read_score(cur, uid, "OWO")
            con.commit()
        active = None
        if row:
            active = {
                "round_id": int(row[0]), "bet": int(row[1]),
                "difficulty": row[2], "steps": int(row[3]), "coins": int(row[4])
            }
        return jsonify({"ok": True, "currency": "OWO", "balance": score, "active": active})
    except Exception:
        app.logger.exception("Classic Road state failed")
        return jsonify({"error": "state_unavailable"}), 503


@app.post("/api/classic-road/start")
def classic_road_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not classic_road_csrf_ok():
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    data = request.get_json(silent=True) or {}
    bet = data.get("bet")
    difficulty = str(data.get("difficulty") or "").lower()
    if isinstance(bet, bool) or not isinstance(bet, int) or not 1 <= bet <= 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000 OWOで指定してね。"}), 400
    if difficulty not in CLASSIC_ROAD_DIFFICULTIES:
        return jsonify({"error": "invalid_difficulty"}), 400
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (uid + ":classic-road",))
                cur.execute("SELECT 1 FROM web_classic_road_rounds WHERE user_id=%s AND status='active' LIMIT 1 FOR UPDATE", (uid,))
                if cur.fetchone():
                    con.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のゲームがあるよ。"}), 409
                score = excavation_read_score(cur, uid, "OWO", lock=True)
                if score < bet:
                    con.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "OWO残高が足りないよ。"}), 400
                excavation_write_score(cur, uid, "OWO", score - bet)
                cur.execute("""
                    INSERT INTO web_classic_road_rounds(user_id, currency, bet, difficulty)
                    VALUES(%s, 'OWO', %s, %s) RETURNING round_id
                """, (uid, bet, difficulty))
                round_id = int(cur.fetchone()[0])
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET", -bet, score, score-bet, f"BET: {bet:,} / Difficulty: {difficulty}", 0)
        return jsonify({"ok": True, "round_id": round_id, "balance": score-bet, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road start failed")
        return jsonify({"error": "start_failed", "message": "ゲームを開始できなかったよ。"}), 503


@app.post("/api/classic-road/step")
def classic_road_step():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not classic_road_csrf_ok():
        return jsonify({"error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    coins = data.get("coins")
    if isinstance(coins, bool) or not isinstance(coins, int) or coins < 0:
        return jsonify({"error": "invalid_coins"}), 400
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps, coins
                    FROM web_classic_road_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (uid,))
                row = cur.fetchone()
                if not row:
                    con.rollback()
                    return jsonify({"error": "no_active_round"}), 409
                rid, bet, difficulty, old_steps, old_coins = row
                if coins < int(old_coins) or coins > int(old_coins) + 2 or int(old_steps) >= 10000:
                    con.rollback()
                    return jsonify({"error": "invalid_progress"}), 400
                steps = int(old_steps) + 1
                multiplier = classic_road_multiplier(difficulty, steps, coins)
                cur.execute("""
                    UPDATE web_classic_road_rounds
                    SET steps=%s, coins=%s WHERE round_id=%s
                """, (steps, coins, rid))
                score = excavation_read_score(cur, uid, "OWO")
            con.commit()
        return jsonify({"ok": True, "steps": steps, "coins": coins, "multiplier": multiplier, "balance": score})
    except Exception:
        app.logger.exception("Classic Road step failed")
        return jsonify({"error": "step_failed"}), 503


@app.post("/api/classic-road/cashout")
def classic_road_cashout():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not classic_road_csrf_ok():
        return jsonify({"error": "csrf_failed"}), 403
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps, coins
                    FROM web_classic_road_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (uid,))
                row = cur.fetchone()
                if not row:
                    con.rollback()
                    return jsonify({"error": "no_active_round"}), 409
                rid, bet, difficulty, steps, coins = row
                if int(steps) < 1:
                    con.rollback()
                    return jsonify({"error": "no_safe_step"}), 409
                multiplier = classic_road_multiplier(difficulty, steps, coins)
                payout = int(round(int(bet) * multiplier))
                score = excavation_read_score(cur, uid, "OWO", lock=True)
                excavation_write_score(cur, uid, "OWO", score + payout)
                cur.execute("UPDATE web_classic_road_rounds SET status='cashed_out', finished_at=NOW() WHERE round_id=%s", (rid,))
                record_web_game_activity(cur, user, "CHICKEN CLASSIC ROAD", "OWO", bet, payout, payout-int(bet))
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "CASH OUT", payout, score, score+payout, f"BET: {int(bet):,} / STEP: {int(steps)} / MULTIPLIER: {multiplier:.2f}x", payout)
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "multiplier": multiplier, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road cashout failed")
        return jsonify({"error": "cashout_failed"}), 503


@app.post("/api/classic-road/forfeit")
def classic_road_forfeit():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not classic_road_csrf_ok():
        return jsonify({"error": "csrf_failed"}), 403
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet FROM web_classic_road_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (uid,))
                row = cur.fetchone()
                if not row:
                    con.rollback()
                    return jsonify({"error": "no_active_round"}), 409
                rid, bet = int(row[0]), int(row[1])
                cur.execute("UPDATE web_classic_road_rounds SET status='lost', finished_at=NOW() WHERE round_id=%s", (rid,))
                score = excavation_read_score(cur, uid, "OWO")
                record_web_game_activity(cur, user, "CHICKEN CLASSIC ROAD", "OWO", bet, 0, -bet)
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET LOST", -bet, score, score, f"BET: {bet:,} / CRASH", 0)
        return jsonify({"ok": True, "balance": score, "lost": bet})
    except Exception:
        app.logger.exception("Classic Road forfeit failed")
        return jsonify({"error": "forfeit_failed"}), 503




# NEW CHICKEN — server-authoritative OWO score API
NEW_CHICKEN_DIFFICULTIES = {
    "easy": {"fail": 0.08, "multipliers": [1.03,1.07,1.12,1.17,1.23,1.29,1.36,1.44,1.53,1.63,1.75,1.88,2.04,2.22,2.45,2.72,3.06,3.50,4.08,4.90]},
    "medium": {"fail": 0.16, "multipliers": [1.12,1.28,1.47,1.70,1.98,2.33,2.76,3.31,4.03,4.98,6.26,8.05,10.60,14.40,20.30,30.10,47.50,81.00,152.00,320.00]},
    "hard": {"fail": 0.25, "multipliers": [1.25,1.62,2.12,2.82,3.80,5.20,7.25,10.30,14.90,22.10,33.80,53.50,88.00,152.00,278.00,540.00,1140.00,2650.00]},
    "hardcore": {"fail": 0.40, "multipliers": [1.60,2.65,4.50,7.80,13.80,25.00,46.50,89.00,176.00,360.00,765.00,1700.00,4000.00,10000.00]},
}


def new_chicken_ensure_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS web_new_chicken_rounds (
            round_id BIGSERIAL PRIMARY KEY, user_id TEXT NOT NULL,
            bet BIGINT NOT NULL, difficulty TEXT NOT NULL,
            steps INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS web_new_chicken_one_active
        ON web_new_chicken_rounds(user_id) WHERE status='active'
    """)


def new_chicken_multiplier(difficulty, steps):
    values = NEW_CHICKEN_DIFFICULTIES[difficulty]["multipliers"]
    return 1.0 if steps <= 0 else values[min(int(steps), len(values))-1]


@app.get("/api/chicken/state")
def new_chicken_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                new_chicken_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps
                    FROM web_new_chicken_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (uid,))
                row = cur.fetchone()
                score = excavation_read_score(cur, uid, "OWO")
            con.commit()
        active = None
        if row:
            active = {"round_id": int(row[0]), "bet": int(row[1]),
                      "difficulty": row[2], "steps": int(row[3]),
                      "multiplier": new_chicken_multiplier(row[2], int(row[3]))}
        return jsonify({"ok": True, "currency": "OWO", "balance": score, "active": active})
    except Exception:
        app.logger.exception("New Chicken state failed")
        return jsonify({"error": "state_unavailable"}), 503


@app.post("/api/chicken/start")
def new_chicken_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    bet = data.get("bet")
    difficulty = str(data.get("difficulty") or "easy").lower()
    if isinstance(bet, bool) or not isinstance(bet, int) or not 1 <= bet <= 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000 OWOで指定してね。"}), 400
    if difficulty not in NEW_CHICKEN_DIFFICULTIES:
        return jsonify({"error": "invalid_difficulty"}), 400
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                new_chicken_ensure_table(cur)
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (uid + ":new-chicken",))
                cur.execute("SELECT 1 FROM web_new_chicken_rounds WHERE user_id=%s AND status='active' LIMIT 1 FOR UPDATE", (uid,))
                if cur.fetchone():
                    con.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のゲームを先に終了してね。"}), 409
                score = excavation_read_score(cur, uid, "OWO", lock=True)
                if score < bet:
                    con.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "OWO残高が足りないよ。"}), 400
                excavation_write_score(cur, uid, "OWO", score - bet)
                cur.execute("""
                    INSERT INTO web_new_chicken_rounds(user_id, bet, difficulty)
                    VALUES(%s, %s, %s) RETURNING round_id
                """, (uid, bet, difficulty))
                round_id = int(cur.fetchone()[0])
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN ROAD", "BET", -bet, score, score-bet, f"BET: {bet:,} / Difficulty: {difficulty}", 0)
        return jsonify({"ok": True, "round_id": round_id, "balance": score-bet, "currency": "OWO"})
    except Exception:
        app.logger.exception("New Chicken start failed")
        return jsonify({"error": "start_failed", "message": "ゲームを開始できなかったよ。"}), 503


@app.post("/api/chicken/step")
def new_chicken_step():
    import random
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                new_chicken_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps
                    FROM web_new_chicken_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (uid,))
                row = cur.fetchone()
                if not row:
                    con.rollback()
                    return jsonify({"error": "no_round", "message": "先にPLAYしてね。"}), 409
                rid, bet, difficulty, steps = int(row[0]), int(row[1]), row[2], int(row[3])
                config = NEW_CHICKEN_DIFFICULTIES[difficulty]
                if steps >= len(config["multipliers"]):
                    con.rollback()
                    return jsonify({"error": "round_complete"}), 409
                steps += 1
                crashed = random.random() < config["fail"]
                multiplier = new_chicken_multiplier(difficulty, steps)
                score = excavation_read_score(cur, uid, "OWO")
                if crashed:
                    cur.execute("UPDATE web_new_chicken_rounds SET steps=%s,status='lost',finished_at=NOW() WHERE round_id=%s", (steps, rid))
                    record_web_game_activity(cur, user, "CHICKEN ROAD", "OWO", bet, 0, -bet)
                else:
                    cur.execute("UPDATE web_new_chicken_rounds SET steps=%s WHERE round_id=%s", (steps, rid))
            con.commit()
        if crashed:
            schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN ROAD", "BET LOST", -bet, score, score, f"BET: {bet:,} / STEP: {steps} / CRASH", 0)
        return jsonify({"ok": True, "balance": score, "steps": steps, "multiplier": multiplier, "crashed": crashed, "currency": "OWO"})
    except Exception:
        app.logger.exception("New Chicken step failed")
        return jsonify({"error": "step_failed"}), 503


@app.post("/api/chicken/cashout")
def new_chicken_cashout():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    uid = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                new_chicken_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps
                    FROM web_new_chicken_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (uid,))
                row = cur.fetchone()
                if not row:
                    con.rollback()
                    return jsonify({"error": "no_round", "message": "キャッシュアウトできるゲームがないよ。"}), 409
                rid, bet, difficulty, steps = int(row[0]), int(row[1]), row[2], int(row[3])
                if steps <= 0:
                    con.rollback()
                    return jsonify({"error": "cashout_too_early"}), 409
                multiplier = new_chicken_multiplier(difficulty, steps)
                payout = int(bet * multiplier)
                score = excavation_read_score(cur, uid, "OWO", lock=True)
                excavation_write_score(cur, uid, "OWO", score + payout)
                cur.execute("UPDATE web_new_chicken_rounds SET status='cashed_out',finished_at=NOW() WHERE round_id=%s", (rid,))
                record_web_game_activity(cur, user, "CHICKEN ROAD", "OWO", bet, payout, payout-bet)
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN ROAD", "CASH OUT", payout, score, score+payout, f"BET: {bet:,} / STEP: {steps} / MULTIPLIER: {multiplier:.2f}x", payout)
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "multiplier": multiplier, "currency": "OWO"})
    except Exception:
        app.logger.exception("New Chicken cashout failed")
        return jsonify({"error": "cashout_failed"}), 503


# Serve Crazy Time's nested BET artwork explicitly. The app's normal static route
# does not expose arbitrary nested web/ paths, so these URLs otherwise return 404.
@app.get("/game-icons/crazy-time/<path:filename>")
def web_crazy_time_bet_asset(filename):
    allowed = {
        "bet_1.png", "bet_2.png", "bet_5.png", "bet_10.png",
        "bet_coin_flip.png", "bet_pachinko.png",
        "bet_cash_hunt.png", "bet_crazy_time.png",
    }
    if filename not in allowed:
        return "Not Found", 404
    response = send_from_directory(str(WEB_DIR / "game-icons" / "crazy-time"), filename, max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# The lobby uses the Crazy Time BET artwork as its game tile artwork.
@app.get("/game-icon/crazy_time.png")
def web_crazy_time_lobby_icon():
    # Use the existing full Crazy Time lobby artwork already stored in web/game-icons.
    response = send_from_directory(
        str(WEB_DIR / "game-icons"),
        "DECBC2C8-B677-4F33-AE16-B4C221DF3BF5.png",
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/crazy-time")
@app.get("/crazy-time/")
def web_crazy_time_page():
    # Crazy Time is a score-only demo game. Keep its existing page and assets in place.
    response = send_from_directory(str(WEB_DIR), "crazy_time.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response



# BLACKJACK SINGLE ONLINE TABLE API
# Railway starts web_only.py (not web/app.py), so register the shared table routes here.
import json
import secrets

# BLACKJACK shared seven-table presence
@app.get("/api/blackjack/tables")
def api_blackjack_tables():
    user = session.get("user")
    if not user: return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player',
                    seat_index SMALLINT,
                    entered BOOLEAN NOT NULL DEFAULT FALSE,
                    last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id,user_id))""")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS seat_index SMALLINT")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS entered BOOLEAN NOT NULL DEFAULT FALSE")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW()")
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < NOW() - INTERVAL '3 minutes'")
                cursor.execute("""SELECT table_id,COUNT(*) FROM web_blackjack_table_presence GROUP BY table_id""")
                counts={int(r[0]):int(r[1]) for r in cursor.fetchall()}
                cursor.execute("SELECT COUNT(DISTINCT table_id) FROM web_blackjack_table_presence WHERE user_id=%s",(str(user["id"]),))
                mine=int(cursor.fetchone()[0] or 0)
            connection.commit()
        return jsonify({"ok":True,"my_table_count":mine,"tables":[{"table_id":i,"count":counts.get(i,0)} for i in (1,)]})
    except Exception:
        app.logger.exception("Blackjack table list failed")
        return jsonify({"ok":False,"error":"table_list_failed"}),503

@app.post("/api/blackjack/tables/join")
def api_blackjack_table_join():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not session.get("web_csrf_token") or request.headers.get("X-CSRF-Token") != session.get("web_csrf_token"):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        table_id = int(data.get("table_id", 1))
    except (TypeError, ValueError):
        table_id = 0
    if table_id != 1:
        return jsonify({"ok": False, "error": "invalid_table"}), 400

    uid = str(user["id"])
    username = str(user.get("display_name") or user.get("username") or "Player")[:64]
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player', seat_index SMALLINT,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id, user_id))""")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS seat_index SMALLINT")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS entered BOOLEAN NOT NULL DEFAULT FALSE")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW()")
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("blackjack-single-table",))
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (uid,))
                # This game has only one table: remove any legacy registrations on tables 2-7.
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE user_id=%s AND table_id<>1", (uid,))
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < NOW() - INTERVAL '3 minutes'")
                # Keep existing seat assignments stable. Only new users receive the
                # lowest currently free seat; never reorder players by heartbeat time.
                cursor.execute("SELECT seat_index FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s", (uid,))
                existing = cursor.fetchone()
                if existing is None:
                    cursor.execute("SELECT COUNT(*) FROM web_blackjack_table_presence WHERE table_id=1")
                    count = int(cursor.fetchone()[0] or 0)
                    if count >= 7:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "table_full", "message": "この卓は満席です。"}), 409
                    cursor.execute("""
                        SELECT seat FROM generate_series(0,6) AS seat
                        WHERE NOT EXISTS (
                            SELECT 1 FROM web_blackjack_table_presence
                            WHERE table_id=1 AND seat_index=seat
                        ) ORDER BY seat LIMIT 1
                    """)
                    seat_row = cursor.fetchone()
                    if not seat_row:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "table_full", "message": "この卓は満席です。"}), 409
                    cursor.execute("""
                        INSERT INTO web_blackjack_table_presence(table_id,user_id,username,seat_index,last_seen)
                        VALUES(1,%s,%s,%s,NOW())
                    """, (uid, username, int(seat_row[0])))
                else:
                    cursor.execute("""
                        UPDATE web_blackjack_table_presence
                        SET username=%s, last_seen=NOW(), last_activity_at=NOW()
                        WHERE table_id=1 AND user_id=%s
                    """, (username, uid))
                cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS web_blackjack_presence_seat_uq ON web_blackjack_table_presence(table_id,seat_index) WHERE seat_index IS NOT NULL")
                cursor.execute("SELECT COUNT(*) FROM web_blackjack_table_presence WHERE table_id=1")
                count = int(cursor.fetchone()[0] or 0)
                cursor.execute("SELECT seat_index FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s", (uid,))
                seat = int(cursor.fetchone()[0])
            connection.commit()
        return jsonify({"ok": True, "table_id": 1, "count": count, "seat_index": seat})
    except Exception:
        app.logger.exception("Blackjack single-table join failed")
        return jsonify({"ok": False, "error": "table_join_failed", "message": "1卓目への参加処理に失敗しました。ページを再読み込みしてください。"}), 503

@app.post("/api/blackjack/tables/heartbeat")
def api_blackjack_table_heartbeat():
    user=session.get("user")
    if not user:return jsonify({"ok":False,"error":"login_required"}),401
    if not session.get("web_csrf_token") or request.headers.get("X-CSRF-Token")!=session.get("web_csrf_token"):
        return jsonify({"ok":False,"error":"csrf_failed"}),403
    data=request.get_json(silent=True) or {}
    try: table_id=int(data.get("table_id",0))
    except (TypeError,ValueError): table_id=0
    if table_id != 1:return jsonify({"ok":False,"error":"invalid_table"}),400
    try:
        uid = str(user["id"])
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                # A heartbeat keeps the connection visible, but does not reset the
                # three-minute idle timer. During an active shared hand, however,
                # keep every participant's seat alive even while waiting for a turn.
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("INSERT INTO web_blackjack_shared_tables(table_id,state) VALUES(%s,'{}'::jsonb) ON CONFLICT(table_id) DO NOTHING", (table_id,))
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=%s", (table_id,))
                state_row = cursor.fetchone()
                shared = state_row[0] if state_row else {}
                if isinstance(shared, str):
                    shared = json.loads(shared)
                phase = str((shared or {}).get("phase") or "waiting")
                active_ids = {
                    str(p.get("user_id"))
                    for key in ("players", "waiting_players")
                    for p in ((shared or {}).get(key) or [])
                    if isinstance(p, dict)
                }
                if phase in ("entry", "betting", "playing", "dealer") and uid in active_ids:
                    cursor.execute("""UPDATE web_blackjack_table_presence
                        SET last_seen=NOW(),last_activity_at=NOW()
                        WHERE table_id=%s AND user_id=%s""", (table_id,uid))
                else:
                    cursor.execute("""UPDATE web_blackjack_table_presence
                        SET last_seen=NOW()
                        WHERE table_id=%s AND user_id=%s""", (table_id,uid))
                found=cursor.rowcount>0
            connection.commit()
        return jsonify({"ok":found})
    except Exception:
        app.logger.exception("Blackjack table heartbeat failed")
        return jsonify({"ok":False,"error":"heartbeat_failed"}),503


# BLACKJACK online table roster (shared across browsers)
@app.get("/api/blackjack/tables/state")
def api_blackjack_table_state():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        table_id = int(request.args.get("table_id", 0))
    except (TypeError, ValueError):
        table_id = 0
    if table_id != 1:
        return jsonify({"ok": False, "error": "invalid_table"}), 400
    try:
        uid = str(user["id"])
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player',
                    seat_index SMALLINT,
                    entered BOOLEAN NOT NULL DEFAULT FALSE,
                    last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id,user_id))""")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS seat_index SMALLINT")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS entered BOOLEAN NOT NULL DEFAULT FALSE")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW()")
                # Serialize roster reads with joins, but preserve each player's assigned seat.
                # Heartbeat timing must never move a player to a different chair.
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("blackjack-single-table",))
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < NOW() - INTERVAL '3 minutes'")
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS web_blackjack_presence_seat_uq
                    ON web_blackjack_table_presence(table_id,seat_index)
                    WHERE seat_index IS NOT NULL
                """)
                cursor.execute("""SELECT user_id, username, seat_index, entered
                    FROM web_blackjack_table_presence
                    WHERE table_id=%s ORDER BY seat_index""", (table_id,))
                rows = cursor.fetchall()
            connection.commit()
        players = [
            {"user_id": str(row[0]), "username": str(row[1]),
             "seat_index": int(row[2]), "entered": bool(row[3]), "is_me": str(row[0]) == uid}
            for row in rows
        ]
        my_seat = next((p["seat_index"] for p in players if p["is_me"]), None)
        return jsonify({"ok": True, "table_id": 1, "players": players,
                         "my_seat": my_seat, "count": len(players)})
    except Exception:
        app.logger.exception("Blackjack table state failed")
        return jsonify({"ok": False, "error": "table_state_failed"}), 503



def _bj_new_shoe():
    return [rank for _ in range(6) for rank in
            ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
            for _suit in ("S", "H", "D", "C")]

def _bj_card_value(cards):
    total = 0
    aces = 0
    for card in cards:
        rank = card["rank"]
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("K", "Q", "J"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total

def _bj_draw(state):
    if not state.get("shoe"):
        state["shoe"] = _bj_new_shoe()
        secrets.SystemRandom().shuffle(state["shoe"])
    rank = state["shoe"].pop()
    return {"rank": rank, "suit": secrets.choice(("S", "H", "D", "C"))}

@app.get("/api/blackjack/shared/state")
def api_blackjack_shared_state():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        table_id = int(request.args.get("table_id", 0))
    except (TypeError, ValueError):
        table_id = 0
    if table_id != 1:
        return jsonify({"ok": False, "error": "invalid_table"}), 400
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=%s FOR UPDATE", (table_id,))
                row = cursor.fetchone()
                state = row[0] if row else {}
                if isinstance(state, str):
                    state = json.loads(state)
                if state.get("phase") == "entry" and int(state.get("entry_deadline_ms", 0) or 0) <= int(__import__("time").time() * 1000):
                    state["phase"] = "betting" if state.get("players") else "waiting"
                    state["waiting_players"] = []
                    state["dealer_cards"] = []
                    state.pop("entry_deadline_ms", None)
                    state["entry_window_closed"] = bool(state.get("players"))
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                   (json.dumps(state), table_id))
                # Recover a round where the last player already stood but the
                # previous request left the shared state in "playing"/"dealer".
                players = state.get("players") or []
                if state.get("phase") in ("playing", "dealer") and not any(p.get("status") == "playing" for p in players):
                    dealer_cards = state.get("dealer_cards") or []
                    while dealer_cards and _bj_card_value(dealer_cards) < 17:
                        dealer_cards.append(_bj_draw(state))
                    if dealer_cards:
                        dealer_total = _bj_card_value(dealer_cards)
                        for p in players:
                            # Only settle participants that have not already been settled.
                            if p.get("status") in ("win", "loss", "push", "cancelled"):
                                continue
                            total = _bj_card_value(p.get("cards") or [])
                            if p.get("status") == "bust" or (dealer_total <= 21 and dealer_total > total):
                                payout, p["status"] = 0, "loss"
                            elif total > dealer_total or dealer_total > 21:
                                payout, p["status"] = int(p.get("bet", 0)) * 2, "win"
                            else:
                                payout, p["status"] = int(p.get("bet", 0)), "push"
                            p["payout"] = payout
                            cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s",
                                           (payout, p["user_id"]))
                    state["phase"] = "finished"
                    state["current_index"] = -1
                    state["dealer_cards"] = dealer_cards
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                   (json.dumps(state), table_id))
                # Emergency close for a round stranded by an earlier client/action.
                # This path is idempotent and never credits a second payout.
                players = state.get("players") or []
                phase_now = state.get("phase")
                # Never auto-finish the betting phase: newly entered players are
                # intentionally "waiting" with no cards until the shared deal action.
                if players and phase_now in ("playing", "dealer"):
                    has_actionable_player = any(p.get("status") == "playing" for p in players)
                    if not has_actionable_player:
                        dealer_cards = state.get("dealer_cards") or []
                        if dealer_cards:
                            while _bj_card_value(dealer_cards) < 17:
                                dealer_cards.append(_bj_draw(state))
                            state["dealer_cards"] = dealer_cards
                        dealer_total = _bj_card_value(dealer_cards) if dealer_cards else 0
                        for p in players:
                            if p.get("status") in ("waiting", "playing", "stood", "bust", "stand"):
                                total = _bj_card_value(p.get("cards") or [])
                                if p.get("status") == "bust" or (dealer_cards and dealer_total <= 21 and dealer_total > total):
                                    p["status"] = "loss"
                                elif dealer_cards and (total > dealer_total or dealer_total > 21):
                                    p["status"] = "win"
                                else:
                                    p["status"] = "push"
                        state["phase"] = "finished"
                        state["current_index"] = -1
                        cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                       (json.dumps(state), table_id))
        if isinstance(state, str):
            state = json.loads(state)
        public_state = dict(state or {})
        # Never expose the remaining shoe to clients; the server owns card order.
        public_state.pop("shoe", None)
        return jsonify({"ok": True, "table_id": table_id, "state": public_state,
                        "viewer_id": str(user["id"])})
    except Exception:
        app.logger.exception("Blackjack shared state read failed")
        return jsonify({"ok": False, "error": "shared_state_unavailable"}), 503

@app.post("/api/blackjack/shared/action")
def api_blackjack_shared_action():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "")
    try:
        table_id = int(data.get("table_id", 0))
        bet = int(data.get("bet", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    if table_id != 1 or action not in ("start", "open_entry", "deal", "hit", "stand", "double"):
        return jsonify({"ok": False, "error": "invalid_request"}), 400

    uid = str(user["id"])
    display = str(user.get("display_name") or user.get("username") or "Player")[:32]
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", (910000 + table_id,))
                cursor.execute("INSERT INTO web_blackjack_shared_tables(table_id,state) VALUES(%s,'{}'::jsonb) ON CONFLICT(table_id) DO NOTHING", (table_id,))
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=%s FOR UPDATE", (table_id,))
                state = cursor.fetchone()[0] or {}
                if isinstance(state, str):
                    state = json.loads(state)
                state.setdefault("players", [])
                state.setdefault("waiting_players", [])
                state.setdefault("dealer_cards", [])
                players = state["players"]
                waiting = state["waiting_players"]
                phase = state.get("phase", "waiting")
                player = next((p for p in players if p.get("user_id") == uid), None)
                queued = next((p for p in waiting if p.get("user_id") == uid), None)

                if action == "open_entry":
                    if phase == "finished":
                        state["phase"] = "entry"
                        state["players"] = []
                        state["waiting_players"] = []
                        state["dealer_cards"] = []
                        state["shoe"] = _bj_new_shoe()
                        secrets.SystemRandom().shuffle(state["shoe"])
                        state["round_id"] = secrets.token_urlsafe(12)
                        state["current_index"] = -1
                        state["entry_deadline_ms"] = int(__import__("time").time() * 1000) + 10000
                        cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                       (json.dumps(state), table_id))
                        connection.commit()
                        public_state = dict(state)
                        public_state.pop("shoe", None)
                        return jsonify({"ok": True, "state": public_state})
                    connection.rollback()
                    return jsonify({"ok": False, "error": "entry_not_ready"}), 409

                if action == "start":
                    if phase in ("entry", "betting") and int(state.get("entry_deadline_ms", 0) or 0) < int(__import__("time").time() * 1000):
                        state["phase"] = "waiting"
                        state["players"] = []
                        state["waiting_players"] = []
                        state["dealer_cards"] = []
                        cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                       (json.dumps(state), table_id))
                        connection.commit()
                        return jsonify({"ok": False, "error": "entry_expired", "state": state}), 409
                    if phase not in ("waiting", "entry", "betting", "playing", "dealer"):
                        connection.rollback()
                        return jsonify({"ok": False, "error": "entry_closed"}), 409
                    if bet < 1 or bet > 100000000:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "invalid_bet"}), 400
                    if player or queued:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "already_joined"}), 409
                    # Do not debit score unless this account already owns a unique seat.
                    cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                        table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                        username TEXT NOT NULL DEFAULT 'Player', seat_index SMALLINT,
                        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY(table_id,user_id))""")
                    cursor.execute("SELECT seat_index FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s FOR UPDATE", (uid,))
                    presence = cursor.fetchone()
                    if not presence or presence[0] is None:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "seat_not_registered",
                                        "message": "座席登録が完了していません。卓への接続後にもう一度押してください。"}), 409
                    if phase in ("playing", "dealer"):
                        if len(waiting) + len(players) >= 7:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "table_full"}), 409
                    elif phase in ("betting", "entry"):
                        if len(players) >= 7:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "table_full"}), 409
                    elif len(waiting) >= 7:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "table_full"}), 409

                    cursor.execute("INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING", (uid,))
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (uid,))
                    score = int(cursor.fetchone()[0] or 0)
                    if score < bet:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "insufficient_balance", "balance": score}), 400
                    cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s", (bet, uid))
                    cursor.execute("UPDATE web_blackjack_table_presence SET entered=TRUE,last_seen=NOW(),last_activity_at=NOW() WHERE table_id=1 AND user_id=%s", (uid,))
                    new_player = {"user_id": uid, "username": display, "bet": bet,
                                  "cards": [], "status": "waiting", "payout": 0}
                    if phase in ("playing", "dealer"):
                        waiting.append(new_player)
                    elif phase in ("betting", "entry"):
                        players.append(new_player)
                    else:
                        # First click during the entry window creates the next round.
                        players = [new_player]
                        state = {"phase": "betting", "players": players, "waiting_players": [],
                                 "dealer_cards": [], "shoe": _bj_new_shoe(), "current_index": 0,
                                 "round_id": secrets.token_urlsafe(12),
                                 # Keep the shared entry window open for other accounts.
                                 "entry_deadline_ms": int(__import__("time").time() * 1000) + 10000}
                        secrets.SystemRandom().shuffle(state["shoe"])
                    state["players"] = players
                    state["waiting_players"] = waiting if phase != "waiting" and phase != "finished" else state.get("waiting_players", [])
                    if phase == "entry":
                        # First accepted Deal Now opens the shared betting/entry window.
                        state["phase"] = "betting"
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                   (json.dumps(state), table_id))
                    connection.commit()
                    public_state = dict(state)
                    public_state.pop("shoe", None)
                    return jsonify({"ok": True, "state": public_state, "balance": score-bet,
                                    "queued": phase in ("playing", "dealer")})

                if action == "deal":
                    if phase != "betting" or not player:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "cannot_deal"}), 409
                    # Deal in table order: each occupied player seat from right to left,
                    # then dealer, then repeat for the second card.
                    visual_order = (3, 2, 4, 1, 5, 0, 6)
                    seat_rows = {}
                    cursor.execute("SELECT user_id,seat_index FROM web_blackjack_table_presence WHERE table_id=1")
                    seat_rows = {str(row[0]): int(row[1]) for row in cursor.fetchall() if row[1] is not None}
                    players.sort(key=lambda p: visual_order[seat_rows.get(str(p.get("user_id")), 3)], reverse=True)
                    for p in players:
                        if p.get("status") == "waiting":
                            p["cards"] = []
                            p["status"] = "playing"
                    for card_index in range(2):
                        for p in players:
                            if p.get("status") == "playing":
                                p["cards"].append(_bj_draw(state))
                        state["dealer_cards"].append(_bj_draw(state))
                    state.pop("entry_window_closed", None)
                    state["phase"] = "playing"
                    state["current_index"] = 0
                    # Automatically stand on a natural 21 and find the first actionable seat.
                    while state["current_index"] < len(players):
                        p = players[state["current_index"]]
                        if p["status"] == "playing" and _bj_card_value(p["cards"]) == 21:
                            p["status"] = "stood"
                        if p["status"] == "playing":
                            break
                        state["current_index"] += 1
                    if state["current_index"] >= len(players):
                        state["phase"] = "dealer"
                        while _bj_card_value(state["dealer_cards"]) < 17:
                            state["dealer_cards"].append(_bj_draw(state))
                        dealer_total = _bj_card_value(state["dealer_cards"])
                        for p in players:
                            total = _bj_card_value(p["cards"])
                            if p["status"] == "bust" or (dealer_total <= 21 and dealer_total > total):
                                payout, p["status"] = 0, "loss"
                            elif total > dealer_total or dealer_total > 21:
                                payout, p["status"] = int(p["bet"]) * 2, "win"
                            else:
                                payout, p["status"] = int(p["bet"]), "push"
                            p["payout"] = payout
                            cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s", (payout, p["user_id"]))
                        state["phase"] = "finished"
                        state["current_index"] = -1

                elif action in ("hit", "stand", "double"):
                    cursor.execute("UPDATE web_blackjack_table_presence SET last_activity_at=NOW(),last_seen=NOW() WHERE table_id=1 AND user_id=%s", (uid,))
                    if phase != "playing" or not player or player.get("status") != "playing":
                        connection.rollback()
                        return jsonify({"ok": False, "error": "not_active"}), 409
                    current_index = int(state.get("current_index", 0))
                    if current_index >= len(players) or players[current_index].get("user_id") != uid:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "not_your_turn"}), 409
                    if action == "hit":
                        player["cards"].append(_bj_draw(state))
                        total = _bj_card_value(player["cards"])
                        if total > 21:
                            player["status"] = "bust"
                        elif total == 21:
                            player["status"] = "stood"
                    elif action == "double":
                        if len(player.get("cards", [])) != 2:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "double_not_allowed"}), 409
                        extra = int(player["bet"])
                        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (uid,))
                        score_row = cursor.fetchone()
                        score = int(score_row[0] or 0) if score_row else 0
                        if score < extra:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "insufficient_balance", "balance": score}), 400
                        cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s", (extra, uid))
                        player["bet"] += extra
                        player["cards"].append(_bj_draw(state))
                        player["status"] = "bust" if _bj_card_value(player["cards"]) > 21 else "stood"
                    else:
                        player["status"] = "stood"

                    # A hit does not end the player's turn unless it busts or reaches 21.
                    # Advance only after stand, double, bust, or 21.
                    if action == "hit" and player.get("status") == "playing":
                        state["current_index"] = current_index
                        next_index = current_index
                    else:
                        next_index = current_index + 1
                        while next_index < len(players) and players[next_index].get("status") != "playing":
                            next_index += 1
                    if next_index >= len(players):
                        state["phase"] = "dealer"
                        while _bj_card_value(state["dealer_cards"]) < 17:
                            state["dealer_cards"].append(_bj_draw(state))
                        dealer_total = _bj_card_value(state["dealer_cards"])
                        for p in players:
                            total = _bj_card_value(p["cards"])
                            if p["status"] == "bust" or (dealer_total <= 21 and dealer_total > total):
                                payout, p["status"] = 0, "loss"
                            elif total > dealer_total or dealer_total > 21:
                                payout, p["status"] = int(p["bet"]) * 2, "win"
                            else:
                                payout, p["status"] = int(p["bet"]), "push"
                            p["payout"] = payout
                            cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s", (payout, p["user_id"]))
                        state["phase"] = "finished"
                        state["current_index"] = -1
                    else:
                        state["current_index"] = next_index

                else:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "invalid_action"}), 400

                cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                               (json.dumps(state), table_id))
            connection.commit()
        public_state = dict(state)
        public_state.pop("shoe", None)
        return jsonify({"ok": True, "state": public_state})
    except Exception:
        app.logger.exception("Blackjack shared action failed")
        return jsonify({"ok": False, "error": "shared_action_failed"}), 503

# ==================================================

if __name__ == "__main__":
    run_web()
