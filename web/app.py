import json
import os
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg2
from flask import Flask, jsonify, redirect, request, session, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=BASE_DIR, static_url_path="")
app.secret_key = os.environ.get("WEB_SESSION_SECRET", "")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
)

DISCORD_CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
BALANCE_DATA_KEY = os.environ.get("BALANCE_DATA_KEY", "balances.json")
OWNER_DISCORD_ID = os.environ.get("OWNER_DISCORD_ID", "")
PRESENCE_ACTIVE_SECONDS = 300

def ensure_presence_table():
    with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_presence (
                    visitor_id TEXT PRIMARY KEY, user_id TEXT, username TEXT,
                    display_name TEXT NOT NULL, avatar TEXT,
                    authenticated BOOLEAN NOT NULL DEFAULT FALSE,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
        connection.commit()

def is_owner():
    user = session.get("user") or {}
    return bool(OWNER_DISCORD_ID and user.get("id") == OWNER_DISCORD_ID)

def presence_visitor_id(user):
    if user:
        return "discord:" + str(user["id"])
    if "presence_id" not in session:
        session["presence_id"] = secrets.token_urlsafe(24)
    return "guest:" + session["presence_id"]


def configured():
    return all((app.secret_key, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET,
                DISCORD_REDIRECT_URI, DATABASE_URL))


def discord_request(url, data=None, access_token=None):
    headers = {"User-Agent": "MBOT-Web/1.0"}
    body = None
    if data is not None:
        body = urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    req = Request(url, data=body, headers=headers)
    with urlopen(req, timeout=12) as response:
        return json.loads(response.read().decode("utf-8"))


def read_owo_balance(discord_user_id):
    with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT balance FROM web_owo_balances WHERE user_id = %s",
                (str(discord_user_id),),
            )
            row = cursor.fetchone()
    return int(row[0]) if row else 0


def read_balance(discord_user_id):
    # Read the same JSONB object the Discord bot uses. The web app never writes balances.
    with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT payload ->> %s FROM bot_json_data WHERE data_key = %s",
                (str(discord_user_id), BALANCE_DATA_KEY),
            )
            row = cursor.fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


@app.get("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/videoslot")
@app.get("/videoslot.html")
def videoslot_page():
    return send_from_directory(BASE_DIR, "videoslot.html")


@app.get("/blackjack")
@app.get("/blackjack.html")
def blackjack_page():
    return send_from_directory(BASE_DIR, "blackjack.html")


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/login")
def login():
    if not configured():
        return "Discordログインの環境変数が未設定です。RenderのEnvironmentを確認してください。", 503
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
        "prompt": "consent",
    }
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params))


@app.get("/callback")
def callback():
    if not configured():
        return "Discordログインの環境変数が未設定です。", 503
    if request.args.get("error"):
        return redirect("/?login=cancelled")
    expected_state = session.pop("oauth_state", None)
    received_state = request.args.get("state")
    if not expected_state or not received_state or not secrets.compare_digest(expected_state, received_state):
        return "OAuth state validation failed.", 400
    code = request.args.get("code")
    if not code:
        return "認証コードがありません。", 400
    try:
        token_data = discord_request(
            "https://discord.com/api/oauth2/token",
            {
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": DISCORD_REDIRECT_URI,
            },
        )
        access_token = token_data["access_token"]
        user = discord_request("https://discord.com/api/users/@me", access_token=access_token)
        user_id = str(user["id"])
        avatar = (
            f"https://cdn.discordapp.com/avatars/{user_id}/{user['avatar']}.png?size=128"
            if user.get("avatar") else None
        )
        session.clear()
        session.permanent = True
        session["user"] = {
            "id": user_id,
            "username": user.get("username", "Discord User"),
            "display_name": user.get("global_name") or user.get("username", "Discord User"),
            "avatar": avatar,
        }
        return redirect("/")
    except (HTTPError, URLError, KeyError, ValueError, TimeoutError):
        app.logger.exception("Discord OAuth callback failed")
        return "Discord認証に失敗しました。もう一度ログインしてください。", 502


@app.get("/api/me")
def api_me():
    user = session.get("user")
    if not user:
        return jsonify({"authenticated": False}), 200
    if not DATABASE_URL:
        return jsonify({"authenticated": True, "user": user, "error": "database_unavailable"}), 503
    try:
        balance = read_balance(user["id"])
        owo_balance = read_owo_balance(user["id"])
        return jsonify({"authenticated": True, "user": user, "balance": balance, "owo_balance": owo_balance, "is_owner": is_owner()})
    except Exception:
        app.logger.exception("Could not read shared balance")
        return jsonify({"authenticated": True, "user": user, "error": "balance_unavailable"}), 503



