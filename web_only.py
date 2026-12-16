"""Run the Flask web app without starting the Discord bot process."""

from main import (app, run_web, WEB_DIR, DATABASE_URL, psycopg2, session, request, jsonify, web_th_csrf_ok, excavation_read_balance, excavation_write_balance, schedule_web_coin_log, record_web_game_activity)
from flask import send_from_directory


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
def web_chicken_page():
    # Serve the user's original CHICKEN ROAD 2.0 implementation.
    response = send_from_directory(str(WEB_DIR / "new-chicken"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/chicken-road")
@app.get("/chicken-road/")
def web_chicken_road_page():
    # Keep the original Chicken Road separate from Chicken Classic Road.
    response = send_from_directory(str(WEB_DIR / "chicken-road"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/chicken-classic-road")
@app.get("/chicken-classic-road/")
def web_chicken_classic_road_page():
    response = send_from_directory(str(WEB_DIR / "chicken-classic-road"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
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
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as con:
            with con.cursor() as cur:
                classic_road_ensure_table(cur)
                cur.execute("""
                    SELECT round_id, bet, difficulty, steps, coins
                    FROM web_classic_road_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (uid,))
                row = cur.fetchone()
                balance = excavation_read_balance(cur, uid, "OWO")
            con.commit()
        active = None
        if row:
            active = {
                "round_id": int(row[0]), "bet": int(row[1]),
                "difficulty": row[2], "steps": int(row[3]), "coins": int(row[4])
            }
        return jsonify({"ok": True, "currency": "OWO", "balance": balance, "active": active})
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
                balance = excavation_read_balance(cur, uid, "OWO", lock=True)
                if balance < bet:
                    con.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "OWO残高が足りないよ。"}), 400
                excavation_write_balance(cur, uid, "OWO", balance - bet)
                cur.execute("""
                    INSERT INTO web_classic_road_rounds(user_id, currency, bet, difficulty)
                    VALUES(%s, 'OWO', %s, %s) RETURNING round_id
                """, (uid, bet, difficulty))
                round_id = int(cur.fetchone()[0])
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET", -bet, balance, balance-bet, f"BET: {bet:,} / Difficulty: {difficulty}", 0)
        return jsonify({"ok": True, "round_id": round_id, "balance": balance-bet, "currency": "OWO"})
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
                balance = excavation_read_balance(cur, uid, "OWO")
            con.commit()
        return jsonify({"ok": True, "steps": steps, "coins": coins, "multiplier": multiplier, "balance": balance})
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
                balance = excavation_read_balance(cur, uid, "OWO", lock=True)
                excavation_write_balance(cur, uid, "OWO", balance + payout)
                cur.execute("UPDATE web_classic_road_rounds SET status='cashed_out', finished_at=NOW() WHERE round_id=%s", (rid,))
                record_web_game_activity(cur, user, "CHICKEN CLASSIC ROAD", "OWO", bet, payout, payout-int(bet))
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "CASH OUT", payout, balance, balance+payout, f"BET: {int(bet):,} / STEP: {int(steps)} / MULTIPLIER: {multiplier:.2f}x", payout)
        return jsonify({"ok": True, "balance": balance+payout, "payout": payout, "multiplier": multiplier, "currency": "OWO"})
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
                balance = excavation_read_balance(cur, uid, "OWO")
                record_web_game_activity(cur, user, "CHICKEN CLASSIC ROAD", "OWO", bet, 0, -bet)
            con.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET LOST", -bet, balance, balance, f"BET: {bet:,} / CRASH", 0)
        return jsonify({"ok": True, "balance": balance, "lost": bet})
    except Exception:
        app.logger.exception("Classic Road forfeit failed")
        return jsonify({"error": "forfeit_failed"}), 503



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


if __name__ == "__main__":
    run_web()
