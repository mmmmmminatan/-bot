"""Run the Flask web app without starting the Discord bot process."""

# The web process must use Cloudflare D1; keep the Discord bot process independent.
import os
os.environ["DATABASE_BACKEND"] = "d1"

from main import (
    app, run_web, WEB_DIR, session, request, jsonify, web_th_csrf_ok,
    excavation_read_score, excavation_write_score, schedule_web_coin_log,
    record_web_game_activity, web_discord_link_request,
)
from database import connect, invalidate_owo_balance_cache
from flask import send_from_directory

import json
import math
import os
import secrets
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from main import DATABASE_URL
from datetime import datetime, timedelta, timezone
import threading
import time


# SPORTS FIXTURES — this is the active Railway entrypoint (fast_web.py -> web_only.py).
_sports_fixtures_cache = {"expires": 0, "data": None}
_sports_fixtures_lock = threading.Lock()

@app.get("/api/sports/fixtures")
def api_sports_fixtures():
    now = time.time()
    cached = _sports_fixtures_cache
    if cached["data"] is not None and cached["expires"] > now:
        response = jsonify(cached["data"])
        response.headers["Cache-Control"] = "no-store"
        return response

    with _sports_fixtures_lock:
        now = time.time()
        if (_sports_fixtures_cache["data"] is not None
                and _sports_fixtures_cache["expires"] > now):
            response = jsonify(_sports_fixtures_cache["data"])
            response.headers["Cache-Control"] = "no-store"
            return response
        try:
            jst = timezone(timedelta(hours=9))
            today = datetime.now(jst).date()
            last_day = today + timedelta(days=90)
            date_from = today.strftime("%Y%m%d")
            date_to = last_day.strftime("%Y%m%d")
            url = (
                "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard"
                f"?limit=100&dates={date_from}-{date_to}"
            )
            req = Request(url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; MBET-Sports/1.0)",
                "Accept": "application/json",
            })
            with urlopen(req, timeout=12) as upstream:
                payload = json.loads(upstream.read().decode("utf-8"))

            matches = []
            for event in payload.get("events", []):
                competitions = event.get("competitions") or []
                if not competitions:
                    continue
                competitors = competitions[0].get("competitors") or []
                home = next((team for team in competitors if team.get("homeAway") == "home"), None)
                away = next((team for team in competitors if team.get("homeAway") == "away"), None)
                if not home or not away:
                    continue
                status = (event.get("status") or {}).get("type") or {}
                state = str(status.get("state") or "pre").lower()
                if status.get("completed") or state in ("post", "final", "completed"):
                    continue
                if state not in ("pre", "in", "live"):
                    continue
                try:
                    kickoff = datetime.fromisoformat(
                        str(event.get("date") or "").replace("Z", "+00:00")
                    ).astimezone(jst)
                    if kickoff.date() < today or kickoff.date() > last_day:
                        continue
                    date_label = kickoff.strftime("%Y/%m/%d（%a）")
                    time_label = kickoff.strftime("%H:%M")
                except (TypeError, ValueError):
                    continue

                def team_data(item):
                    team = item.get("team") or {}
                    logos = team.get("logos") or []
                    return {
                        "name": team.get("displayName") or team.get("name") or "TBD",
                        "logo": team.get("logo") or (logos[0].get("href") if logos else None),
                    }

                matches.append({
                    "id": str(event.get("id") or ""),
                    "date": date_label,
                    "time": time_label,
                    "status": "ライブ" if state in ("in", "live") else "試合予定",
                    "home": team_data(home),
                    "away": team_data(away),
                })

            matches.sort(key=lambda item: (item["date"], item["time"], item["id"]))
            data = {
                "ok": True,
                "league": "ENGLAND · PREMIER LEAGUE",
                "matches": matches[:100],
                "updated_at": datetime.now(jst).isoformat(),
            }
            _sports_fixtures_cache.update({"data": data, "expires": time.time() + 600})
        except Exception as exc:
            app.logger.exception("Sports fixtures fetch failed")
            if _sports_fixtures_cache["data"] is not None:
                data = dict(_sports_fixtures_cache["data"])
                data["stale"] = True
            else:
                return jsonify({
                    "ok": False,
                    "error": "fixture_source_unavailable",
                    "message": str(exc)[:240],
                    "matches": [],
                }), 503

    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response

 