@app.post("/api/presence")
def api_presence():
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    user = session.get("user")
    try:
        ensure_presence_table()
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                # Only Discord-authenticated visitors are registered as online.
                if user:
                    visitor_id = "discord:" + str(user["id"])
                    visit_session_id = session.setdefault("visit_session_id", secrets.token_urlsafe(24))
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS web_visit_sessions (
                            session_id TEXT PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            username TEXT,
                            display_name TEXT NOT NULL,
                            avatar TEXT,
                            first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                    """)
                    cursor.execute("""
                        INSERT INTO web_visit_sessions
                            (session_id, user_id, username, display_name, avatar)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (session_id) DO UPDATE SET
                            username = EXCLUDED.username,
                            display_name = EXCLUDED.display_name,
                            avatar = EXCLUDED.avatar,
                            last_seen = NOW()
                    """, (visit_session_id, user["id"], user.get("username"),
                          user.get("display_name") or user.get("username") or "Discord User",
                          user.get("avatar")))
                    cursor.execute("""
                        INSERT INTO web_presence
                            (visitor_id, user_id, username, display_name, avatar, authenticated, last_seen)
                        VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                        ON CONFLICT (visitor_id) DO UPDATE SET
                            user_id = EXCLUDED.user_id, username = EXCLUDED.username,
                            display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar,
                            authenticated = TRUE, last_seen = NOW()
                    """, (visitor_id, user["id"], user.get("username"),
                          user.get("display_name") or user.get("username") or "Discord User",
                          user.get("avatar")))
                cursor.execute("""
                    SELECT COUNT(*) FROM web_presence
                    WHERE authenticated = TRUE
                      AND last_seen >= NOW() - (%s * INTERVAL '1 second')
                """, (PRESENCE_ACTIVE_SECONDS,))
                online = cursor.fetchone()[0]
        return jsonify({"online": online})
    except Exception:
        app.logger.exception("Could not update web presence")
        return jsonify({"error": "presence_unavailable"}), 503


@app.get("/api/presence/users")
def api_presence_users():
    if not is_owner():
        return jsonify({"error": "forbidden"}), 403
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        ensure_presence_table()
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT display_name, username, avatar, authenticated
                    FROM web_presence
                    WHERE authenticated = TRUE
                      AND last_seen >= NOW() - (%s * INTERVAL '1 second')
                    ORDER BY last_seen DESC
                """, (PRESENCE_ACTIVE_SECONDS,))
                rows = cursor.fetchall()
        users = [{"display_name": r[0], "username": r[1], "avatar": r[2], "authenticated": bool(r[3])} for r in rows]
        return jsonify({"online": len(users), "users": users})
    except Exception:
        app.logger.exception("Could not read online users")
        return jsonify({"error": "presence_unavailable"}), 503


@app.get("/api/owner/visitors")
def api_owner_visitors():
    if not is_owner():
        return jsonify({"error": "forbidden"}), 403
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_visit_sessions (
                        session_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        username TEXT,
                        display_name TEXT NOT NULL,
                        avatar TEXT,
                        first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cursor.execute("""
                    SELECT user_id, (ARRAY_AGG(display_name ORDER BY last_seen DESC))[1],
                           (ARRAY_AGG(username ORDER BY last_seen DESC))[1],
                           (ARRAY_AGG(avatar ORDER BY last_seen DESC))[1],
                           COUNT(*) AS visits, MIN(first_seen), MAX(last_seen)
                    FROM web_visit_sessions
                    GROUP BY user_id
                    ORDER BY MAX(last_seen) DESC
                    LIMIT 500
                """)
                rows = cursor.fetchall()
        visitors = [{
            "user_id": r[0], "display_name": r[1], "username": r[2],
            "avatar": r[3], "visits": r[4],
            "first_seen": r[5].isoformat(), "last_seen": r[6].isoformat()
        } for r in rows]
        return jsonify({"ok": True, "visitors": visitors})
    except Exception:
        app.logger.exception("Could not read visitor history")
        return jsonify({"error": "visitor_history_unavailable"}), 503


@app.get("/coinflip")
@app.get("/coinflip.html")
def coinflip_page():
    return send_from_directory(BASE_DIR, "coinflip.html")


@app.get("/api/coinflip/state")
def api_coinflip_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    currency = request.args.get("currency", "$")
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    try:
        balance = read_owo_balance(user["id"]) if currency == "OWO" else read_balance(user["id"])
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_stakes (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        fixed_bet BIGINT NOT NULL, locked_until TIMESTAMPTZ NOT NULL,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("SELECT fixed_bet, locked_until > NOW() FROM web_coinflip_stakes WHERE user_id=%s AND currency=%s",
                               (str(user["id"]), currency))
                row = cursor.fetchone()
        return jsonify({"balance": balance, "fixed_bet": int(row[0]) if row and row[1] else None,
                        "locked": bool(row and row[1]), "payout_multiplier": 1.95, "max_bet": 1000000})
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"error": "database_unavailable"}), 503


