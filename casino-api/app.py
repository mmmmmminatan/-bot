import os
import secrets
from urllib.parse import urlencode

import psycopg
import requests
from flask import Flask, jsonify, redirect, request, session
from psycopg.rows import dict_row

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET_KEY"]
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="None",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
)

DISCORD_CLIENT_ID = os.environ["DISCORD_CLIENT_ID"]
DISCORD_CLIENT_SECRET = os.environ["DISCORD_CLIENT_SECRET"]
DISCORD_REDIRECT_URI = os.environ["DISCORD_REDIRECT_URI"]
DATABASE_URL = os.environ["DATABASE_URL"]

@app.after_request
def add_cors_headers(response):
    origin = os.environ.get("FRONTEND_URL", "https://roulette-casino-v2.onrender.com").rstrip("/")
    if request.headers.get("Origin") == origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Max-Age"] = "600"
        response.headers["Vary"] = "Origin"
    return response

@app.get("/")
def index():
    return jsonify({"service": "Minatann Casino API", "status": "ok"})

@app.get("/health")
def health():
    return jsonify({"status": "ok"})

@app.get("/auth/login")
def auth_login():
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
        "prompt": "none",
    }
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params))

@app.get("/auth/callback")
def auth_callback():
    if request.args.get("error"):
        return jsonify({"error": "Discord login was not completed"}), 400
    returned_state = request.args.get("state", "")
    expected_state = session.pop("oauth_state", "")
    if not expected_state or not secrets.compare_digest(returned_state, expected_state):
        return jsonify({"error": "Invalid OAuth state"}), 400

    code = request.args.get("code")
    if not code:
        return jsonify({"error": "Missing authorization code"}), 400

    token_response = requests.post(
        "https://discord.com/api/oauth2/token",
        data={
            "client_id": DISCORD_CLIENT_ID,
            "client_secret": DISCORD_CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": DISCORD_REDIRECT_URI,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=15,
    )
    if not token_response.ok:
        return jsonify({"error": "Discord token exchange failed"}), 502

    access_token = token_response.json().get("access_token")
    user_response = requests.get(
        "https://discord.com/api/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    if not user_response.ok:
        return jsonify({"error": "Could not retrieve Discord profile"}), 502

    discord_user = user_response.json()
    session.clear()
    session.permanent = True
    session["discord_user_id"] = str(discord_user["id"])
    session["discord_username"] = discord_user.get("global_name") or discord_user.get("username", "Discord user")
    return redirect(os.environ.get("FRONTEND_URL", "https://roulette-casino-v2.onrender.com"))

@app.get("/api/me")
def api_me():
    user_id = session.get("discord_user_id")
    if not user_id:
        return jsonify({"authenticated": False}), 401
    return jsonify({
        "authenticated": True,
        "discord_id": user_id,
        "username": session.get("discord_username", "Discord user"),
    })

@app.get("/api/balance")
def api_balance():
    user_id = session.get("discord_user_id")
    if not user_id:
        return jsonify({"error": "Login required"}), 401

    with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
        row = conn.execute(
            "SELECT payload FROM public.bot_json_data WHERE data_key = %s",
            ("balances.json",),
        ).fetchone()

    if row is None:
        return jsonify({"error": "Balance data not found"}), 503

    balances = row["payload"]
    if user_id not in balances:
        return jsonify({"error": "Discord account has no balance record"}), 404
    balance = balances[user_id]
    if not isinstance(balance, (int, float)):
        return jsonify({"error": "Invalid balance data"}), 500
    return jsonify({"discord_id": user_id, "score": balance, "currency": "score"})


@app.post("/api/balance/adjust")
def api_balance_adjust():
    allowed_origin = os.environ.get("FRONTEND_URL", "https://roulette-casino-v2.onrender.com").rstrip("/")
    if request.headers.get("Origin") != allowed_origin:
        return jsonify({"error": "Invalid request origin"}), 403

    user_id = session.get("discord_user_id")
    if not user_id:
        return jsonify({"error": "Login required"}), 401

    body = request.get_json(silent=True) or {}
    delta = body.get("delta")
    stake = body.get("stake")
    if isinstance(delta, bool) or not isinstance(delta, int):
        return jsonify({"error": "delta must be an integer"}), 400
    if isinstance(stake, bool) or not isinstance(stake, int) or stake < 0:
        return jsonify({"error": "stake must be a non-negative integer"}), 400
    if abs(delta) > 1000000000 or stake > 1000000000:
        return jsonify({"error": "Amount is too large"}), 400

    with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT payload FROM public.bot_json_data WHERE data_key = %s FOR UPDATE",
                ("balances.json",),
            ).fetchone()
            if row is None:
                return jsonify({"error": "Balance data not found"}), 503
            balances = dict(row["payload"] or {})
            current = balances.get(user_id)
            if isinstance(current, bool) or not isinstance(current, int):
                return jsonify({"error": "Discord account has no valid balance record"}), 404
            if current < stake:
                return jsonify({"error": "Not enough points", "score": current}), 409
            updated = current + delta
            if updated < 0:
                return jsonify({"error": "Balance cannot be negative", "score": current}), 409
            balances[user_id] = updated
            conn.execute(
                "UPDATE public.bot_json_data SET payload = %s, updated_at = NOW() WHERE data_key = %s",
                (psycopg.types.json.Jsonb(balances), "balances.json"),
            )

    return jsonify({"discord_id": user_id, "score": updated, "currency": "score"})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