@app.after_request
def disable_plinko_page_cache(response):
    # Safari may otherwise keep the previous inline Plinko script and send
    # the obsolete one-step settlement payload (which lacks action=debit/payout).
    if request.path in ("/plinko", "/plinko.html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response



# DICE web game — Railway runs fast_web.py -> web_only.py, not web/app.py.
@app.get("/dice")
@app.get("/dice.html")
def dice_page():
    response = send_from_directory(str(WEB_DIR), "dice.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.post("/api/dice/play")
def api_dice_play():
    """Settle one DICE round against the signed-in user's OWO score."""
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    # Railway's actual entrypoint is fast_web.py -> web_only.py.
    # The shared /api/me endpoint issues web_csrf_token, not csrf_token.
    token = session.get("web_csrf_token") or session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied or not secrets.compare_digest(str(token), str(supplied)):
        app.logger.warning(
            "DICE csrf_failed user_id=%s token_present=%s web_csrf_present=%s",
            str(user.get("id") or ""), bool(supplied), bool(session.get("web_csrf_token"))
        )
        return jsonify({"ok": False, "error": "csrf_failed",
                        "message": "認証情報が一致しません。ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503

    data = request.get_json(silent=True) or {}
    try:
        raw_bet = data.get("bet")
        if isinstance(raw_bet, bool):
            raise ValueError("invalid bet")
        bet_value = float(raw_bet)
        if not math.isfinite(bet_value) or not bet_value.is_integer():
            raise ValueError("bet must be an integer")
        bet = int(bet_value)
        target_hundredths = int(data.get("target"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_parameters",
                        "message": "BETとターゲットを確認してください。"}), 400

    if bet < 1 or bet > 1_000_000 or target_hundredths < 200 or target_hundredths > 9800:
        return jsonify({"ok": False, "error": "invalid_parameters",
                        "message": "BETは1〜1,000,000 OWO、ターゲットは2〜98で指定してください。"}), 400

    is_roll_over = bool(data.get("is_roll_over", True))
    user_id = str(user.get("id") or "")
    if not user_id:
        return jsonify({"ok": False, "error": "login_required"}), 401

    roll_hundredths = secrets.randbelow(10_000)
    won = roll_hundredths > target_hundredths if is_roll_over else roll_hundredths < target_hundredths
    roll = roll_hundredths / 100.0
    win_chance = ((9999 - target_hundredths) if is_roll_over else target_hundredths) / 10_000.0
    # Match the four-decimal multiplier shown in the DICE browser UI.
    multiplier = round(0.98 / win_chance, 4)
    payout = int(math.floor(bet * multiplier)) if won else 0

    try:
        with connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) ON CONFLICT (user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE",
                    (user_id,),
                )
                row = cursor.fetchone()
                current = int(row[0] or 0) if row else 0
                if current < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "balance": current, "message": "OWOスコア残高が不足しています。"}), 400

                new_balance = current - bet + payout
                cursor.execute(
                    "UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                    (new_balance, user_id),
                )
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_dice_rounds (
                    round_id BIGSERIAL PRIMARY KEY, user_id TEXT NOT NULL, bet BIGINT NOT NULL,
                    target NUMERIC(6,2) NOT NULL, is_roll_over BOOLEAN NOT NULL, roll NUMERIC(6,2) NOT NULL,
                    win BOOLEAN NOT NULL, multiplier NUMERIC(12,6) NOT NULL, payout BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
                cursor.execute(
                    """INSERT INTO web_dice_rounds
                    (user_id,bet,target,is_roll_over,roll,win,multiplier,payout)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (user_id, bet, target_hundredths / 100.0, is_roll_over, roll, won, multiplier, payout),
                )
                record_web_game_activity(cursor, user, "DICE", "OWO", bet, payout, payout - bet)
            connection.commit()

        invalidate_owo_balance_cache()
        schedule_web_coin_log(
            user, "DICE", "WIN" if won else "LOSE", payout - bet, current, new_balance,
            f"BET: {bet:,} OWO / TARGET: {target_hundredths / 100:.2f} / ROLL: {roll:.2f}",
            payout=max(0, payout),
        )
        return jsonify({
            "ok": True, "currency": "OWO", "bet": bet, "roll": roll,
            "target": target_hundredths / 100.0, "is_roll_over": is_roll_over,
            "win": won, "multiplier": round(multiplier, 6), "payout": payout,
            "net": payout - bet, "balance": new_balance,
        })
    except Exception:
        app.logger.exception("DICE play failed")
        return jsonify({"ok": False, "error": "play_failed",
                        "message": "ダイスの精算に失敗しました。残高を再確認してください。"}), 503


SUPPORT_DISCORD_CHANNEL_ID = os.environ.get("SUPPORT_DISCORD_CHANNEL_ID", "1586416217407627304")
SUPPORT_MAX_MESSAGE_LENGTH = 1500


def support_ensure_tables(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_support_tickets (
        ticket_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, display_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_support_messages (
        message_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, sender TEXT NOT NULL,
        body TEXT NOT NULL, discord_message_id TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_support_user_ticket ON web_support_tickets(user_id, updated_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_support_messages_ticket ON web_support_messages(ticket_id, created_at)")


def support_send_discord_message(content):
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token or not SUPPORT_DISCORD_CHANNEL_ID:
        raise RuntimeError("Support Discord channel or DISCORD_TOKEN is not configured")
    payload = json.dumps({"content": content}, ensure_ascii=False).encode("utf-8")
    req = Request(
        f"https://discord.com/api/v10/channels/{SUPPORT_DISCORD_CHANNEL_ID}/messages",
        data=payload,
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json", "User-Agent": "MBOT-Web/1.0"},
        method="POST",
    )
    with urlopen(req, timeout=12) as response:
        return json.loads(response.read().decode("utf-8"))


@app.get("/api/support/messages")
def web_only_api_support_messages():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログイン後に利用できます。"}), 401
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable", "message": "データベースに接続できません。"}), 503
    try:
        with connect(connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("SELECT ticket_id FROM web_support_tickets WHERE user_id=%s ORDER BY updated_at DESC LIMIT 1", (str(user["id"]),))
                row = cursor.fetchone()
                if not row:
                    connection.commit()
                    return jsonify({"ok": True, "ticket_id": None, "messages": []})
                ticket_id = str(row[0])
                cursor.execute("SELECT sender, body, created_at FROM web_support_messages WHERE ticket_id=%s ORDER BY created_at ASC, message_id ASC", (ticket_id,))
                rows = cursor.fetchall()
            connection.commit()
        return jsonify({"ok": True, "ticket_id": ticket_id, "messages": [
            {"sender": row[0], "body": row[1], "created_at": row[2]} for row in rows
        ]})
    except Exception:
        app.logger.exception("Could not load support conversation")
        return jsonify({"ok": False, "error": "support_unavailable", "message": "問い合わせ履歴を読み込めませんでした。"}), 503


@app.post("/api/support/messages")
def web_only_api_support_send_message():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログイン後に利用できます。"}), 401
    csrf = session.get("web_csrf_token")
    if not csrf or request.headers.get("X-CSRF-Token") != csrf:
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable", "message": "データベースに接続できません。"}), 503
    data = request.get_json(silent=True) or {}
    body = str(data.get("message") or "").strip()
    if not body or len(body) > SUPPORT_MAX_MESSAGE_LENGTH:
        return jsonify({"ok": False, "error": "invalid_message", "message": "メッセージは1〜1500文字で入力してください。"}), 400
    user_id = str(user["id"])
    display_name = str(user.get("display_name") or user.get("username") or "Discord User")[:80]
    ticket_id = secrets.token_urlsafe(12)
    message_id = secrets.token_urlsafe(16)
    try:
        with connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("SELECT ticket_id FROM web_support_tickets WHERE user_id=%s AND status='open' ORDER BY updated_at DESC LIMIT 1", (user_id,))
                row = cursor.fetchone()
                if row:
                    ticket_id = str(row[0])
                    cursor.execute("UPDATE web_support_tickets SET updated_at=CURRENT_TIMESTAMP, display_name=%s WHERE ticket_id=%s AND user_id=%s", (display_name, ticket_id, user_id))
                else:
                    cursor.execute("INSERT INTO web_support_tickets(ticket_id,user_id,display_name) VALUES(%s,%s,%s)", (ticket_id, user_id, display_name))
                cursor.execute("INSERT INTO web_support_messages(message_id,ticket_id,sender,body) VALUES(%s,%s,'user',%s)", (message_id, ticket_id, body))
            connection.commit()
        discord_content = (
            "📩 **MBOT WEB サポート問い合わせ**\n"
            f"Ticket: {ticket_id}\nUser: {display_name} (<@{user_id}>)\nDiscord ID: {user_id}\n\n{body}"
        )
        sent = support_send_discord_message(discord_content)
        discord_id = str(sent.get("id") or "")
        if not discord_id:
            raise RuntimeError("Discord did not return a message ID")
        with connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("UPDATE web_support_messages SET discord_message_id=%s WHERE message_id=%s", (discord_id, message_id))
                cursor.execute("UPDATE web_support_tickets SET updated_at=CURRENT_TIMESTAMP WHERE ticket_id=%s", (ticket_id,))
            connection.commit()
        return jsonify({"ok": True, "ticket_id": ticket_id})
    except Exception:
        app.logger.exception("Could not send support message")
        return jsonify({"ok": False, "error": "support_send_failed", "message": "送信できませんでした。時間をおいて再度お試しください。"}), 503



def turso_compat_connect(*args, **kwargs):
    """Use the single shared Turso connection/SQL compatibility layer."""
    return connect()


from flask import send_from_directory, Response


# Explicitly register the Discord link POST endpoint in the web-only process.
# This avoids a method mismatch when only the web entrypoint is running.
app.add_url_rule(
    "/api/discord-link/request",
    endpoint="web_only_discord_link_request",
    view_func=web_discord_link_request,
    methods=["POST"],
)

@app.get("/api/me/stats")
def web_only_api_me_stats():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "authentication_required"}), 401
    try:
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_game_activity (
                        activity_id BIGSERIAL PRIMARY KEY,
                        user_id TEXT NOT NULL DEFAULT '',
                        display_name TEXT NOT NULL DEFAULT 'Player',
                        game_name TEXT NOT NULL DEFAULT 'GAME',
                        currency TEXT NOT NULL DEFAULT 'OWO',
                        bet BIGINT NOT NULL DEFAULT 0,
                        win_amount BIGINT NOT NULL DEFAULT 0,
                        net_result BIGINT NOT NULL DEFAULT 0,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cursor.execute("""
                    SELECT COUNT(*)
                    FROM web_game_activity
                    WHERE user_id = %s AND UPPER(currency) = 'OWO'
                """, (str(user["id"]),))
                row = cursor.fetchone()
                plays = int(row[0] or 0) if row else 0
                cursor.execute("""
                    SELECT game_name, COUNT(*)
                    FROM web_game_activity
                    WHERE user_id = %s AND UPPER(currency) = 'OWO'
                    GROUP BY game_name
                    ORDER BY COUNT(*) DESC, game_name ASC
                """, (str(user["id"]),))
                games = cursor.fetchall()
            connection.commit()
        return jsonify({
            "ok": True,
            "currency": "OWO",
            "totals": {"plays": plays},
            "games": [{"game": row[0], "plays": int(row[1] or 0)} for row in games],
        })
    except Exception:
        app.logger.exception("Could not load profile play statistics")
        return jsonify({"error": "statistics_unavailable"}), 503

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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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
        with turso_compat_connect() as con:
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

# BLACKJACK shared online table presence
def _ensure_blackjack_presence_schema(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
        table_id INTEGER NOT NULL,
        user_id TEXT NOT NULL,
        username TEXT NOT NULL DEFAULT 'Player',
        seat_index INTEGER,
        entered INTEGER NOT NULL DEFAULT 0,
        last_activity_at TEXT,
        last_seen TEXT,
        PRIMARY KEY(table_id, user_id)
    )""")
    cursor.execute("PRAGMA table_info(web_blackjack_table_presence)")
    columns = {str(row[1]) for row in cursor.fetchall()}
    if "seat_index" not in columns:
        cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN seat_index INTEGER")
    if "entered" not in columns:
        cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN entered INTEGER NOT NULL DEFAULT 0")
    if "last_activity_at" not in columns:
        cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN last_activity_at TEXT")
    if "last_seen" not in columns:
        cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN last_seen TEXT")
    cursor.execute("""UPDATE web_blackjack_table_presence
        SET last_activity_at=COALESCE(last_activity_at,last_seen,CURRENT_TIMESTAMP),
            last_seen=COALESCE(last_seen,last_activity_at,CURRENT_TIMESTAMP)""")

@app.get("/api/blackjack/tables")
def api_blackjack_tables():
    user = session.get("user")
    if not user: return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                _ensure_blackjack_presence_schema(cursor)
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < datetime('now','-3 minutes')")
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
    """Register as a table watcher without reserving a player seat."""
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
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                _ensure_blackjack_presence_schema(cursor)
                # D1 HTTP adapter has no PostgreSQL advisory locks; seat uniqueness is enforced by the unique index.
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE user_id=%s AND table_id<>1", (uid,))
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < datetime('now','-3 minutes')")
                cursor.execute("""
                    INSERT INTO web_blackjack_table_presence
                        (table_id,user_id,username,seat_index,entered,last_activity_at,last_seen)
                    VALUES (1,%s,%s,NULL,FALSE,NOW(),NOW())
                    ON CONFLICT(table_id,user_id) DO UPDATE
                    SET username=EXCLUDED.username,
                        seat_index=NULL,
                        entered=FALSE,
                        last_activity_at=NOW(),
                        last_seen=NOW()
                """, (uid, username))
                # A page reload or an explicit seat exit returns this account to spectator mode.
                # Remove any not-yet-dealt entry and refund its reserved virtual score.
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=1")
                shared_row = cursor.fetchone()
                shared_state = shared_row[0] if shared_row else {}
                if isinstance(shared_state, str):
                    shared_state = json.loads(shared_state)
                if not isinstance(shared_state, dict):
                    shared_state = {}
                current_players = list(shared_state.get("players") or [])
                waiting_players = list(shared_state.get("waiting_players") or [])
                removed = [p for p in current_players + waiting_players
                           if str(p.get("user_id")) == uid]
                if removed:
                    refund = sum(int(p.get("bet") or 0) for p in removed
                                 if not (p.get("cards") or []))
                    if refund > 0:
                        cursor.execute("INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING", (uid,))
                        cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s", (refund, uid))
                    shared_state["players"] = [p for p in current_players if str(p.get("user_id")) != uid]
                    shared_state["waiting_players"] = [p for p in waiting_players if str(p.get("user_id")) != uid]
                    if not shared_state["players"] and not shared_state["waiting_players"]:
                        shared_state["phase"] = "waiting"
                        shared_state["dealer_cards"] = []
                        shared_state["current_index"] = -1
                        shared_state.pop("entry_deadline_ms", None)
                    elif shared_state.get("phase") == "playing":
                        # If the reloading user owned the current turn, the next remaining
                        # player inherits that index; otherwise keep the current turn aligned.
                        removed_before = sum(1 for p in current_players[:int(shared_state.get("current_index", 0) or 0)]
                                             if str(p.get("user_id")) == uid)
                        shared_state["current_index"] = max(0, int(shared_state.get("current_index", 0) or 0) - removed_before)
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=1",
                                   (json.dumps(shared_state),))
                cursor.execute("SELECT seat_index FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s", (uid,))
                row = cursor.fetchone()
                seat = int(row[0]) if row and row[0] is not None else None
            connection.commit()
        return jsonify({"ok": True, "table_id": 1, "seat_index": seat, "entered": seat is not None})
    except Exception:
        app.logger.exception("Blackjack table watcher registration failed")
        return jsonify({"ok": False, "error": "table_join_failed", "message": "卓への接続に失敗しました。ページを再読み込みしてください。"}), 503


@app.post("/api/blackjack/tables/enter")
def api_blackjack_table_enter():
    """Reserve the exact seat selected by the player."""
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not session.get("web_csrf_token") or request.headers.get("X-CSRF-Token") != session.get("web_csrf_token"):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        table_id = int(data.get("table_id", 1))
        seat_index = int(data.get("seat_index"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_seat"}), 400
    if table_id != 1 or seat_index < 0 or seat_index >= 7:
        return jsonify({"ok": False, "error": "invalid_seat"}), 400

    uid = str(user["id"])
    username = str(user.get("display_name") or user.get("username") or "Player")[:64]
    try:
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                # D1 HTTP adapter has no PostgreSQL advisory locks; seat uniqueness is enforced by the unique index.
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < datetime('now','-3 minutes')")
                cursor.execute("SELECT seat_index FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s", (uid,))
                own = cursor.fetchone()
                if not own:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "watcher_not_registered", "message": "卓に接続し直してください。"}), 409
                if own[0] is not None and int(own[0]) != seat_index:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "already_seated", "message": "すでに別の席に参加しています。"}), 409
                cursor.execute("SELECT user_id FROM web_blackjack_table_presence WHERE table_id=1 AND seat_index=%s AND user_id<>%s", (seat_index, uid))
                occupied = cursor.fetchone()
                if occupied:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "seat_occupied", "message": "この席はすでに使用されています。"}), 409
                cursor.execute("""
                    UPDATE web_blackjack_table_presence
                    SET username=%s,seat_index=%s,entered=TRUE,last_activity_at=NOW(),last_seen=NOW()
                    WHERE table_id=1 AND user_id=%s
                """, (username, seat_index, uid))
                # The first seated player starts one shared 10-second entry window.
                # Every browser, including spectators, reads this same deadline.
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("INSERT INTO web_blackjack_shared_tables(table_id,state) VALUES(1,'{}'::jsonb) ON CONFLICT(table_id) DO NOTHING")
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=1 FOR UPDATE")
                shared_row = cursor.fetchone()
                shared_state = shared_row[0] if shared_row else {}
                if isinstance(shared_state, str):
                    shared_state = json.loads(shared_state)
                if not isinstance(shared_state, dict):
                    shared_state = {}
                phase = str(shared_state.get("phase") or "waiting")
                if phase == "waiting" or phase == "finished":
                    shared_state = {
                        "phase": "entry",
                        "players": [],
                        "waiting_players": [],
                        "dealer_cards": [],
                        "shoe": _bj_new_shoe(),
                        "current_index": -1,
                        "round_id": secrets.token_urlsafe(12),
                        "entry_deadline_ms": int(__import__("time").time() * 1000) + 10000
                    }
                    secrets.SystemRandom().shuffle(shared_state["shoe"])
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=1",
                                   (json.dumps(shared_state),))
            connection.commit()
        return jsonify({"ok": True, "table_id": 1, "seat_index": seat_index, "entered": True})
    except Exception:
        app.logger.exception("Blackjack seat entry failed")
        return jsonify({"ok": False, "error": "seat_entry_failed", "message": "座席への参加に失敗しました。"}), 503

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
                        SET last_seen=NOW(),last_activity_at=NOW()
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
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                _ensure_blackjack_presence_schema(cursor)
                # Serialize roster reads with joins, but preserve each player's assigned seat.
                # Heartbeat timing must never move a player to a different chair.
                # D1 HTTP adapter has no PostgreSQL advisory locks; seat uniqueness is enforced by the unique index.
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_activity_at < datetime('now','-3 minutes')")
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS web_blackjack_presence_seat_uq
                    ON web_blackjack_table_presence(table_id,seat_index)
                    WHERE seat_index IS NOT NULL
                """)
                cursor.execute("""SELECT user_id, username, seat_index, entered
                    FROM web_blackjack_table_presence
                    WHERE table_id=%s AND seat_index IS NOT NULL AND entered=TRUE
                    ORDER BY seat_index""", (table_id,))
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
        with turso_compat_connect() as connection:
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
    if table_id != 1 or action not in ("start", "open_entry", "add_bet", "deal", "hit", "stand", "double"):
        return jsonify({"ok": False, "error": "invalid_request"}), 400

    uid = str(user["id"])
    display = str(user.get("display_name") or user.get("username") or "Player")[:32]
    try:
        with turso_compat_connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                # Cloudflare D1 is SQLite and does not implement PostgreSQL advisory locks.
                # Keep the state read/write inside the D1 transaction instead.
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

                if action == "add_bet":
                    if phase not in ("entry", "betting"):
                        connection.rollback()
                        return jsonify({"ok": False, "error": "betting_closed"}), 409
                    now_ms = int(__import__("time").time() * 1000)
                    deadline_ms = int(state.get("entry_deadline_ms", 0) or 0)
                    if deadline_ms and now_ms > deadline_ms:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "entry_expired"}), 409
                    if bet < 1 or bet > 100000000:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "invalid_bet"}), 400
                    cursor.execute("""SELECT seat_index,entered FROM web_blackjack_table_presence
                        WHERE table_id=1 AND user_id=%s FOR UPDATE""", (uid,))
                    presence = cursor.fetchone()
                    if not presence or presence[0] is None or not bool(presence[1]):
                        connection.rollback()
                        return jsonify({"ok": False, "error": "seat_not_registered"}), 409
                    pending = list(state.get("pending_bets") or [])
                    existing = next((item for item in pending if str(item.get("user_id")) == uid), None)
                    if existing is None:
                        existing = {"user_id": uid, "username": display,
                                    "seat_index": int(presence[0]), "bet": 0}
                        pending.append(existing)
                    existing["bet"] = int(existing.get("bet") or 0) + bet
                    existing["seat_index"] = int(presence[0])
                    state["pending_bets"] = pending
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                   (json.dumps(state), table_id))
                    connection.commit()
                    public_state = dict(state)
                    public_state.pop("shoe", None)
                    return jsonify({"ok": True, "state": public_state})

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
                    cursor.execute("SELECT seat_index,entered FROM web_blackjack_table_presence WHERE table_id=1 AND user_id=%s FOR UPDATE", (uid,))
                    presence = cursor.fetchone()
                    if not presence or presence[0] is None or not bool(presence[1]):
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
                    # Only accounts that still own a confirmed seat may receive cards.
                    # A watcher or a reloaded/removed account must never remain in this deal.
                    visual_order = (3, 2, 4, 1, 5, 0, 6)
                    cursor.execute("""SELECT user_id,seat_index FROM web_blackjack_table_presence
                        WHERE table_id=1 AND seat_index IS NOT NULL AND entered=TRUE""")
                    seat_rows = {str(row[0]): int(row[1]) for row in cursor.fetchall()}
                    valid_players = [p for p in players if str(p.get("user_id")) in seat_rows]
                    stale_players = [p for p in players if str(p.get("user_id")) not in seat_rows]
                    for stale in stale_players:
                        refund = int(stale.get("bet") or 0) if not (stale.get("cards") or []) else 0
                        if refund > 0:
                            cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s",
                                           (refund, str(stale.get("user_id"))))
                    players = valid_players
                    state["players"] = players
                    if not players:
                        state["phase"] = "waiting"
                        state["dealer_cards"] = []
                        state["current_index"] = -1
                        cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                       (json.dumps(state), table_id))
                        connection.commit()
                        return jsonify({"ok": True, "state": state, "no_players": True})
                    players.sort(key=lambda p: visual_order[seat_rows[str(p.get("user_id"))]], reverse=True)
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


# Plinko physics and pocket selection are server-authoritative.
@app.post("/api/plinko/local-settle")
def web_only_api_plinko_local_settle():
    """Debit a Plinko wager, simulate its physical path on the server, then pay the stored pocket."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    csrf = session.get("web_csrf_token") or session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(str(csrf), str(supplied)):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403

    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    action = str(data.get("action") or "")
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_bet"}), 400
    if not round_id or len(round_id) > 128 or bet < 1 or bet > 1_000_000:
        return jsonify({"ok": False, "error": "invalid_wallet_update"}), 400

    multiplier_table = {"low":{8:[8.5,2.8,1.4,1.1,0.5,1.1,1.4,2.8,8.5],9:[5.6,2,1.6,1,0.7,0.7,1,1.6,2,5.6],10:[8.9,3,1.4,1.1,1,0.5,1,1.1,1.4,3,8.9],11:[8.4,3,1.9,1.3,1,0.7,0.7,1,1.3,1.9,3,8.4],12:[10,3,1.6,1.4,1.1,1,0.5,1,1.1,1.4,1.6,3,10],13:[8.1,4,3,1.9,1.2,0.9,0.7,0.7,0.9,1.2,1.9,3,4,8.1],14:[7.1,4,1.9,1.4,1.3,1.1,1,0.5,1,1.1,1.3,1.4,1.9,4,7.1],15:[15,8,3,2,1.5,1.1,1,0.7,0.7,1,1.1,1.5,2,3,8,15],16:[16,9,2,1.4,1.4,1.2,1.1,1,0.5,1,1.1,1.2,1.4,1.4,2,9,16]},"medium":{8:[13,3,1.3,0.7,0.4,0.7,1.3,3,13],9:[18,4,1.7,0.9,0.5,0.5,0.9,1.7,4,18],10:[22,5,2,1.4,0.6,0.4,0.6,1.4,2,5,22],11:[24,6,3,1.8,0.7,0.5,0.5,0.7,1.8,3,6,24],12:[33,11,4,2,1.1,0.6,0.3,0.6,1.1,2,4,11,33],13:[43,13,6,3,1.3,0.7,0.4,0.4,0.7,1.3,3,6,13,43],14:[58,15,7,4,1.9,1,0.5,0.2,0.5,1,1.9,4,7,15,58],15:[88,18,11,5,3,1.3,0.5,0.3,0.3,0.5,1.3,3,5,11,18,88],16:[110,41,10,5,3,1.5,1,0.5,0.3,0.5,1,1.5,3,5,10,41,110]},"high":{8:[29,4,1.5,0.3,0.2,0.3,1.5,4,29],9:[43,7,2,0.6,0.2,0.2,0.6,2,7,43],10:[76,10,3,0.9,0.3,0.2,0.3,0.9,3,10,76],11:[120,14,5.2,1.4,0.4,0.2,0.2,0.4,1.4,5.2,14,120],12:[170,24,8.1,2,0.7,0.2,0.2,0.2,0.7,2,8.1,24,170],13:[260,37,11,4,1,0.2,0.2,0.2,0.2,1,4,11,37,260],14:[420,56,18,5,1.9,0.3,0.2,0.2,0.2,0.3,1.9,5,18,56,420],15:[620,83,27,8,3,0.5,0.2,0.2,0.2,0.2,0.5,3,8,27,83,620],16:[1000,130,26,9,4,2,0.2,0.2,0.2,0.2,0.2,2,4,9,26,130,1000]},"expert":{8:[50,4.6,1.1,0.1,0.1,0.1,1.1,4.6,50],9:[75,8,2.2,0.4,0.1,0.1,0.4,2.2,8,75],10:[120,11,2,0.6,0.1,0.1,0.1,0.6,2,11,120],11:[180,22,5.5,1.3,0.3,0.1,0.1,0.3,1.3,5.5,22,180],12:[260,35,9,2,0.5,0.2,0.1,0.2,0.5,2,9,35,260],13:[400,52,14,3.5,0.9,0.2,0.1,0.1,0.2,0.9,3.5,14,52,400],14:[600,75,18,5,1.5,0.3,0.2,0.1,0.2,0.3,1.5,5,18,75,600],15:[800,100,22,7,2.5,0.4,0.2,0.1,0.1,0.2,0.4,2.5,7,22,100,800],16:['10K',216,26,7,2.5,1.1,0.1,0.1,0.1,0.1,0.1,1.1,2.5,7,26,216,'10K']}}
    user_id = str(user["id"])
    try:
        with connect(connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_plinko_wallet_updates (
                    round_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,bet BIGINT NOT NULL,
                    payout BIGINT NOT NULL DEFAULT 0,debited_at TEXT,paid_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                cursor.execute("PRAGMA table_info(web_plinko_wallet_updates)")
                columns = {str(row[1]) for row in cursor.fetchall()}
                for name, definition in (("debited_at","TEXT"),("paid_at","TEXT"),("difficulty","TEXT"),
                                         ("rows","INTEGER"),("server_slot","INTEGER"),("trajectory","TEXT")):
                    if name not in columns:
                        cursor.execute(f"ALTER TABLE web_plinko_wallet_updates ADD COLUMN {name} {definition}")
                cursor.execute("""CREATE TRIGGER IF NOT EXISTS web_plinko_wallet_credit_after_paid
                    AFTER UPDATE OF paid_at ON web_plinko_wallet_updates FOR EACH ROW
                    WHEN OLD.paid_at IS NULL AND NEW.paid_at IS NOT NULL
                    BEGIN UPDATE web_owo_balances SET balance=balance+NEW.payout,updated_at=CURRENT_TIMESTAMP
                    WHERE user_id=NEW.user_id; END""")
                cursor.execute("INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING",(user_id,))
                cursor.execute("SELECT bet,payout,debited_at,paid_at,difficulty,rows,server_slot,trajectory FROM web_plinko_wallet_updates WHERE round_id=%s AND user_id=%s",(round_id,user_id))
                existing = cursor.fetchone()

                if action == "debit":
                    if existing:
                        return jsonify({"ok":False,"error":"round_already_exists"}),409
                    difficulty = str(data.get("difficulty") or "low")
                    try:
                        rows = int(data.get("rows"))
                        width = max(240.0,min(900.0,float(data.get("width"))))
                        height = max(260.0,min(900.0,float(data.get("height"))))
                    except (TypeError,ValueError,OverflowError):
                        return jsonify({"ok":False,"error":"invalid_board"}),400
                    if difficulty not in multiplier_table or rows not in multiplier_table[difficulty]:
                        return jsonify({"ok":False,"error":"invalid_board"}),400

                    # Server-side physical simulation using the same peg pyramid geometry.
                    rng = secrets.SystemRandom()
                    bottom_pins = rows + 2
                    spacing_x = (width - 48.0) / (bottom_pins - 1)
                    pocket_h = max(18.0,min(24.0,spacing_x*1.05))
                    top_offset = 18.0
                    bottom_reserve = pocket_h + 56.0
                    avail_h = height - top_offset - bottom_reserve
                    spacing_y = min(spacing_x*0.85,avail_h/(rows-1+0.52))
                    pyramid_h = (rows-1)*spacing_y
                    top_offset = max(14.0,height-pyramid_h-max(10.0,spacing_x*0.55)-pocket_h-4.0)
                    peg_radius = max(1.9,min(4.2,spacing_x*0.115))
                    ball_radius = max(4.0,min(7.8,spacing_x*0.235))
                    center_x = width/2.0
                    pegs = []
                    for rr in range(rows):
                        cols=rr+3
                        start=center_x-((cols-1)*spacing_x)/2.0
                        for cc in range(cols):
                            pegs.append((start+cc*spacing_x,top_offset+rr*spacing_y,rr,cc))
                    bottom_y=top_offset+(rows-1)*spacing_y
                    pocket_y=bottom_y+max(10.0,spacing_x*0.55)
                    left_bound=center_x-(rows+1)*spacing_x/2.0-spacing_x*0.44
                    right_bound=center_x+(rows+1)*spacing_x/2.0+spacing_x*0.44
                    x=center_x+(rng.random()*2.0-1.0)*spacing_x*0.72
                    y=max(4.0,top_offset-ball_radius*2.2)
                    vx=(rng.random()-0.5)*0.14
                    vy=0.25
                    path=[]
                    last_key=None
                    for frame in range(900):
                        for _ in range(3):
                            vy += 0.34/9.0
                            offset=x-center_x
                            norm=offset/max(1.0,spacing_x*(rows*0.5))
                            vx -= norm*(0.012/3.0)
                            vx *= pow(0.98,1.0/3.0)
                            speed=(vx*vx+vy*vy)**0.5
                            max_speed=max(4.0,(peg_radius+ball_radius)*0.9)
                            if speed>max_speed:
                                scale=max_speed/speed; vx*=scale; vy*=scale
                            x += vx/3.0; y += vy/3.0
                            for px,py,pr,pc in pegs:
                                dx=x-px; dy=y-py; ds=dx*dx+dy*dy
                                min_dist=peg_radius+ball_radius
                                if 0.0001<ds<min_dist*min_dist:
                                    dist=ds**0.5; nx=dx/dist; ny=dy/dist
                                    overlap=min_dist-dist; x+=nx*overlap; y+=ny*overlap
                                    dot=vx*nx+vy*ny
                                    vx=(vx-2*dot*nx)*0.45; vy=(vy-2*dot*ny)*0.62
                                    if abs(nx)<0.14:
                                        toward=-1 if offset>2 else (1 if offset<-2 else (1 if rng.random()<0.5 else -1))
                                        direction=toward if rng.random()<0.54 else -toward
                                        vx+=direction*0.36
                                    vx+=(rng.random()-0.5)*0.18
                                    last_key=(pr,pc)
                        x=max(left_bound,min(right_bound,x))
                        if frame%2==0 or y>=pocket_y-ball_radius*0.15:
                            path.append({"x":round(x,3),"y":round(y,3)})
                        if y>=pocket_y-ball_radius*0.15:
                            break
                    if not path:
                        return jsonify({"ok":False,"error":"physics_failed"}),503
                    pocket_centers=[center_x-(rows+1)*spacing_x/2.0+(i+0.5)*spacing_x for i in range(len(multiplier_table[difficulty][rows]))]
                    slot_index=min(range(len(pocket_centers)),key=lambda i:abs(x-pocket_centers[i]))
                    target_x=pocket_centers[slot_index]
                    path.append({"x":round(target_x,3),"y":round(pocket_y+ball_radius,3)})
                    trajectory=json.dumps(path,separators=(",",":"))
                    cursor.execute("INSERT INTO web_plinko_wallet_updates(round_id,user_id,bet,payout,debited_at,difficulty,rows,server_slot,trajectory) VALUES(%s,%s,%s,0,CURRENT_TIMESTAMP,%s,%s,%s,%s)",
                                   (round_id,user_id,bet,difficulty,rows,slot_index,trajectory))
                    cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=CURRENT_TIMESTAMP WHERE user_id=%s AND balance >= %s",(bet,user_id,bet))
                    if cursor.rowcount!=1:
                        cursor.execute("DELETE FROM web_plinko_wallet_updates WHERE round_id=%s AND user_id=%s",(round_id,user_id))
                        return jsonify({"ok":False,"error":"insufficient_balance"}),400
                    response_trajectory=path

                elif action == "payout":
                    if not existing or not existing[2]:
                        return jsonify({"ok":False,"error":"bet_not_debited"}),409
                    original_bet=int(existing[0])
                    if bet!=original_bet:
                        return jsonify({"ok":False,"error":"bet_mismatch"}),400
                    difficulty=str(existing[4] or "")
                    rows=int(existing[5] or 0)
                    slot_index=int(existing[6])
                    choices=multiplier_table.get(difficulty,{}).get(rows)
                    if choices is None or slot_index<0 or slot_index>=len(choices):
                        return jsonify({"ok":False,"error":"invalid_server_result"}),500
                    raw_multiplier=choices[slot_index]
                    multiplier=float(str(raw_multiplier).removesuffix("K"))*(1000 if str(raw_multiplier).endswith("K") else 1)
                    calculated_payout=int(original_bet*multiplier+0.5)
                    if not existing[3]:
                        cursor.execute("UPDATE web_plinko_wallet_updates SET payout=%s,paid_at=CURRENT_TIMESTAMP WHERE round_id=%s AND user_id=%s AND paid_at IS NULL",(calculated_payout,round_id,user_id))
                        if cursor.rowcount!=1:
                            cursor.execute("SELECT payout FROM web_plinko_wallet_updates WHERE round_id=%s AND user_id=%s",(round_id,user_id))
                            paid_row=cursor.fetchone()
                            if not paid_row:
                                return jsonify({"ok":False,"error":"payout_not_committed"}),503
                            calculated_payout=int(paid_row[0] or 0)
                        else:
                            record_web_game_activity(cursor,user,"PLINKO","OWO",original_bet,calculated_payout,calculated_payout-original_bet)
                    else:
                        calculated_payout=int(existing[1] or 0)
                else:
                    return jsonify({"ok":False,"error":"invalid_action"}),400

        with connect(connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s",(user_id,))
                row=cursor.fetchone()
                authoritative_balance=int(row[0] or 0) if row else 0
        invalidate_owo_balance_cache()
        if action=="debit":
            return jsonify({"ok":True,"balance":authoritative_balance,"currency":"OWO",
                            "slot_index":slot_index,"trajectory":response_trajectory})
        balance_before=authoritative_balance-calculated_payout
        schedule_web_coin_log(user,"PLINKO","WIN" if calculated_payout>bet else "LOSE",
                              calculated_payout-bet,balance_before,authoritative_balance,
                              f"BET: {bet:,} OWO",payout=max(0,calculated_payout))
        return jsonify({"ok":True,"balance":authoritative_balance,"currency":"OWO",
                        "slot_index":slot_index,"multiplier":multiplier,"payout":calculated_payout})
    except Exception:
        app.logger.exception("Plinko server physics/wallet persistence failed")
        return jsonify({"ok":False,"error":"wallet_update_failed"}),503