@app.post("/api/coinflip/play")
def api_coinflip_play():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    currency, choice = data.get("currency"), data.get("choice")
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_bet"}), 400
    if currency not in ("$", "OWO") or choice not in ("heads", "tails"):
        return jsonify({"error": "invalid_request"}), 400
    if bet < 1 or bet > 1000000:
        return jsonify({"error": "bet_limit", "message": "BETは1〜1,000,000の範囲で指定してね。"}), 400
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503

    outcome = secrets.choice(("heads", "tails"))
    won = outcome == choice
    payout = int(bet * 1.95) if won else 0
    user_id = str(user["id"])
    try:
        with psycopg2.connect(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_stakes (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        fixed_bet BIGINT NOT NULL, locked_until TIMESTAMPTZ NOT NULL,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_rounds (
                        round_id BIGSERIAL PRIMARY KEY, user_id TEXT NOT NULL,
                        currency TEXT NOT NULL, bet BIGINT NOT NULL,
                        choice TEXT NOT NULL, outcome TEXT NOT NULL,
                        payout BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())
                """)
                cursor.execute("SELECT fixed_bet, locked_until > NOW() FROM web_coinflip_stakes WHERE user_id=%s AND currency=%s FOR UPDATE",
                               (user_id, currency))
                lock_row = cursor.fetchone()
                if lock_row and lock_row[1] and int(lock_row[0]) != bet:
                    connection.rollback()
                    return jsonify({"error": "stake_locked", "message": f"マーチンゲール対策でBETは24時間固定中。固定BET: {int(lock_row[0]):,}"}), 409

                if currency == "$":
                    cursor.execute("INSERT INTO bot_json_data (data_key,payload) VALUES (%s,'{}'::jsonb) ON CONFLICT (data_key) DO NOTHING",
                                   (BALANCE_DATA_KEY,))
                    cursor.execute("SELECT COALESCE((payload ->> %s)::bigint,0) FROM bot_json_data WHERE data_key=%s FOR UPDATE",
                                   (user_id, BALANCE_DATA_KEY))
                    current = int(cursor.fetchone()[0] or 0)
                else:
                    cursor.execute("INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) ON CONFLICT (user_id) DO NOTHING",
                                   (user_id,))
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                    current = int(cursor.fetchone()[0])

                if current < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りないよ。"}), 400
                if not lock_row or not lock_row[1]:
                    cursor.execute("""
                        INSERT INTO web_coinflip_stakes (user_id,currency,fixed_bet,locked_until)
                        VALUES (%s,%s,%s,NOW()+INTERVAL '24 hours')
                        ON CONFLICT (user_id,currency) DO UPDATE
                        SET fixed_bet=EXCLUDED.fixed_bet, locked_until=EXCLUDED.locked_until
                    """, (user_id, currency, bet))
                new_balance = current - bet + payout
                if currency == "$":
                    cursor.execute("""
                        UPDATE bot_json_data SET payload=jsonb_set(COALESCE(payload,'{}'::jsonb),
                            ARRAY[%s],to_jsonb(%s::bigint),TRUE) WHERE data_key=%s
                    """, (user_id, new_balance, BALANCE_DATA_KEY))
                else:
                    cursor.execute("UPDATE web_owo_balances SET balance=%s WHERE user_id=%s", (new_balance, user_id))
                cursor.execute("""
                    INSERT INTO web_coinflip_rounds (user_id,currency,bet,choice,outcome,payout)
                    VALUES (%s,%s,%s,%s,%s,%s)
                """, (user_id, currency, bet, choice, outcome, payout))
            connection.commit()
        return jsonify({"ok": True, "outcome": outcome, "won": won, "bet": bet,
                        "payout": payout, "net": payout-bet, "balance": new_balance, "multiplier": 1.95})
    except Exception:
        app.logger.exception("Coinflip play failed")
        return jsonify({"error": "play_failed", "message": "プレイ処理に失敗したよ。残高を確認してね。"}), 503


@app.post("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
